# FRS Facility Data Pipeline

Manufacturer → plants lookup and plant enrichment built on **open, no-API-key EPA data**
(Envirofacts FRS/TRI/GHGRP tables and ECHO REST services).

The government-only Intergovernmental FRS API
(`https://frsqueryprd-api.epa.gov/facilityiptqueryprd/swagger-ui/index.html`) is **not** used:
it requires a NAAS `UserId`/`Password` issued only to federal, state, local, and tribal agencies.

## Quickstart

```bash
cd frs-facility-data-pipeline
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"

# 1. Find candidate plants for a manufacturer name
frs-pipeline search "Nucor" --limit 25
frs-pipeline search "Honda" --state AL --manufacturing-only --json

# 2. Enrich specific FRS registry IDs
frs-pipeline enrich 110057474193 --summary
frs-pipeline enrich 110001138769 110057474193 --out plants.json

# 3. End to end: search -> dedupe -> enrich top N -> export JSON (+ flat CSV)
frs-pipeline pipeline "Nucor" --limit 5 --out out/nucor.json --csv out/nucor.csv

# Optional offline enrichment from downloaded FRS / NEI bulk CSVs
frs-pipeline pipeline "Nucor" --limit 5 --bulk-dir data/bulk --out out/nucor_bulk.json
```

## Batch: a list of company names

No CRM or HubSpot IDs are needed. Give the pipeline a CSV or TXT file of company names.
Trailing legal suffixes are stripped ("Nucor Corporation" is searched as "Nucor"), and a name
can list comma-separated aliases ("SpaceX,Space Exploration Technologies").

```bash
# companies.csv: a column named company / company_name / name, or use --name-col
frs-pipeline batch companies.csv --limit-per-company 5 --csv out/plants.csv --out out/plants.json

# companies.txt: one company per line; blank lines and # comments are ignored
frs-pipeline batch companies.txt --csv out/plants.csv --cache-dir .cache/epa
```

The combined CSV starts with a `query_company` column, so you can join it back to your own
spreadsheet. A company that fails is noted and the batch continues. `--cache-dir` reuses EPA
responses for 24 hours, and every command prints a short endpoint summary (requests, errors,
cache hits, elapsed time); add `--log-json` for that summary as JSON.

Run tests (offline, recorded EPA fixtures):

```bash
pytest -q            # offline; the live test is skipped
pytest -q --live     # also runs the live EPA test
```

## How the Identifier & Three-Endpoint Matching Work

### How `registry_id` works
Every EPA program (Air, Water, Hazardous Waste, TRI, Greenhouse Gas) assigns its own local ID to a site. The **FRS `registry_id`** (a 12-digit ID like `110057474193`) is the EPA's master join key that links all of those program records to one physical facility:

- **Direct joins:** `frs_facility_site` (`registry_id`), `frs_program_facility` (`registry_id`), `tri_facility` (`epa_registry_id`), GHGRP `pub_dim_facility` (`frs_id`), and ECHO DFR (`p_id`).
- **Two-hop joins:** Tables without `registry_id` bridge through a program ID:
  - **NAICS:** `registry_id` → `frs_program_facility.pgm_sys_id` → `frs_naics.pgm_sys_id`
  - **TRI forms & pollutants:** `registry_id` → `tri_facility.tri_facility_id` → `tri_reporting_form` (`doc_ctrl_num`, certifying official) → `tri_release_qty.doc_ctrl_num`
  - **GHGRP emissions:** `registry_id` → `pub_dim_facility.facility_id` → `pub_facts_sector_ghg_emission.facility_id`

### Combining three open endpoints, deduplicating, and ranking
No single open EPA endpoint catches every plant: name searches miss subsidiaries with a different DBA, and TRI-only searches miss non-TRI sites. `frs-pipeline search` combines **three open endpoints**, deduplicates on `registry_id`, and ranks the results:

1. **TRI parent company** (`tri_facility/standardized_parent_company/CONTAINING/<NAME>`) — highest precision; catches subsidiaries whose facility name doesn't contain the parent name.
2. **ECHO facility name** (`echo_rest_services.get_facilities?p_fn=<NAME>`) — broad, fast cross-media search.
3. **Envirofacts FRS name** (`frs_facility_site/primary_name/CONTAINING/<NAME>`) — broad primary-name substring search.

**Ranking order:**
1. **TRI parent matches first** — strongest signal that a site is an active industrial plant owned by the target manufacturer.
2. **Multi-source matches next** — plants matched by 3 or 2 endpoints rank above single-source hits, filtering out noisy name collisions.
3. **Optional trims:** `--manufacturing-only` (NAICS `31`–`33`) and `--state XX` drop non-manufacturing offices and depots.

On a live `"Nucor"` run: `tri_parent=92`, `echo_name=305`, `frs_name=256` → **329 unique `registry_id`s**.

Plants that TRI marks as closed are ranked last; `--exclude-closed` drops them. When a source has
more matches than were read, the run prints a note: raise `--max-per-source` (default 500) to read more.

### Requests per plant
Enrichment takes about 7 requests per plant, because NAICS codes and release totals come from the one
ECHO facility report. If that report lacks them, the pipeline falls back to one request per program
id or TRI form. To always make those requests, use:

- `--full-naics`: NAICS for every program id.
- `--detailed-releases`: on-site releases by medium for the newest filing year. The ECHO totals run about a year behind.

The two release amounts are different measures. `total_release` is **on-site only**, from the TRI forms.
`total_with_transfers` is **on-site plus off-site transfers**, from ECHO. Metals are mostly
transferred off site, so the second can be thousands of times larger. Dioxins are in grams (`unit: g`).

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

## Useful Fields Identified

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

## Optional `--bulk-dir` mode

Point `--bulk-dir` (or `FRS_BULK_DIR`) at a folder with free EPA "FRS state combined" downloads
and/or NEI process CSVs (loose or inside `.zip`):

- `<ST>_ORGANIZATION_FILE.CSV` – OWNER / OPERATOR / PARENT COMPANY affiliations
- `<ST>_CONTACT_FILE.CSV` – regulatory contacts (name, title, phone, email)
- `<ST>_FACILITY_FILE.CSV` – `LATITUDE83` / `LONGITUDE83`
- `<ST>_SUPP_INTEREST_FILE.CSV` – supplemental program links
- NEI process CSVs (e.g. `emis_sum_proc_*.csv`) – emissions units (equipment signals)

Nothing is downloaded automatically.

## Real sample output (live API-only run)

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

## Layout

```
src/frs_pipeline/client.py     HTTP client for Envirofacts + ECHO (15 s timeout, retries, throttling)
src/frs_pipeline/discovery.py  manufacturer search, dedupe, enrichment, export
src/frs_pipeline/bulk.py       optional local FRS / NEI bulk CSV index
src/frs_pipeline/models.py     dataclasses
src/frs_pipeline/cli.py        search / enrich / pipeline / batch commands
tests/                         offline tests with recorded EPA fixtures
```
