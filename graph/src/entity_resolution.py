"""
Splink entity resolution for business records (Splink 3.x API).

Goal: deduplicate business name variants in the raw dataset so that each
unique real-world entity becomes a single canonical node in Neo4j.

Outputs:
  - data/synthetic/resolved_businesses.csv  : one row per canonical entity
  - data/synthetic/cluster_map.csv          : record_id → canonical_id mapping
"""

from pathlib import Path

import pandas as pd
import yaml

from splink.duckdb.linker import DuckDBLinker
from splink.duckdb.blocking_rule_library import block_on
import splink.duckdb.comparison_library as cl


def build_settings() -> dict:
    return {
        "link_type": "dedupe_only",
        "unique_id_column_name": "unique_id",
        "comparisons": [
            cl.jaro_winkler_at_thresholds("name", [0.95, 0.88]),
            cl.exact_match("country", term_frequency_adjustments=True),
            cl.exact_match("industry", term_frequency_adjustments=True),
        ],
        "blocking_rules_to_generate_predictions": [
            block_on("substr(lower(name), 1, 4)"),
            block_on("registration_number"),
        ],
        "retain_matching_columns": True,
        "retain_intermediate_calculation_columns": False,
    }


def resolve_entities(
    businesses_df: pd.DataFrame,
    threshold: float = 0.85,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """
    Run Splink deduplication.

    Returns:
        resolved_df : one row per canonical business entity
        cluster_map : mapping from every record_id → canonical_id
    """
    df = businesses_df.copy()
    df = df.rename(columns={"record_id": "unique_id"})

    settings = build_settings()
    linker = DuckDBLinker(df, settings)

    print("  Training u probabilities (random sampling)...")
    linker.estimate_u_using_random_sampling(max_pairs=200_000)

    # Pass 1: block on country — trains name + industry m-values
    print("  Training m probabilities (EM pass 1: block on country)...")
    linker.estimate_parameters_using_expectation_maximisation(
        block_on("country"),
        estimate_without_term_frequencies=True,
    )

    # Pass 2: block on name prefix — trains country + industry m-values
    # Together the two passes give every comparison fully trained weights
    print("  Training m probabilities (EM pass 2: block on name prefix)...")
    linker.estimate_parameters_using_expectation_maximisation(
        block_on("substr(lower(name), 1, 4)"),
        estimate_without_term_frequencies=True,
    )

    print("  Predicting matches...")
    predictions = linker.predict(threshold_match_probability=threshold)

    print("  Clustering matched records...")
    clusters = linker.cluster_pairwise_predictions_at_threshold(
        predictions, threshold_match_probability=threshold
    )
    # Splink 3.x includes all input columns in cluster output — keep only what we need
    cluster_df = clusters.as_pandas_dataframe()[["unique_id", "cluster_id"]]

    merged = cluster_df.merge(
        businesses_df.rename(columns={"record_id": "unique_id"})[
            ["unique_id", "name", "industry", "country", "city",
             "registration_number", "is_canonical", "business_id"]
        ],
        on="unique_id",
        how="left",
    )

    # For each cluster, prefer the canonical record as representative
    def pick_canonical(group: pd.DataFrame) -> pd.Series:
        canonical_rows = group[group["is_canonical"]]
        if not canonical_rows.empty:
            return canonical_rows.iloc[0]
        return group.iloc[0]

    resolved = (
        merged.groupby("cluster_id", group_keys=False)
        .apply(pick_canonical)
        .reset_index(drop=True)
    )
    resolved = resolved.rename(columns={"cluster_id": "canonical_id"})

    cluster_map = cluster_df[["unique_id", "cluster_id"]].rename(
        columns={"unique_id": "record_id", "cluster_id": "canonical_id"}
    )

    return resolved, cluster_map


def run(config_path: str = "config.yml") -> tuple[pd.DataFrame, pd.DataFrame]:
    with open(config_path) as f:
        cfg = yaml.safe_load(f)

    out_dir = Path(cfg["data"]["output_dir"])
    threshold = cfg["splink"]["threshold_match_probability"]

    print("Loading raw business records...")
    businesses = pd.read_csv(out_dir / "businesses.csv")
    print(f"  {len(businesses)} records loaded")

    print("Running Splink entity resolution...")
    resolved, cluster_map = resolve_entities(businesses, threshold=threshold)

    resolved.to_csv(out_dir / "resolved_businesses.csv", index=False)
    cluster_map.to_csv(out_dir / "cluster_map.csv", index=False)

    n_in = len(businesses)
    n_out = len(resolved)
    print(f"  Resolved {n_in} records → {n_out} canonical entities")
    print(f"  Saved to {out_dir}/resolved_businesses.csv")

    return resolved, cluster_map


if __name__ == "__main__":
    run()
