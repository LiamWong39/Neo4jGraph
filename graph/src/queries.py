"""
Example analyst queries demonstrating the value of the graph model.

Each query is a named Cypher string with a docstring explaining what
business question it answers and why a graph DB answers it better than SQL.

Run via:
    python -m src.queries --query counterparty_network --limit 10
"""

import argparse

import yaml
from neo4j import GraphDatabase
from rich.console import Console
from rich.table import Table

console = Console()

# ---------------------------------------------------------------------------
# Query library
# ---------------------------------------------------------------------------

QUERIES: dict[str, dict] = {

    # ------------------------------------------------------------------
    # 1. Top counterparties by total settled volume for a given business
    # ------------------------------------------------------------------
    "top_counterparties": {
        "description": "Top counterparties by total settled payment volume for a business",
        "params": {"business_name": "string — partial name match"},
        "cypher": """
            MATCH (b:Business)
            WHERE b.name CONTAINS $business_name
            WITH b LIMIT 1
            MATCH (b)-[:HAS_ACCOUNT]->(a:Account)
            MATCH (a)-[t:TRANSACTED_WITH]->(dst_acct:Account)<-[:HAS_ACCOUNT]-(counterparty:Business)
            WHERE t.status = 'SETTLED'
            RETURN counterparty.name         AS counterparty,
                   counterparty.industry     AS industry,
                   COUNT(t)                  AS num_transactions,
                   ROUND(SUM(t.amount), 2)   AS total_volume,
                   COLLECT(DISTINCT t.tcs_l1) AS categories
            ORDER BY total_volume DESC
            LIMIT $limit
        """,
    },

    # ------------------------------------------------------------------
    # 2. Circular payment flows (A pays B pays C pays A)
    # ------------------------------------------------------------------
    "circular_flows": {
        "description": "Detect circular payment chains of length 3 — potential round-tripping",
        "params": {},
        "cypher": """
            MATCH path = (b1:Business)-[:HAS_ACCOUNT]->(:Account)
                -[:TRANSACTED_WITH]->(:Account)<-[:HAS_ACCOUNT]-(b2:Business)
                -[:HAS_ACCOUNT]->(:Account)-[:TRANSACTED_WITH]->(:Account)
                <-[:HAS_ACCOUNT]-(b3:Business)-[:HAS_ACCOUNT]->(:Account)
                -[:TRANSACTED_WITH]->(:Account)<-[:HAS_ACCOUNT]-(b1)
            WHERE b1 <> b2 AND b2 <> b3 AND b1 <> b3
            RETURN b1.name AS business_a,
                   b2.name AS business_b,
                   b3.name AS business_c
            LIMIT $limit
        """,
    },

    # ------------------------------------------------------------------
    # 3. Industry-level payment flow matrix
    # ------------------------------------------------------------------
    "industry_flow_matrix": {
        "description": "Aggregate payment volume between industry pairs",
        "params": {},
        "cypher": """
            MATCH (src_biz:Business)-[:HAS_ACCOUNT]->(:Account)
                -[t:TRANSACTED_WITH]->(:Account)<-[:HAS_ACCOUNT]-(dst_biz:Business)
            WHERE t.status = 'SETTLED'
              AND src_biz.industry <> dst_biz.industry
            RETURN src_biz.industry              AS from_industry,
                   dst_biz.industry              AS to_industry,
                   COUNT(t)                      AS num_transactions,
                   ROUND(SUM(t.amount), 2)       AS total_volume
            ORDER BY total_volume DESC
            LIMIT $limit
        """,
    },

    # ------------------------------------------------------------------
    # 4. Multi-bank businesses (counterparty risk signal)
    # ------------------------------------------------------------------
    "multi_bank_businesses": {
        "description": "Businesses with accounts at 3+ different banks",
        "params": {},
        "cypher": """
            MATCH (b:Business)-[:HAS_ACCOUNT]->(a:Account)
            WITH b, COLLECT(DISTINCT a.bank) AS banks
            WHERE SIZE(banks) >= 3
            RETURN b.name     AS business,
                   b.industry AS industry,
                   banks,
                   SIZE(banks) AS num_banks
            ORDER BY num_banks DESC
            LIMIT $limit
        """,
    },

    # ------------------------------------------------------------------
    # 5. Shortest payment path between two businesses
    # ------------------------------------------------------------------
    "shortest_path": {
        "description": "Find shortest transaction path between two businesses",
        "params": {
            "business_a": "string — partial name of source business",
            "business_b": "string — partial name of target business",
        },
        "cypher": """
            MATCH (a:Business), (b:Business)
            WHERE a.name CONTAINS $business_a
              AND b.name CONTAINS $business_b
              AND a <> b
            WITH a LIMIT 1, b LIMIT 1
            MATCH path = shortestPath(
                (a)-[:HAS_ACCOUNT|TRANSACTED_WITH*..10]-(b)
            )
            RETURN [node IN nodes(path) | coalesce(node.name, node.id)] AS path_nodes,
                   LENGTH(path) AS hops
        """,
    },

    # ------------------------------------------------------------------
    # 6. TCS category exposure per business
    # ------------------------------------------------------------------
    "category_exposure": {
        "description": "Break down a business's outbound payment volume by TCS category",
        "params": {"business_name": "string — partial name match"},
        "cypher": """
            MATCH (b:Business)
            WHERE b.name CONTAINS $business_name
            WITH b LIMIT 1
            MATCH (b)-[:HAS_ACCOUNT]->(a:Account)-[t:TRANSACTED_WITH]->(:Account)
            WHERE t.status = 'SETTLED'
            RETURN t.tcs_l1                    AS category_l1,
                   t.tcs_l2                    AS category_l2,
                   COUNT(t)                    AS count,
                   ROUND(SUM(t.amount), 2)     AS volume,
                   ROUND(AVG(t.amount), 2)     AS avg_amount
            ORDER BY volume DESC
            LIMIT $limit
        """,
    },

    # ------------------------------------------------------------------
    # 7. High-velocity accounts (many transactions in short period)
    # ------------------------------------------------------------------
    "high_velocity_accounts": {
        "description": "Accounts with unusually high transaction counts — structuring signal",
        "params": {"start_date": "YYYY-MM-DD", "end_date": "YYYY-MM-DD"},
        "cypher": """
            MATCH (a:Account)-[t:TRANSACTED_WITH]->(:Account)
            WHERE t.date >= $start_date AND t.date <= $end_date
              AND t.status = 'SETTLED'
            WITH a, COUNT(t) AS txn_count, SUM(t.amount) AS volume
            WHERE txn_count > 50
            MATCH (b:Business)-[:HAS_ACCOUNT]->(a)
            RETURN b.name       AS business,
                   a.bank       AS bank,
                   a.id         AS account_id,
                   txn_count,
                   ROUND(volume, 2) AS total_volume
            ORDER BY txn_count DESC
            LIMIT $limit
        """,
    },
}


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------

