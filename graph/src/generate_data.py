"""
Synthetic TCS-like data generator.

Produces three CSV files:
  - businesses.csv   : business entities with intentional name variants/typos
  - accounts.csv     : bank accounts linked to businesses
  - transactions.csv : inter-business payments with TCS categories

BCB TCS category taxonomy (simplified):
  https://www.bcb.gov.br/estabilidadefinanceira/classiftransacoes
"""

import random
import string
import uuid
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd
import yaml
from faker import Faker

fake = Faker("en_GB")
rng = np.random.default_rng(42)

# ---------------------------------------------------------------------------
# TCS category taxonomy (L1 / L2 mirroring BCB classification structure)
# ---------------------------------------------------------------------------
TCS_CATEGORIES = {
    "PAYMENT": ["GOODS", "SERVICES", "SALARY", "RENT", "UTILITIES", "INSURANCE"],
    "TRANSFER": ["INTERNAL", "INTERBANK", "INTERNATIONAL"],
    "INVESTMENT": ["SECURITIES", "FUNDS", "DERIVATIVES"],
    "CREDIT": ["LOAN_REPAYMENT", "CREDIT_CARD", "MORTGAGE"],
    "TAX": ["VAT", "CORPORATE_TAX", "PAYROLL_TAX"],
}

INDUSTRIES = [
    "RETAIL", "MANUFACTURING", "LOGISTICS", "TECHNOLOGY",
    "CONSTRUCTION", "HOSPITALITY", "HEALTHCARE", "FINANCE",
    "AGRICULTURE", "ENERGY",
]

BANKS = [
    "BANCO_BRASIL", "ITAU", "BRADESCO", "SANTANDER", "CAIXA",
    "NUBANK", "INTER", "BTG", "SAFRA", "SICOOB",
]


# ---------------------------------------------------------------------------
# Name dirtying — simulates real-world messiness in transaction data
# ---------------------------------------------------------------------------

def _insert_typo(name: str) -> str:
    """Swap two adjacent characters at a random position."""
    if len(name) < 4:
        return name
    idx = rng.integers(1, len(name) - 2)
    chars = list(name)
    chars[idx], chars[idx + 1] = chars[idx + 1], chars[idx]
    return "".join(chars)


def _abbreviate(name: str) -> str:
    """Shorten 'Limited' → 'Ltd', 'Corporation' → 'Corp', etc."""
    replacements = {
        "Limited": "Ltd",
        "Corporation": "Corp",
        "Incorporated": "Inc",
        "Company": "Co",
        "International": "Intl",
        "Group": "Grp",
    }
    for long, short in replacements.items():
        if long in name:
            return name.replace(long, short)
    return name


def _case_variant(name: str) -> str:
    """Return upper, lower, or title case variant."""
    choice = rng.integers(3)
    if choice == 0:
        return name.upper()
    elif choice == 1:
        return name.lower()
    return name.title()


def _add_noise_token(name: str) -> str:
    """Append a random noise suffix (dept code, extra word)."""
    suffixes = [" - HQ", " BRANCH", " MAIN", " (TRADING)", " A/C"]
    return name + rng.choice(suffixes)


def dirty_name(name: str) -> str:
    """Apply one or two random dirtying operations to a business name."""
    ops = [_insert_typo, _abbreviate, _case_variant, _add_noise_token]
    chosen = rng.choice(ops, size=rng.integers(1, 3), replace=False)
    for op in chosen:
        name = op(name)
    return name


# ---------------------------------------------------------------------------
# Data generators
# ---------------------------------------------------------------------------

