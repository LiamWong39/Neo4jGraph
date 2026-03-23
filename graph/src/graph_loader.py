"""
Neo4j graph loader.

Graph schema
------------
Nodes:
  (:Business   {id, name, industry, country, city, registration_number})
  (:Account    {id, account_number, bank, currency, opened_date})
  (:TCSCategory {id, l1, l2})

Relationships:
  (:Business)-[:HAS_ACCOUNT]->(:Account)
  (:Account)-[:TRANSACTED_WITH {
      transaction_id, amount, currency, date, description,
      status, tcs_l1, tcs_l2
  }]->(:Account)
  (:Transaction)-[:CLASSIFIED_AS]->(:TCSCategory)

The loader uses MERGE everywhere so it is safe to re-run (idempotent).
"""

from pathlib import Path

import pandas as pd
import yaml
from neo4j import GraphDatabase


# ---------------------------------------------------------------------------
# Constraints + indexes
# ---------------------------------------------------------------------------

CONSTRAINTS = [
    "CREATE CONSTRAINT business_id IF NOT EXISTS FOR (b:Business) REQUIRE b.id IS UNIQUE",
    "CREATE CONSTRAINT account_id  IF NOT EXISTS FOR (a:Account)  REQUIRE a.id IS UNIQUE",
    "CREATE CONSTRAINT tcs_id      IF NOT EXISTS FOR (t:TCSCategory) REQUIRE t.id IS UNIQUE",
]

INDEXES = [
    "CREATE INDEX business_name IF NOT EXISTS FOR (b:Business) ON (b.name)",
    "CREATE INDEX business_industry IF NOT EXISTS FOR (b:Business) ON (b.industry)",
    "CREATE INDEX account_bank IF NOT EXISTS FOR (a:Account) ON (a.bank)",
    "CREATE INDEX txn_date IF NOT EXISTS FOR ()-[r:TRANSACTED_WITH]-() ON (r.date)",
    "CREATE INDEX txn_l1   IF NOT EXISTS FOR ()-[r:TRANSACTED_WITH]-() ON (r.tcs_l1)",
]


def setup_schema(session) -> None:
    for stmt in CONSTRAINTS + INDEXES:
        session.run(stmt)


# ---------------------------------------------------------------------------
# Node loaders (batched with UNWIND for performance)
# ---------------------------------------------------------------------------

def load_businesses(session, df: pd.DataFrame) -> None:
    rows = df[["canonical_id", "name", "industry", "country", "city",
               "registration_number"]].to_dict("records")
    session.run(
        """
        UNWIND $rows AS row
        MERGE (b:Business {id: row.canonical_id})
        SET   b.name                = row.name,
              b.industry            = row.industry,
              b.country             = row.country,
              b.city                = row.city,
              b.registration_number = row.registration_number
        """,
        rows=rows,
    )


def load_tcs_categories(session, transactions_df: pd.DataFrame) -> None:
    cats = (
        transactions_df[["tcs_l1", "tcs_l2"]]
        .drop_duplicates()
        .assign(id=lambda d: d["tcs_l1"] + ":" + d["tcs_l2"])
        .to_dict("records")
    )
    session.run(
        """
        UNWIND $rows AS row
        MERGE (t:TCSCategory {id: row.id})
        SET   t.l1 = row.tcs_l1,
              t.l2 = row.tcs_l2
        """,
        rows=cats,
    )


def load_accounts(session, accounts_df: pd.DataFrame, business_id_map: dict) -> None:
    df = accounts_df.copy()
    df["canonical_id"] = df["business_id"].map(business_id_map)
    df["opened_date"] = df["opened_date"].astype(str)
    rows = df[["account_id", "canonical_id", "bank",
               "account_number", "currency", "opened_date"]].to_dict("records")
    session.run(
        """
        UNWIND $rows AS row
        MERGE (a:Account {id: row.account_id})
        SET   a.account_number = row.account_number,
              a.bank           = row.bank,
              a.currency       = row.currency,
              a.opened_date    = row.opened_date
        WITH  a, row
        MATCH (b:Business {id: row.canonical_id})
        MERGE (b)-[:HAS_ACCOUNT]->(a)
        """,
        rows=rows,
    )


# ---------------------------------------------------------------------------
# Relationship loader (transactions)
# ---------------------------------------------------------------------------

BATCH_SIZE = 500


def load_transactions(session, transactions_df: pd.DataFrame) -> None:
    df = transactions_df.copy()
    df["date"] = df["date"].astype(str)
    rows = df.to_dict("records")

    for i in range(0, len(rows), BATCH_SIZE):
        batch = rows[i : i + BATCH_SIZE]
        session.run(
            """
            UNWIND $rows AS row
            MATCH (src:Account {id: row.source_account_id})
            MATCH (dst:Account {id: row.target_account_id})
            MERGE (src)-[r:TRANSACTED_WITH {transaction_id: row.transaction_id}]->(dst)
            SET   r.amount      = row.amount,
                  r.currency    = row.currency,
                  r.date        = row.date,
                  r.description = row.description,
                  r.status      = row.status,
                  r.tcs_l1      = row.tcs_l1,
                  r.tcs_l2      = row.tcs_l2
            WITH  r, row
            MATCH (cat:TCSCategory {id: row.tcs_l1 + ':' + row.tcs_l2})
            MERGE (src)-[:CLASSIFIED_AS]->(cat)
            """,
            rows=batch,
        )
        print(f"    Loaded transactions {i} – {min(i + BATCH_SIZE, len(rows))}")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def run(config_path: str = "config.yml") -> None:
    with open(config_path) as f:
        cfg = yaml.safe_load(f)

    out_dir = Path(cfg["data"]["output_dir"])

    print("Loading data files...")
    resolved = pd.read_csv(out_dir / "resolved_businesses.csv")
    cluster_map = pd.read_csv(out_dir / "cluster_map.csv")
    accounts = pd.read_csv(out_dir / "accounts.csv")
    transactions = pd.read_csv(out_dir / "transactions.csv")

    # Map original business_id → resolved canonical_id
    # cluster_map: record_id → canonical_id
    # accounts use business_id which equals record_id for canonical records
    id_map = dict(zip(cluster_map["record_id"], cluster_map["canonical_id"]))

    neo4j_cfg = cfg["neo4j"]
    driver = GraphDatabase().driver(
        neo4j_cfg["uri"],
        auth=(neo4j_cfg["user"], neo4j_cfg["password"]),
    )

    with driver.session() as session:
        print("Setting up schema (constraints + indexes)...")
        setup_schema(session)

        print(f"Loading {len(resolved)} business nodes...")
        load_businesses(session, resolved)

        print("Loading TCS category nodes...")
        load_tcs_categories(session, transactions)

        print(f"Loading {len(accounts)} account nodes + HAS_ACCOUNT edges...")
        load_accounts(session, accounts, id_map)

        print(f"Loading {len(transactions)} transactions...")
        load_transactions(session, transactions)

    driver.close()
    print("Graph load complete.")


if __name__ == "__main__":
    run()
