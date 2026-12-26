<h1 align="center">FRS Facility Data Pipeline</h1>

<p align="center">Find a manufacturer's plants and enrich each one from open EPA data. No API key required.</p>

<p align="center">
  <a href="https://github.com/rlui-mh/frs-facility-data-pipeline/actions/workflows/ci.yml"><img src="https://github.com/rlui-mh/frs-facility-data-pipeline/actions/workflows/ci.yml/badge.svg?branch=main" alt="CI status" /></a>
  <a href="https://www.python.org/"><img src="https://img.shields.io/badge/python-3.10%2B-blue" alt="Python 3.10+" /></a>
  <a href="./LICENSE"><img src="https://img.shields.io/badge/license-MIT-green" alt="MIT license" /></a>
  <img src="https://img.shields.io/badge/API%20key-not%20required-brightgreen" alt="No API key required" />
</p>

<p align="center">
  <a href="#quick-start"><strong>Quick Start</strong></a> ·
  <a href="#what-it-pulls">What It Pulls</a> ·
  <a href="https://www.richardlui.dev/shits-and-gigs/spacex-findings">SpaceX Example</a> ·
  <a href="#cli-reference">CLI Reference</a> ·
  <a href="#architecture">Architecture</a>
</p>

<p align="center">
  <img src="./docs/pipeline-flowchart.png" alt="From Company Name to Facility Data: The EPA FRS Pipeline — Discover, Dedupe &amp; Rank, Enrich, Output" width="100%" />
</p>

Give `frs-pipeline` a company name and it returns that company's facilities, each enriched into one row of a
46-column CSV (or JSON). It reads the open Envirofacts FRS, TRI and GHGRP tables and the ECHO REST services,
which need no key or account.

The government-only Intergovernmental FRS API is **not** used: it requires a NAAS `UserId`/`Password` issued
only to federal, state, local and tribal agencies.

## What you get

- **One name in, plants out.** Search, dedupe, enrich and export in a single command.
- **Batch lists.** Run a CSV or TXT file of company names. No CRM IDs needed.
- **Aliases.** `"SpaceX,Space Exploration Technologies"` searches both names; trailing legal suffixes are stripped (`"Nucor Corporation"` is searched as `"Nucor"`).
- **Joined on one key.** Every EPA program record is joined through the FRS `registry_id`.
- **Disk cache.** `--cache-dir` reuses EPA responses for 24 hours.
- **Open.** MIT licensed, Python 3.10+, one runtime dependency (`requests`).

## Quick Start

```bash
git clone https://github.com/rlui-mh/frs-facility-data-pipeline.git
cd frs-facility-data-pipeline
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"

# One company: search -> dedupe -> enrich the top 10 -> flat CSV
frs-pipeline pipeline "Nucor" --limit 10 --csv out/nucor.csv

# A list of companies (CSV or TXT), reusing cached EPA responses for 24 hours
frs-pipeline batch companies.csv --limit-per-company 5 --csv out/plants.csv --cache-dir .cache/epa
```

For a CSV input, the company column is named `company`, `company_name` or `name`, or you pick it with
`--name-col`. A TXT input has one company per line; blank lines and `#` comments are ignored. The combined
batch CSV starts with a `query_company` column so you can join it back to your own spreadsheet. A company
that fails is noted and the batch continues.

Other common runs:

```bash
frs-pipeline search "Honda" --state AL --manufacturing-only --json   # candidate plants only
frs-pipeline enrich 110057474193 --summary                          # enrich known registry_ids
frs-pipeline pipeline "Nucor" --limit 5 --bulk-dir data/bulk         # add local FRS / NEI bulk files
```

Every command prints a short endpoint summary (requests, errors, cache hits, elapsed time). Add
`--log-json` to get that summary as one JSON line on stderr.

## Real Example: SpaceX

```bash
frs-pipeline pipeline "SpaceX,Space Exploration Technologies" --limit 10 --csv spacex.csv
```

- **90 unique SpaceX facility `registry_id`s** across the three search endpoints (`tri_parent=3`, `echo_name=93`, `frs_name=79`).
- **Hawthorne HQ** (`110037380642`): 152,140 lb of total TRI releases in 2024 across 8 chemicals, 8 EPA program systems, 5 inspections in 5 years, and $40,000 in penalties.
- **CIDCO Park, Cocoa, FL** (`110071286604`): 39,079 lb of total TRI releases in 2024 across 5 chemicals.
- **Starlink Factory, Bastrop, TX** (`110071674427`): 7,956 lb of copper compounds in 2024.