def generate_businesses(n: int) -> pd.DataFrame:
    """
    Generate n canonical businesses plus dirty variants.

    Returns a DataFrame where each row is a *record* as it might appear
    in raw transaction data — some records are duplicates/variants of the
    same underlying business (for Splink to resolve).
    """
    canonical: list[dict] = []
    for i in range(n):
        biz_id = str(uuid.uuid4())
        name = fake.company()
        canonical.append({
            "business_id": biz_id,
            "canonical_name": name,
            "industry": rng.choice(INDUSTRIES),
            "country": rng.choice(["BR", "US", "GB", "DE", "AR"], p=[0.5, 0.2, 0.1, 0.1, 0.1]),
            "registration_number": f"REG-{rng.integers(100000, 999999)}",
            "city": fake.city(),
            "is_canonical": True,
        })

    df_canonical = pd.DataFrame(canonical)

    # --- produce dirty variants for a fraction of businesses ---
    dirty_ratio = 0.3
    n_dirty = int(n * dirty_ratio)
    dirty_rows = df_canonical.sample(n_dirty, random_state=42).copy()
    dirty_rows["canonical_name"] = dirty_rows["canonical_name"].apply(dirty_name)
    dirty_rows["is_canonical"] = False
    # keep same business_id so we can evaluate resolution quality
    dirty_rows["record_id"] = [str(uuid.uuid4()) for _ in range(len(dirty_rows))]
    df_canonical["record_id"] = df_canonical["business_id"]

    df = pd.concat([df_canonical, dirty_rows], ignore_index=True)
    df = df.rename(columns={"canonical_name": "name"})
    return df.reset_index(drop=True)


def generate_accounts(businesses_df: pd.DataFrame) -> pd.DataFrame:
    """Each canonical business gets 1–3 bank accounts."""
    canonical = businesses_df[businesses_df["is_canonical"]]["business_id"].unique()
    rows = []
    for biz_id in canonical:
        n_accounts = rng.integers(1, 4)
        for _ in range(n_accounts):
            rows.append({
                "account_id": str(uuid.uuid4()),
                "business_id": biz_id,
                "bank": rng.choice(BANKS),
                "account_number": f"{rng.integers(10000000, 99999999)}",
                "currency": rng.choice(["BRL", "USD", "EUR"], p=[0.7, 0.2, 0.1]),
                "opened_date": fake.date_between(start_date="-10y", end_date="-1y"),
            })
    return pd.DataFrame(rows)


def generate_transactions(
    accounts_df: pd.DataFrame,
    n: int,
    start_date: str = "2022-01-01",
    end_date: str = "2024-12-31",
) -> pd.DataFrame:
    account_ids = accounts_df["account_id"].tolist()
    # Faker requires date objects, not ISO strings
    start = date.fromisoformat(start_date)
    end = date.fromisoformat(end_date)
    rows = []
    for _ in range(n):
        src, dst = rng.choice(account_ids, size=2, replace=False)
        l1 = rng.choice(list(TCS_CATEGORIES.keys()))
        l2 = rng.choice(TCS_CATEGORIES[l1])
        amount = float(rng.lognormal(mean=8, sigma=2))  # realistic skewed distribution
        rows.append({
            "transaction_id": str(uuid.uuid4()),
            "source_account_id": src,
            "target_account_id": dst,
            "amount": round(amount, 2),
            "currency": rng.choice(["BRL", "USD", "EUR"], p=[0.7, 0.2, 0.1]),
            "tcs_l1": l1,
            "tcs_l2": l2,
            "date": fake.date_between(start_date=start, end_date=end),
            "description": fake.bs().title(),
            "status": rng.choice(["SETTLED", "SETTLED", "SETTLED", "REVERSED", "PENDING"], p=[0.85, 0.05, 0.05, 0.03, 0.02]),
        })
    return pd.DataFrame(rows)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def generate_all(config_path: str = "config.yml") -> dict[str, pd.DataFrame]:
    with open(config_path) as f:
        cfg = yaml.safe_load(f)

    out_dir = Path(cfg["data"]["output_dir"])
    out_dir.mkdir(parents=True, exist_ok=True)

    print("Generating businesses...")
    businesses = generate_businesses(cfg["data"]["num_businesses"])
    businesses.to_csv(out_dir / "businesses.csv", index=False)
    print(f"  {len(businesses)} business records ({businesses['is_canonical'].sum()} canonical)")

    print("Generating accounts...")
    accounts = generate_accounts(businesses)
    accounts.to_csv(out_dir / "accounts.csv", index=False)
    print(f"  {len(accounts)} accounts")

    print("Generating transactions...")
    transactions = generate_transactions(accounts, cfg["data"]["num_transactions"])
    transactions.to_csv(out_dir / "transactions.csv", index=False)
    print(f"  {len(transactions)} transactions")

    return {"businesses": businesses, "accounts": accounts, "transactions": transactions}


if __name__ == "__main__":
    generate_all()