def run_query(
    driver,
    query_name: str,
    limit: int = 20,
    **params,
) -> list[dict]:
    if query_name not in QUERIES:
        raise ValueError(f"Unknown query '{query_name}'. Available: {list(QUERIES)}")

    q = QUERIES[query_name]
    cypher = q["cypher"]
    result_params = {"limit": limit, **params}

    with driver.session() as session:
        result = session.run(cypher, **result_params)
        return [dict(r) for r in result]


def print_results(query_name: str, rows: list[dict]) -> None:
    if not rows:
        console.print("[yellow]No results.[/yellow]")
        return

    q = QUERIES[query_name]
    console.rule(f"[bold blue]{query_name}[/bold blue]")
    console.print(f"[dim]{q['description']}[/dim]\n")

    table = Table(show_header=True, header_style="bold magenta")
    for col in rows[0].keys():
        table.add_column(col)
    for row in rows:
        table.add_row(*[str(v) for v in row.values()])
    console.print(table)


def list_queries() -> None:
    console.rule("[bold]Available Queries[/bold]")
    for name, q in QUERIES.items():
        console.print(f"  [cyan]{name}[/cyan] — {q['description']}")
        if q["params"]:
            for k, v in q["params"].items():
                console.print(f"      [dim]--{k}[/dim]  {v}")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="Run graph analyst queries")
    parser.add_argument("--list", action="store_true", help="List available queries")
    parser.add_argument("--query", type=str, help="Query name to run")
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--business-name", type=str, default="")
    parser.add_argument("--business-a", type=str, default="")
    parser.add_argument("--business-b", type=str, default="")
    parser.add_argument("--start-date", type=str, default="2022-01-01")
    parser.add_argument("--end-date", type=str, default="2024-12-31")
    parser.add_argument("--config", type=str, default="config.yml")
    args = parser.parse_args()

    if args.list:
        list_queries()
        return

    if not args.query:
        parser.print_help()
        return

    with open(args.config) as f:
        cfg = yaml.safe_load(f)

    neo4j_cfg = cfg["neo4j"]
    driver = GraphDatabase().driver(
        neo4j_cfg["uri"],
        auth=(neo4j_cfg["user"], neo4j_cfg["password"]),
    )

    try:
        rows = run_query(
            driver,
            args.query,
            limit=args.limit,
            business_name=args.business_name,
            business_a=args.business_a,
            business_b=args.business_b,
            start_date=args.start_date,
            end_date=args.end_date,
        )
        print_results(args.query, rows)
    finally:
        driver.close()


if __name__ == "__main__":
    main()
