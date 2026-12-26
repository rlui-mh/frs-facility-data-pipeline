"""Command-line interface: frs-pipeline."""

from __future__ import annotations

import argparse
import json
import logging
import os
from pathlib import Path
import sys
from dataclasses import asdict

from .client import EpaClient
from .discovery import (
    SEARCH_SOURCES,
    batch_to_dict,
    enrich_plant,
    export,
    export_batch_csv,
    read_company_list,
    run_batch,
    run_pipeline,
    search_manufacturer,
)
from .bulk import BulkIndex


def _client(args: argparse.Namespace) -> EpaClient:
    return EpaClient(
        timeout=args.timeout,
        retries=args.retries,
        min_interval=args.min_interval,
        cache_dir=getattr(args, "cache_dir", None),
    )


def _print_stats(client: EpaClient, args: argparse.Namespace) -> None:
    stats_fn = getattr(client, "stats", None)
    if stats_fn is None:
        return
    stats = stats_fn()
    if getattr(args, "log_json", False):
        print(json.dumps({"endpoint_stats": stats}, default=str), file=sys.stderr)
        return
    line = (
        f"HTTP requests: {stats['requests']}; errors: {stats['errors']}; "
        f"cache hits: {stats['cache_hits']}; elapsed: {stats['elapsed_seconds']}s"
    )
    per = ", ".join(
        f"{name}={row['requests']}" + (f"/{int(row['errors'])} err" if row["errors"] else "")
        for name, row in stats["endpoints"].items()
        if row["requests"] or row["errors"]
    )
    print(line + (f" ({per})" if per else ""))


def _print_json(obj: object) -> None:
    print(json.dumps(obj, indent=2, default=str))


def cmd_search(args: argparse.Namespace) -> int:
    client = _client(args)
    m = search_manufacturer(
        client,
        args.name,
        sources=args.sources.split(","),
        max_per_source=args.max_per_source,
        state=args.state,
        manufacturing_only=args.manufacturing_only,
        exclude_closed=args.exclude_closed,
    )
    plants = m.plants[: args.limit] if args.limit else m.plants
    if args.out:
        Path(args.out).write_text(
            json.dumps({**asdict(m), "plants": [asdict(p) for p in plants]}, indent=2), encoding="utf-8"
        )
    if args.json:
        _print_json({**asdict(m), "plants": [asdict(p) for p in plants]})
        _print_stats(client, args)
        return 0
    print(f"Manufacturer query: {m.query}")
    print("Source hits: " + ", ".join(f"{k}={v}" for k, v in m.source_counts.items()))
    print(f"Unique registry_ids: {len(m.plants)} (showing {len(plants)})")
    for n in m.notes:
        print(f"  note: {n}")
    for p in plants:
        loc = ", ".join(x for x in (p.city, p.state) if x)
        parent = f" | TRI parent: {p.tri_parent_company}" if p.tri_parent_company else ""
        closed = " | CLOSED (TRI)" if p.tri_closed else ""
        print(f"  {p.registry_id}  {p.name or ''}  [{loc}]  via={'+'.join(p.matched_via)}{parent}{closed}")
    _print_stats(client, args)
    return 0


def cmd_enrich(args: argparse.Namespace) -> int:
    client = _client(args)
    bulk_dir = args.bulk_dir or os.environ.get("FRS_BULK_DIR")
    bulk = BulkIndex(bulk_dir) if bulk_dir else None
    out = []
    for rid in args.registry_ids:
        e = enrich_plant(
            client,
            rid,
            bulk=bulk,
            with_releases=not args.no_releases,
            with_naics_lookup=args.full_naics or None,
            detailed_releases=args.detailed_releases,
        )
        out.append(e)
    if args.out:
        export(args.out, None, out)
        print(f"wrote {args.out}")
    if args.json or not args.out:
        if not args.summary:
            _print_json([e.to_dict() for e in out] if len(out) > 1 else out[0].to_dict())
        else:
            for e in out:
                _print_summary(e)
    _print_stats(client, args)
    return 0


def _amount(x) -> str:
    if x.total_release is not None:
        return f" ({x.total_release:g} {x.unit} on site)"
    if x.total_with_transfers is not None:
        return f" ({x.total_with_transfers:,.0f} {x.unit} incl. off-site, {x.total_with_transfers_year})"
    return ""


