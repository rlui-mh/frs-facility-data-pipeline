# FRS Plant Data Pipeline

Manufacturer → plants lookup and plant enrichment built only on **open, no-API-key EPA data**:
Envirofacts (FRS, TRI, GHGRP tables) and ECHO REST services. It mirrors the GTM
"manufacturer → plants" flow: find a manufacturer's plants by name, dedupe by FRS
`registry_id`, then enrich each plant with address, lat/long, programs, NAICS, TRI parent /
latest year / contacts, pollutants, GHGRP and equipment signals.

The government-only Intergovernmental FRS API
(`https://frsqueryprd-api.epa.gov/facilityiptqueryprd/swagger-ui/index.html`) is **not** used:
it needs a NAAS `UserId`/`Password` issued only to federal, state, local and tribal agencies.

## Quickstart

```bash
cd frs-plant-data-pipeline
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

Useful flags: `--sources tri_parent,tri_name,echo_name,frs_name`, `--state XX`,
`--manufacturing-only`, `--no-releases` (skip per-chemical TRI release quantities),
`--timeout` (capped at 15 s), `--retries`, `-v`.

Run tests (offline, recorded EPA fixtures):

```bash
pytest -q            # 10 passed, 1 skipped (the live test)
pytest -q --live     # also runs the live EPA test
```

## Best way to query manufacturers by name

No single open endpoint answers "all plants of manufacturer X", so the pipeline unions three
searches and dedupes by `registry_id`:

| Source | Endpoint | Strength |
|---|---|---|
| **TRI parent company** (best precision) | `https://data.epa.gov/efservice/tri_facility/standardized_parent_company/CONTAINING/NUCOR/rows/0:499/JSON` | Finds subsidiaries whose plant names don't contain the manufacturer (e.g. "AMERICAN BUILDINGS COMPANY" → NUCOR CORP). TRI reporters are industrial/manufacturing sites. |
| **ECHO facility name** (broad, fast) | `https://echodata.epa.gov/echo/echo_rest_services.get_facilities?output=JSON&p_fn=Nucor` then `.../echo_rest_services.get_qid?output=JSON&qid=<QueryID>&pageno=1` | All-media name search; also returns offices/dealers, so noisier. |
| **Envirofacts FRS name** (broad) | `https://data.epa.gov/efservice/frs_facility_site/primary_name/CONTAINING/NUCOR/rows/0:499/JSON` | FRS primary name contains match (`BEGINNING` also supported). |

Results are ranked with TRI-parent matches first, then plants found by more sources.
Live "Nucor" run: `tri_parent=92, echo_name=305, frs_name=256` → **329 unique registry IDs**.

**Recommendation:** start from the TRI parent-company match for precision, add ECHO + FRS name
matches for recall, and use `--manufacturing-only` / `--state` to trim noise.

### Per-plant enrichment endpoints (all open)

