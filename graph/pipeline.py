"""
End-to-end pipeline runner.

Usage:
    python pipeline.py                    # full run
    python pipeline.py --steps generate   # only generate data
    python pipeline.py --steps generate resolve
    python pipeline.py --steps load
    python pipeline.py --skip-resolve     # generate + load, skip Splink
"""

import argparse
import sys
import time
from pathlib import Path

from rich.console import Console
from rich.rule import Rule

console = Console()

STEPS = ["generate", "resolve", "load"]


def section(title: str) -> None:
    console.print()
    console.print(Rule(f"[bold cyan]{title}[/bold cyan]"))


def run_pipeline(steps: list[str], config: str) -> None:
    start = time.time()

    if "generate" in steps:
        section("Step 1 — Generate synthetic TCS data")
        from src.generate_data import generate_all
        generate_all(config_path=config)

    if "resolve" in steps:
        section("Step 2 — Splink entity resolution")
        from src.entity_resolution import run as resolve
        resolve(config_path=config)
    else:
        # If we're loading but skipping resolve, create a passthrough cluster map
        # so the loader still works (each record maps to itself).
        import pandas as pd
        import yaml
        with open(config) as f:
            cfg = yaml.safe_load(f)
        out_dir = Path(cfg["data"]["output_dir"])
        if "load" in steps and not (out_dir / "resolved_businesses.csv").exists():
            console.print("[yellow]No resolved_businesses.csv found — creating passthrough map...[/yellow]")
            biz = pd.read_csv(out_dir / "businesses.csv")
            canonical = biz[biz["is_canonical"]].copy()
            canonical = canonical.rename(columns={"business_id": "canonical_id"})
            canonical.to_csv(out_dir / "resolved_businesses.csv", index=False)
            passthrough = pd.DataFrame({
                "record_id": canonical["record_id"],
                "canonical_id": canonical["canonical_id"],
            })
            passthrough.to_csv(out_dir / "cluster_map.csv", index=False)

    if "load" in steps:
        section("Step 3 — Load graph into Neo4j")
        from src.graph_loader import run as load_graph
        load_graph(config_path=config)

    elapsed = time.time() - start
    console.print()
    console.print(Rule("[bold green]Pipeline complete[/bold green]"))
    console.print(f"  Total time: {elapsed:.1f}s")
    console.print()
    console.print("  Neo4j browser: [link]http://localhost:7474[/link]")
    console.print("  Run queries:   [cyan]python -m src.queries --list[/cyan]")
    console.print("  Example:")
    console.print("    [cyan]python -m src.queries --query top_counterparties --business-name 'Smith'[/cyan]")


def main():
    parser = argparse.ArgumentParser(description="BCB Graph POC pipeline")
    parser.add_argument(
        "--steps",
        nargs="+",
        choices=STEPS,
        default=STEPS,
        help="Which pipeline steps to run (default: all)",
    )
    parser.add_argument(
        "--skip-resolve",
        action="store_true",
        help="Skip Splink entity resolution (faster, but no deduplication)",
    )
    parser.add_argument("--config", default="config.yml")
    args = parser.parse_args()

    steps = args.steps
    if args.skip_resolve and "resolve" in steps:
        steps = [s for s in steps if s != "resolve"]

    console.print(f"[bold]Running steps:[/bold] {steps}")
    run_pipeline(steps, args.config)


if __name__ == "__main__":
    main()