def _print_summary(e) -> None:
    p = e.plant
    print(f"{p.registry_id}  {p.name}")
    print(
        f"  address: {p.address}, {p.city}, {p.state} {p.postal_code} | region {p.epa_region} | lat/long {p.latitude}, {p.longitude}"
    )
    print(f"  status: {e.plant_status} (TRI closed={p.tri_closed}, air permit={e.air_permit_status})")
    print(
        f"  programs: {e.program_record_count} records across {e.distinct_program_count} program systems ({', '.join(e.program_acronyms)})"
    )
    print(f"  NAICS: {', '.join(e.naics_codes)} (manufacturing={e.manufacturing_naics})")
    if e.affiliations:
        print("  affiliations: " + "; ".join(f"{a.affiliation_type}={a.org_name}" for a in e.affiliations))
    print(
        f"  TRI: id={e.tri_facility_id} parent={e.tri_parent_company} parent_duns={e.tri_parent_duns} latest_year={e.tri_latest_year} chemicals={e.tri_chemical_count}"
    )
    for c in e.contacts[:12]:
        print(f"    contact [{c.role}] {c.name} | {c.title or ''} | {c.phone or ''} | {c.email or ''} ({c.source})")
    if e.pollutants:
        print("  pollutants: " + "; ".join(f"{x.name}{_amount(x)}" for x in e.pollutants[:10]))
    units = [s for s in e.equipment_signals if s.kind == "emissions_unit"]
    if units:
        print(
            f"  NEI emissions units: {len(units)}; e.g. "
            + "; ".join(f"{u.unit_type}: {u.description}" for u in units[:6])
        )
    if e.ghgrp:
        print(
            f"  GHGRP: year={e.ghgrp.latest_year} subparts={','.join(e.ghgrp.reported_subparts)} parent={e.ghgrp.parent_company} co2e={e.ghgrp.latest_co2e_metric_tons}"
        )
    if e.air_permit_universe:
        print(f"  ICIS-Air universe: {e.air_permit_universe}")
    if e.compliance:
        c = e.compliance
        print(
            f"  compliance (5 yr): inspections={c.inspections_5yr} last={c.last_inspection} formal_actions={c.formal_actions_5yr} penalties_usd={c.penalties_5yr_usd}"
        )
    if e.release_history:
        r = e.release_history[0]
        print(
            f"  TRI total incl. off-site: {r.total_lb} lb in {r.year}; change 1yr={e.release_change_pct(1)}% 5yr={e.release_change_pct(5)}%"
        )
    for n in e.notes:
        print(f"  note: {n}")


def cmd_pipeline(args: argparse.Namespace) -> int:
    client = _client(args)
    bulk_dir = args.bulk_dir or os.environ.get("FRS_BULK_DIR")
    m, enriched = run_pipeline(
        client,
        args.name,
        limit=args.limit,
        sources=args.sources.split(","),
        state=args.state,
        manufacturing_only=args.manufacturing_only,
        bulk_dir=bulk_dir,
        with_releases=not args.no_releases,
        max_per_source=args.max_per_source,
        exclude_closed=args.exclude_closed,
        with_naics_lookup=args.full_naics or None,
        detailed_releases=args.detailed_releases,
    )
    written = [export(path, m, enriched) for path in (args.out, args.csv) if path]
    print(f"Manufacturer query: {m.query}")
    print("Source hits: " + ", ".join(f"{k}={v}" for k, v in m.source_counts.items()))
    print(
        f"Unique candidate registry_ids: {len(m.plants)}; enriched: {len(enriched)}; HTTP requests: {client.request_count}"
    )
    for n in m.notes:
        print(f"  note: {n}")
    for e in enriched:
        _print_summary(e)
    for path in written:
        print(f"wrote {path}")
    if args.json:
        _print_json(
            {"manufacturer": m.query, "source_counts": m.source_counts, "plants": [e.to_dict() for e in enriched]}
        )
    _print_stats(client, args)
    return 0