The full write-up, including Starbase, Launch Complex 40, McGregor and the lesser-known Southern California
sites, is at [richardlui.dev/shits-and-gigs/spacex-findings](https://www.richardlui.dev/shits-and-gigs/spacex-findings).

## What It Pulls

| Field | Why it's useful | Open source (no key) | Intergovernmental API (NAAS-only) |
|---|---|---|---|
| **FRS `registry_id`** | Canonical 12-digit plant key for deduplicating and joining all EPA datasets. | Live (`frs_facility_site`, ECHO, TRI, GHGRP) | `/QueryRegistry` |
| **NAICS** | Separates real manufacturing plants (`31`–`33`) from offices/warehouses and identifies the vertical. | Live (`frs_naics` via `pgm_sys_id`, ECHO DFR) | `/QueryNaics` |
| **Certifying Official** | Name & title of the person signing the annual TRI filing—often the **Plant GM or VP**. | Live (`tri_reporting_form`) | — |
| **Programs** | Counts which EPA programs each site reports under; more programs tends to mean a bigger plant. | Live (`frs_program_facility`) | `/QueryProgramFacility` |
| **Pollutants** | What a plant emits hints at the industrial process type and throughput scale. | Live (`tri_reporting_form`, `tri_release_qty`) | `/QueryPollutant` |
| **Contacts** | Regulatory (EHS) contacts—name, phone, email (not maintenance roles). | Live (`tri_facility` public/technical); Bulk (`<ST>_CONTACT_FILE.CSV`) | `/QueryContact` |
| **Equipment** | Boiler, kiln, compressor, and line-level signals; useful as a plant-size input for facility scoring. | Live proxies (GHGRP subparts `C`, `Q`, …; ICIS-Air `Major Emissions`); Bulk (NEI 2023 process CSVs) | `/QueryEmissionsUnit`, `/QueryEmissionsProcess`, `/QueryEmissionsControl` |
| **Associations** | Links sub-facilities to parent facilities; useful for plant dedupe. | Bulk (`<ST>_SUPP_INTEREST_FILE.CSV`; not yet ingested) | `/QueryAssociation` |
| **Facility Name, Address, Lat/Long, EPA Region** | Core plant identity, rooftop coordinates, and geographic dedupe. | Live (`frs_facility_site`, ECHO DFR `SpatialMetadata`) | `/QueryRegistry`, `/QueryRegistryGis` |
| **Parent / Owner / Operator** | Connects subsidiary DBAs to the parent manufacturer and confirms active reporting (`latest_year`). | Live (`tri_facility`, GHGRP parent); Bulk (`<ST>_ORGANIZATION_FILE.CSV`) | `/QueryOrganization` |

### Status and sales-signal columns in the CSV

| Column | Meaning |
|---|---|
| `plant_status` | `closed`, `operating`, `conflicting` (TRI and the air permit disagree) or `unknown` |
| `tri_closed`, `air_permit_status` | The two inputs to `plant_status` |
| `tri_parent_duns`, `tri_foreign_parent_duns` | Parent company D&B numbers. Import as text to keep leading zeros. |
| `equipment_capacities` | Design capacity per emissions unit, where reported (needs NEI bulk files) |
| `inspections_5yr`, `last_inspection`, `formal_actions_5yr`, `penalties_5yr_usd` | EPA and state totals across statutes; blank means not reported |
| `tri_total_lb_latest`, `tri_total_lb_latest_year`, `tri_total_lb_by_year` | Plant-wide TRI pounds, on-site plus off-site |
| `tri_total_change_1yr_pct`, `tri_total_change_5yr_pct` | Change in that total; blank if the comparison year is missing |

## Architecture

### How `registry_id` works

Every EPA program (Air, Water, Hazardous Waste, TRI, Greenhouse Gas) assigns its own local ID to a site. The
**FRS `registry_id`** (a 12-digit ID like `110057474193`) is the EPA's master join key that links all of those
program records to one physical facility:

- **Direct joins:** `frs_facility_site` (`registry_id`), `frs_program_facility` (`registry_id`), `tri_facility` (`epa_registry_id`), GHGRP `pub_dim_facility` (`frs_id`), and ECHO DFR (`p_id`).
- **Two-hop joins:** Tables without `registry_id` bridge through a program ID:
  - **NAICS:** `registry_id` → `frs_program_facility.pgm_sys_id` → `frs_naics.pgm_sys_id`
  - **TRI forms & pollutants:** `registry_id` → `tri_facility.tri_facility_id` → `tri_reporting_form` (`doc_ctrl_num`, certifying official) → `tri_release_qty.doc_ctrl_num`
  - **GHGRP emissions:** `registry_id` → `pub_dim_facility.facility_id` → `pub_facts_sector_ghg_emission.facility_id`

### Combining three open endpoints, deduplicating, and ranking

No single open EPA endpoint catches every plant: name searches miss subsidiaries with a different DBA, and
TRI-only searches miss non-TRI sites. `frs-pipeline search` combines **three open endpoints**, deduplicates on
`registry_id`, and ranks the results:

1. **TRI parent company** (`tri_facility/standardized_parent_company/CONTAINING/<NAME>`): highest precision; catches subsidiaries whose facility name doesn't contain the parent name.
2. **ECHO facility name** (`echo_rest_services.get_facilities?p_fn=<NAME>`): broad, fast cross-media search.
3. **Envirofacts FRS name** (`frs_facility_site/primary_name/CONTAINING/<NAME>`): broad primary-name substring search.

A fourth source, `tri_name` (TRI facility name), is available through `--sources` but is off by default.

**Ranking order:**

1. **TRI parent matches first.** Strongest signal that a site is an active industrial plant owned by the target manufacturer.
2. **Multi-source matches next.** Plants matched by 3 or 2 endpoints rank above single-source hits, filtering out noisy name collisions.
3. **Optional trims:** `--manufacturing-only` drops candidates whose known NAICS are outside `31`–`33`, and `--state XX` keeps one state.

On a live `"Nucor"` run: `tri_parent=92`, `echo_name=305`, `frs_name=256` → **329 unique `registry_id`s**.

Plants that TRI marks as closed are ranked last; `--exclude-closed` drops them. When a source has more
matches than were read, the run prints a note: raise `--max-per-source` (default 500) to read more.

### Requests per plant

Enrichment takes about 7 requests per plant, because NAICS codes and release totals come from the one ECHO
facility report. If that report lacks them, the pipeline falls back to one request per program id or TRI form.
To always make those requests, use:

- `--full-naics`: NAICS for every program id.
- `--detailed-releases`: on-site releases by medium for the newest filing year. The ECHO totals run about a year behind.

The two release amounts are different measures. `total_release` is **on-site only**, from the TRI forms.
`total_with_transfers` is **on-site plus off-site transfers**, from ECHO. Metals are mostly transferred off
site, so the second can be thousands of times larger. Dioxins are in grams (`unit: g`).

### Optional `--bulk-dir` mode

Point `--bulk-dir` (or `FRS_BULK_DIR`) at a folder with free EPA "FRS state combined" downloads and/or NEI
process CSVs (loose or inside `.zip`):

- `<ST>_ORGANIZATION_FILE.CSV`: OWNER / OPERATOR / PARENT COMPANY affiliations
- `<ST>_CONTACT_FILE.CSV`: regulatory contacts (name, title, phone, email)
- `<ST>_FACILITY_FILE.CSV`: `LATITUDE83` / `LONGITUDE83`
- `<ST>_SUPP_INTEREST_FILE.CSV`: supplemental program links
- NEI process CSVs (e.g. `emis_sum_proc_*.csv`): emissions units (equipment signals)

Nothing is downloaded automatically.

### Layout

```
src/frs_pipeline/client.py     HTTP client for Envirofacts + ECHO (15 s timeout, retries, throttling, optional cache)
src/frs_pipeline/discovery.py  manufacturer search, dedupe, enrichment, batch runs, export
src/frs_pipeline/bulk.py       optional local FRS / NEI bulk CSV index
src/frs_pipeline/models.py     dataclasses
src/frs_pipeline/cli.py        search / enrich / pipeline / batch commands
tests/                         offline tests with recorded EPA fixtures
```

<details>
<summary>Sample output (live API-only Nucor run)</summary>

Captured before the status, DUNS and sales-signal fields were added, when every run made the
per-form release requests and labelled dioxins in pounds.

```
$ frs-pipeline pipeline "Nucor" --limit 2 --out nucor_live.json --csv nucor_live.csv
Manufacturer query: Nucor
Source hits: tri_parent=92, echo_name=305, frs_name=256
Unique candidate registry_ids: 329; enriched: 2; HTTP requests: 53

110001138769  NUCOR BUILDING GROUP ALABAMA
  address: 1150 STATE DOCKS ROAD, EUFAULA, AL 36027 | region 04 | lat/long 31.85706, -85.149364
  programs: 8 records across 8 program systems (AIR, AIRS/AFS, CEDRI, EIS, ICIS, NPDES, RCRAINFO, TRIS)
  NAICS: 332311 (manufacturing=True)
  TRI: id=36027MRCNBSTATE parent=NUCOR CORP latest_year=2025 chemicals=1
    contact [TRI public contact] DEREK THOMAS |  | 3346894104 | DEREK.THOMAS@NUCOR.COM (tri_facility)
    contact [TRI certifying official] DAVID DODGEN | GENERAL MANAGER |  |  (tri_reporting_form)
  pollutants: Lead (0.01 lb)
  ICIS-Air universe: Major Emissions

110057474193  NUCOR STEEL - BIRMINGHAM FACILITY
  address: 2301 F L SHUTTLESWORTH DR, BIRMINGHAM, AL 35234 | region 04 | lat/long 33.54539, -86.8093
  programs: 20 records across 13 program systems (AIR, AIRS/AFS, BR, CEDRI, E-GGRT, EPS, ICIS, NPDES, OSHA-OIS, PERMIT TRACKING, RCRAINFO, TRIS, TSCA)
  NAICS: 331110, 331111, 331221, 237990 (manufacturing=True)
  TRI: id=35234BRMNG4301F parent=NUCOR CORP latest_year=2025 chemicals=8
    contact [TRI public contact] JONAH SIMONS |  | 7403419724 | JONAH.SIMONS@NUCOR.COM (tri_facility)
    contact [TRI certifying official] MICHAEL HESS | VP |  |  (tri_reporting_form)
  pollutants: Zinc compounds (567.29 lb); Manganese compounds (514.26 lb); Lead compounds (401.46 lb); Mercury compounds (139.64 lb); Copper compounds (52.1 lb); Chromium compounds (...) (49.42 lb); Nickel compounds (11.08 lb); Dioxin and dioxin-like compounds (1.764 lb)
  GHGRP: year=2023 subparts=C,Q parent=NUCOR CORP (100%) co2e=78877.9
  ICIS-Air universe: Major Emissions
```

</details>

## CLI Reference

```
frs-pipeline [-v] [--timeout SECONDS] [--retries N] [--min-interval SECONDS] {search,enrich,pipeline,batch} ...
```

| Command | What it does |
|---|---|
| `search <name>` | Find candidate plants for a manufacturer name. |
| `enrich <registry_id> [...]` | Enrich one or more known FRS `registry_id`s. |
| `pipeline <name>` | Search a manufacturer, dedupe plants, enrich the top N and export. |
| `batch <input_file>` | Run `pipeline` for every company name in a `.csv` or `.txt` file. |

| Flag | Commands | Meaning |
|---|---|---|
| `--limit N` | `search`, `pipeline` | `search`: rows to display (default 25, 0 = all). `pipeline`: plants to enrich (default 5). |
| `--limit-per-company N` | `batch` | Plants to enrich per company (default 5). |
| `--name-col COL` | `batch` | CSV column holding company names (default: `company`/`company_name`/`name` or first column). |
| `--sources LIST` | `search`, `pipeline`, `batch` | Comma list from `tri_parent,tri_name,echo_name,frs_name` (default `tri_parent,echo_name,frs_name`). |
| `--state XX` | `search`, `pipeline`, `batch` | Filter candidates by 2-letter state. |
| `--manufacturing-only` | `search`, `pipeline`, `batch` | Drop candidates whose known NAICS are outside 31–33. |
| `--exclude-closed` | `search`, `pipeline`, `batch` | Drop plants TRI marks as closed (default: rank them last). |
| `--max-per-source N` | `search`, `pipeline`, `batch` | Rows to read from each search source (default 500). |
| `--bulk-dir DIR` | `enrich`, `pipeline`, `batch` | Directory with FRS state bulk CSVs / NEI process CSVs (or `FRS_BULK_DIR`). |
| `--no-releases` | `enrich`, `pipeline`, `batch` | Never request individual TRI forms' release quantities. |
| `--detailed-releases` | `enrich`, `pipeline`, `batch` | Request on-site releases by medium, one call per chemical (default: only if ECHO has no totals). |
| `--full-naics` | `enrich`, `pipeline`, `batch` | Look up NAICS for every program id (default: only if ECHO has no NAICS). |
| `--out PATH` | all | Write output (`.json`, or `.csv` for `enrich`, `pipeline`, `batch`). |
| `--csv PATH` | `pipeline`, `batch` | Write a flat CSV (with or without `--out`). Batch CSVs start with `query_company`. |
| `--json` | all | `search`, `pipeline`, `batch`: also print full JSON. `enrich`: print full JSON (the default unless `--summary`). |
| `--summary` | `enrich` | Print a short human summary. |
| `--cache-dir DIR` | all | Cache EPA JSON responses in this directory for 24 hours (default: no cache). |
| `--log-json` | all | Print endpoint stats as one JSON line on stderr. |

Global options: `-v`/`--verbose`, `--timeout` (seconds, max 15, default 15), `--retries` (default 2) and
`--min-interval` (minimum seconds between HTTP requests, default 0.25).

## Development

```bash
pip install -e ".[dev]"
pytest -q                      # offline, recorded EPA fixtures; the live test is skipped
pytest -q --live               # also runs the live EPA smoke test
ruff check src tests
ruff format --check src tests
mypy src
pip install pip-audit && pip-audit
```

CI runs the offline tests, `ruff` lint and format checks, and `mypy` on Python 3.10 and 3.12, plus
`pip-audit`, on every pull request. Contribution rules are in [AGENTS.md](./AGENTS.md).

## License

[MIT](./LICENSE)