- Core facility: `https://data.epa.gov/efservice/frs_facility_site/registry_id/=/<registry_id>/JSON`
- Programs: `https://data.epa.gov/efservice/frs_program_facility/registry_id/=/<registry_id>/JSON`
- NAICS: `https://data.epa.gov/efservice/frs_naics/pgm_sys_id/=/<program_id>/JSON` (`frs_naics` has no `registry_id`, so NAICS is reached via the facility's program IDs)
- Coordinates, permits, NAICS by source: `https://echodata.epa.gov/echo/dfr_rest_services.get_dfr?output=JSON&p_id=<registry_id>`
- TRI facility (parent, public/technical contacts): `https://data.epa.gov/efservice/tri_facility/epa_registry_id/=/<registry_id>/JSON`
- TRI forms (latest year, chemicals, certifying official): `https://data.epa.gov/efservice/tri_reporting_form/tri_facility_id/=/<tri_facility_id>/JSON`
- TRI release quantities by medium: `https://data.epa.gov/efservice/tri_release_qty/doc_ctrl_num/=/<doc_ctrl_num>/JSON`
- GHGRP facility: `https://data.epa.gov/efservice/pub_dim_facility/frs_id/=/<registry_id>/JSON`
- GHGRP emissions: `https://data.epa.gov/efservice/pub_facts_sector_ghg_emission/facility_id/=/<facility_id>/JSON`

## Field & "biggest gaps" coverage

| Field / gap | Open equivalent (no key) | NAAS-only Intergovernmental endpoint | Status in this pipeline |
|---|---|---|---|
| Facility name, address, NAICS, programs, EPA region | Envirofacts `frs_facility_site`, `frs_program_facility`, `frs_naics` | `/QueryRegistry`, `/QueryNaics` | ✅ live API |
| Lat/long | ECHO DFR `SpatialMetadata` (Envirofacts FRS GIS tables return 404); FRS bulk `<ST>_FACILITY_FILE.CSV` `LATITUDE83/LONGITUDE83` | `/QueryRegistryGis` | ✅ live API |
| Programs count | Envirofacts `frs_program_facility` (records + distinct acronyms) | `/QueryProgramFacility` | ✅ live API |
| Owner / operator / parent affiliations | Not on open API (`frs_organization_affiliation` → 404). FRS bulk `<ST>_ORGANIZATION_FILE.CSV`. TRI parent company and GHGRP parent company are live proxies. | `/QueryOrganization` | ⚠️ `--bulk-dir` (TRI/GHGRP parent live) |
| Contacts | TRI public/technical contacts (`tri_facility`) + TRI certifying official (`tri_reporting_form`); FRS bulk `<ST>_CONTACT_FILE.CSV` for regulatory contacts. All EHS/regulatory roles. | `/QueryContact` | ✅ TRI live; ⚠️ FRS contacts via `--bulk-dir` |
| Pollutants | TRI chemicals + release quantities by medium (`tri_reporting_form`, `tri_release_qty`) | `/QueryPollutant` | ✅ live API |
| Equipment (boilers, kilns, lines) | Proxy only: GHGRP subparts (C = stationary combustion, Q = iron & steel, …) and ECHO ICIS-Air permit universe (e.g. "Major Emissions"); NEI 2023 process bulk files give emissions units | `/QueryEmissionsUnit`, `/QueryEmissionsProcess`, `/QueryEmissionsControl` | ⚠️ proxies live; NEI units via `--bulk-dir` |
| Associations (sub-facility ↔ facility, dedupe) | Not on open API; FRS bulk supplemental-interest file | `/QueryAssociation` | ❌ not ingested |

### Optional `--bulk-dir` mode

Point `--bulk-dir` (or `FRS_BULK_DIR`) at a directory with free EPA "FRS state combined" downloads
and/or NEI process CSVs (loose or inside `.zip`):

- `<ST>_ORGANIZATION_FILE.CSV` – OWNER / OPERATOR / PARENT COMPANY affiliations
- `<ST>_CONTACT_FILE.CSV` – regulatory contacts (name, title, phone, email)
- `<ST>_FACILITY_FILE.CSV` – LATITUDE83 / LONGITUDE83
- `<ST>_SUPP_INTEREST_FILE.CSV` – supplemental program links
- NEI process CSVs (e.g. `emis_sum_proc_*.csv`) – emissions units (equipment signals)

Nothing is downloaded automatically.

## Real sample output (live API-only run)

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

Both plants matched via all three sources (`tri_parent; echo_name; frs_name`).
`affiliations` is empty in API-only mode. From the downloaded AL FRS bulk organization file
(what `--bulk-dir` would add):

- 110001138769: OWNER/OPERATOR = NUCOR CORPORATION; OWNER = MAGNATRAX CORPORATION (older); OPERATOR = AMERICAN BUILDINGS COMPANY; TRI PARENT COMPANY = NUCOR CORP
- 110057474193: OWNER/OPERATOR = NUCOR STEEL BIRMINGHAM INC; TRI PARENT COMPANY = NUCOR CORP (and HARSCO CORP on TRI id 35234SRMLL2301S); GHGRP PARENT OWNER = NUCOR CORP

## Layout

```
src/frs_pipeline/client.py     HTTP client for Envirofacts + ECHO (15 s timeout, retries, throttling)
src/frs_pipeline/discovery.py  manufacturer search, dedupe, enrichment, export
src/frs_pipeline/bulk.py       optional local FRS / NEI bulk CSV index
src/frs_pipeline/models.py     dataclasses
src/frs_pipeline/cli.py        search / enrich / pipeline commands
tests/                         offline tests with recorded EPA fixtures
```

Data is public EPA data; contacts are regulatory (EHS) contacts, not maintenance roles.