def cmd_batch(args: argparse.Namespace) -> int:
    try:
        companies = read_company_list(args.input_file, args.name_col)
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if not companies:
        print(f"error: no company names found in {args.input_file}", file=sys.stderr)
        return 2
    client = _client(args)
    bulk_dir = args.bulk_dir or os.environ.get("FRS_BULK_DIR")
    results = run_batch(
        client,
        companies,
        limit_per_company=args.limit_per_company,
        sources=args.sources.split(","),
        state=args.state,
        manufacturing_only=args.manufacturing_only,
        bulk_dir=bulk_dir,
        with_releases=not args.no_releases,
        max_per_source=args.max_per_source,
        exclude_closed=args.exclude_closed,
        with_naics_lookup=args.full_naics or None,
        detailed_releases=args.detailed_releases,
    )
    written = []
    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(batch_to_dict(results), indent=2, default=str), encoding="utf-8")
        written.append(out)
    if args.csv:
        written.append(export_batch_csv(args.csv, results))
    total = 0
    failed = 0
    print(f"Companies: {len(results)}")
    for entry in results:
        if entry["error"]:
            failed += 1
            print(f"  {entry['query_company']}: error: {entry['error']}")
            continue
        m = entry["manufacturer"]
        total += len(entry["plants"])
        print(f"  {entry['query_company']}: {len(m.plants)} candidates, {len(entry['plants'])} enriched")
        for n in m.notes:
            print(f"    note: {n}")
    print(f"Enriched plants written: {total}; companies failed: {failed}")
    for path in written:
        print(f"wrote {path}")
    if args.json:
        _print_json(batch_to_dict(results))
    _print_stats(client, args)
    return 1 if failed and failed == len(results) else 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="frs-pipeline", description="Manufacturer -> plants lookup and enrichment from open EPA data."
    )
    parser.add_argument("-v", "--verbose", action="store_true")
    parser.add_argument("--timeout", type=float, default=15.0, help="HTTP timeout in seconds (max 15)")
    parser.add_argument("--retries", type=int, default=2)
    parser.add_argument("--min-interval", type=float, default=0.25, help="minimum seconds between HTTP requests")
    sub = parser.add_subparsers(dest="command", required=True)

    def add_search_opts(sp: argparse.ArgumentParser) -> None:
        sp.add_argument(
            "--sources", default="tri_parent,echo_name,frs_name", help=f"comma list from {','.join(SEARCH_SOURCES)}"
        )
        sp.add_argument("--state", help="filter candidates by 2-letter state")
        sp.add_argument(
            "--manufacturing-only", action="store_true", help="drop candidates whose known NAICS are outside 31-33"
        )
        sp.add_argument(
            "--exclude-closed", action="store_true", help="drop plants TRI marks as closed (default: rank them last)"
        )
        sp.add_argument("--max-per-source", type=int, default=500, help="rows to read from each search source")

    def add_enrich_opts(sp: argparse.ArgumentParser) -> None:
        sp.add_argument(
            "--no-releases", action="store_true", help="never request individual TRI forms' release quantities"
        )
        sp.add_argument(
            "--detailed-releases",
            action="store_true",
            help="request on-site releases by medium, one call per chemical (default: only if ECHO has no totals)",
        )
        sp.add_argument(
            "--full-naics",
            action="store_true",
            help="look up NAICS for every program id (default: only if ECHO has no NAICS)",
        )

    s = sub.add_parser("search", help="find plants for a manufacturer name")
    s.add_argument("name")
    s.add_argument("--limit", type=int, default=25, help="rows to display (0 = all)")
    s.add_argument("--json", action="store_true")
    s.add_argument("--out")
    add_search_opts(s)
    s.set_defaults(func=cmd_search)

    e = sub.add_parser("enrich", help="enrich one or more registry_ids")
    e.add_argument("registry_ids", nargs="+")
    e.add_argument("--bulk-dir", help="directory with FRS state bulk CSVs / NEI process CSVs")
    add_enrich_opts(e)
    e.add_argument("--json", action="store_true", help="print full JSON (default unless --summary)")
    e.add_argument("--summary", action="store_true", help="print a short human summary")
    e.add_argument("--out", help="write .json or .csv")
    e.set_defaults(func=cmd_enrich)

    p = sub.add_parser("pipeline", help="search a manufacturer, dedupe plants, enrich and export")
    p.add_argument("name")
    p.add_argument("--limit", type=int, default=5)
    p.add_argument("--bulk-dir", help="directory with FRS state bulk CSVs / NEI process CSVs")
    add_enrich_opts(p)
    p.add_argument("--out", help="write .json or .csv")
    p.add_argument("--csv", help="write a flat CSV (with or without --out)")
    p.add_argument("--json", action="store_true", help="also print full JSON")
    add_search_opts(p)
    p.set_defaults(func=cmd_pipeline)

    b = sub.add_parser("batch", help="run the pipeline for every company name in a CSV or TXT file")
    b.add_argument("input_file", help=".csv with a company-name column, or .txt with one company per line")
    b.add_argument(
        "--name-col", help="CSV column holding company names (default: company/company_name/name or first column)"
    )
    b.add_argument("--limit-per-company", type=int, default=5, help="plants to enrich per company (default 5)")
    b.add_argument("--bulk-dir", help="directory with FRS state bulk CSVs / NEI process CSVs")
    add_enrich_opts(b)
    b.add_argument("--out", help="write combined JSON")
    b.add_argument("--csv", help="write a combined flat CSV with query_company as the first column")
    b.add_argument("--json", action="store_true", help="also print full JSON")
    add_search_opts(b)
    b.set_defaults(func=cmd_batch)

    for sp in (s, e, p, b):
        sp.add_argument("--cache-dir", help="cache EPA JSON responses in this directory (default: no cache)")
        sp.add_argument("--log-json", action="store_true", help="print endpoint stats as one JSON line on stderr")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.WARNING, format="%(levelname)s %(name)s: %(message)s"
    )
    try:
        return args.func(args)
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
