from __future__ import annotations

import csv
import json

import pytest
import requests

from frs_pipeline.bulk import BulkIndex
from frs_pipeline.cli import main
from frs_pipeline.client import EpaApiError, EpaClient
from frs_pipeline.discovery import enrich_plant, export, run_pipeline, search_manufacturer
from frs_pipeline.models import EnrichedPlant, Plant, ReleaseYear

HONDA_AL = "110012234251"
NUCOR_AR = "110000452180"
HONDA_IN = "110037389260"


def test_search_honda_dedupes_and_ranks_tri_parent_first(fake_client):
    m = search_manufacturer(fake_client, "Honda")
    ids = [p.registry_id for p in m.plants]
    assert len(ids) == len(set(ids)), "registry_ids must be deduplicated"
    assert m.source_counts["tri_parent"] == 10
    assert m.source_counts["echo_name"] == 2284
    tri_parent = [p for p in m.plants if "tri_parent" in p.matched_via]
    assert len(tri_parent) == 10
    assert all("tri_parent" in p.matched_via for p in m.plants[:10])
    honda_al = next(p for p in m.plants if p.registry_id == HONDA_AL)
    assert "tri_parent" in honda_al.matched_via and "frs_name" in honda_al.matched_via
    assert honda_al.tri_parent_company == "AMERICAN HONDA MOTOR CO INC"


def test_search_nucor_parent_finds_subsidiaries(fake_client):
    m = search_manufacturer(fake_client, "Nucor", sources=["tri_parent"])
    names = {p.name for p in m.plants}
    assert m.source_counts == {"tri_parent": 92}
    assert any("VULCRAFT" in (n or "") for n in names), "parent search catches subsidiaries"
    assert any(p.registry_id == NUCOR_AR for p in m.plants)


def test_enrich_honda_alabama_core_programs_tri(fake_client):
    e = enrich_plant(fake_client, HONDA_AL)
    p = e.plant
    assert p.name.startswith("HONDA DEVELOPMENT & MANUFACTURING OF AMERICA")
    assert (p.city, p.state, p.epa_region) == ("LINCOLN", "AL", "04")
    assert p.latitude == pytest.approx(33.61623)
    assert p.longitude == pytest.approx(-86.15611)
    assert e.program_record_count == 27
    assert {"TRIS", "EIS", "E-GGRT", "RCRAINFO"} <= set(e.program_acronyms)
    assert "336110" in e.naics_codes
    assert e.manufacturing_naics
    # Program-id collisions (e.g. TSCA 6286 -> EIA-860 "22", FDM "447110") must be filtered out.
    assert "447110" not in e.naics_codes and "22" not in e.naics_codes
    assert e.tri_facility_id == "35096HNDMF1800H"
    assert e.tri_parent_company == "AMERICAN HONDA MOTOR CO INC"
    assert e.tri_foreign_parent_company == "HONDA MOTOR CO LTD"
    assert e.tri_latest_year == "2025"
    assert e.tri_chemical_count == 24
    public = [c for c in e.contacts if c.role == "TRI public contact"]
    assert any(c.name == "MICHELLE TURNER" and c.phone == "2053555000" for c in public)
    assert any(c.email and "HONDA" in c.email for c in public)
    assert e.pollutants and e.pollutants[0].total_with_transfers is not None
    assert e.ghgrp and e.ghgrp.reported_subparts == ["C"]
    assert e.ghgrp.latest_co2e_metric_tons and e.ghgrp.latest_co2e_metric_tons > 0
    assert e.air_permit_universe == "Major Emissions"
    assert any("bulk" in n for n in e.notes)


def test_enrich_nucor_with_bulk_affiliations_contacts_equipment(fake_client, bulk_dir):
    bulk = BulkIndex(bulk_dir)
    assert bulk.available
    e = enrich_plant(fake_client, NUCOR_AR, bulk=bulk)
    p = e.plant
    assert p.name == "NUCOR STEEL - BLYTHEVILLE FACILITY"
    assert (p.state, p.epa_region) == ("AR", "06")
    assert p.latitude == pytest.approx(35.936741)
    aff = {(a.affiliation_type, a.org_name) for a in e.affiliations}
    assert ("OWNER", "NUCOR CORPORATION") in aff
    assert any(t == "OPERATOR" and "NUCOR STEEL ARKANSAS" in n for t, n in aff)
    assert any(t == "PARENT COMPANY" and n == "NUCOR CORP" for t, n in aff)
    assert not any(a.affiliation_type == "MAILING ADDRESS" for a in e.affiliations)
    assert e.tri_parent_company == "NUCOR CORP"
    assert e.tri_latest_year == "2025"
    assert any(c.source == "frs_bulk_contact" and c.title == "ENVIRONMENTAL ENGINEER" for c in e.contacts)
    units = [s for s in e.equipment_signals if s.kind == "emissions_unit"]
    assert len(units) == 100
    assert any(u.unit_type == "Boiler" for u in units)
    assert e.ghgrp and set(e.ghgrp.reported_subparts) == {"C", "Q"}


def test_enrich_honda_indiana_bulk_owner_operator(fake_client, bulk_dir):
    e = enrich_plant(fake_client, HONDA_IN, bulk=BulkIndex(bulk_dir), with_releases=False)
    types = {a.affiliation_type for a in e.affiliations}
    assert {"OWNER", "OPERATOR", "PARENT COMPANY"} <= types
    units = [s for s in e.equipment_signals if s.kind == "emissions_unit"]
    assert len(units) == 6
    assert e.tri_latest_year == "2025"


def test_export_json_and_csv(fake_client, tmp_path):
    m, plants = run_pipeline(fake_client, "Honda", limit=2, sources=["tri_parent"])
    assert len(plants) == 2
    j = export(tmp_path / "out.json", m, plants)
    data = json.loads(j.read_text())
    assert data["manufacturer"] == "Honda" and len(data["plants"]) == 2
    c = export(tmp_path / "out.csv", m, plants)
    rows = list(csv.DictReader(c.open()))
    assert len(rows) == 2 and "registry_id" in rows[0]


def test_flat_row_has_key_columns(fake_client, bulk_dir):
    e = enrich_plant(fake_client, NUCOR_AR, bulk=BulkIndex(bulk_dir))
    row = e.to_flat_row()
    assert row["owners"] == "NUCOR CORPORATION"
    assert row["tri_latest_year"] == "2025"
    assert isinstance(e, EnrichedPlant)


def test_cli_search_offline(fake_client, monkeypatch, capsys):
    from frs_pipeline import cli

    monkeypatch.setattr(cli, "EpaClient", lambda **kw: fake_client)
    assert main(["search", "Honda", "--limit", "3"]) == 0
    out = capsys.readouterr().out
    assert "tri_parent=10" in out
    assert HONDA_AL in out or "HONDA" in out


class _Resp:
    def __init__(self, status: int, payload=None):
        self.status_code = status
        self._payload = payload
        self.url = "https://example.test"
        self.text = json.dumps(payload)

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(str(self.status_code))


def test_client_retries_transient_errors_and_caps_timeout():
    class Session:
        headers: dict = {}

        def __init__(self):
            self.calls = []
            self.responses = [_Resp(503), _Resp(200, [{"registry_id": HONDA_AL}])]

        def get(self, url, params=None, timeout=None):
            self.calls.append(timeout)
            return self.responses.pop(0)

    s = Session()
    s.headers = {}
    c = EpaClient(timeout=90, retries=2, min_interval=0, backoff=0, session=s)
    assert c.timeout == 15.0
    assert c.get_facility_site(HONDA_AL) == {"registry_id": HONDA_AL}
    assert s.calls == [15.0, 15.0]


def test_client_404_means_no_rows():
    class Session:
        headers: dict = {}

        def get(self, url, params=None, timeout=None):
            return _Resp(404, {"error": "not available"})

    c = EpaClient(min_interval=0, session=Session())
    assert c.get_programs("0") == []


def test_client_retries_connection_dropped_mid_body():
    class Session:
        headers: dict = {}
        calls = 0

        def get(self, url, params=None, timeout=None):
            self.calls += 1
            raise requests.exceptions.ChunkedEncodingError("cut")

    s = Session()
    c = EpaClient(retries=1, min_interval=0, backoff=0, session=s)
    m, plants = run_pipeline(c, "Nucor", sources=["tri_parent"])
    assert s.calls == 2 and plants == []
    assert "tri_parent failed" in m.notes[0]


def test_echo_report_error_is_raised():
    class Session:
        headers: dict = {}

        def get(self, url, params=None, timeout=None):
            return _Resp(200, {"Results": {"Error": {"ErrorMessage": "bad id"}}})

    with pytest.raises(EpaApiError, match="bad id"):
        EpaClient(min_interval=0, session=Session()).get_echo_dfr("0")


def test_closed_plants_are_flagged_and_ranked_last(fake_client):
    m = search_manufacturer(fake_client, "Nucor", sources=["tri_parent"])
    assert [p.registry_id for p in m.plants if p.tri_closed] == [p.registry_id for p in m.plants[-3:]]
    assert {p.registry_id for p in m.plants[-3:]} == {"110000356338", "110071434011", "110069443221"}
    kept = search_manufacturer(fake_client, "Nucor", sources=["tri_parent"], exclude_closed=True)
    assert len(kept.plants) == 89


def test_site_with_one_open_tri_id_is_not_closed(fake_client, samples):
    row = samples["tri_parent_nucor"][0]
    rows = [{**row, "fac_closed_ind": "1"}, {**row, "tri_facility_id": "OTHER", "fac_closed_ind": "0"}]
    fake_client.search_tri_by_parent = lambda name, limit=500: rows
    (plant,) = search_manufacturer(fake_client, "Nucor", sources=["tri_parent"]).plants
    assert plant.tri_closed is False


@pytest.mark.parametrize(
    "tri_closed, air, expected",
    [
        (True, None, "closed"),
        (None, "Permanently Closed", "closed"),
        (True, "Operating", "conflicting"),
        (False, "Permanently Closed", "conflicting"),
        (False, "Operating", "operating"),
        (False, None, "unknown"),
    ],
)
def test_plant_status(tri_closed, air, expected):
    e = EnrichedPlant(plant=Plant("1", tri_closed=tri_closed), air_permit_status=air)
    assert e.plant_status == expected == e.to_dict()["plant_status"]


def test_parent_duns(fake_client):
    m = search_manufacturer(fake_client, "Nucor", sources=["tri_parent"])
    assert sum(p.tri_parent_duns is not None for p in m.plants) == 91
    assert "NA" not in {p.tri_parent_duns for p in m.plants}
    e = enrich_plant(fake_client, HONDA_AL)
    assert e.tri_parent_duns == "008860389"
    assert e.tri_foreign_parent_duns is None  # EPA sent "NA"


def test_default_enrichment_skips_redundant_requests(fake_client):
    e = enrich_plant(fake_client, HONDA_AL)
    assert fake_client.request_count == 7
    assert "naics" not in fake_client.calls and "tri_rel" not in fake_client.calls
    full = enrich_plant(fake_client, HONDA_AL, with_naics_lookup=True)
    assert set(full.naics_codes) == set(e.naics_codes)


def test_missing_echo_report_falls_back_to_per_record_requests(fake_client):
    e = enrich_plant(fake_client, HONDA_IN)  # no ECHO report in the fixtures
    assert "336110" in e.naics_codes
    assert "naics" in fake_client.calls and "tri_rel" in fake_client.calls
    fake_client.calls.clear()
    enrich_plant(fake_client, HONDA_IN, with_releases=False)
    assert "tri_rel" not in fake_client.calls


def test_release_amounts_keep_separate_meanings_and_units(fake_client):
    e = enrich_plant(fake_client, NUCOR_AR, detailed_releases=True)
    by_name = {p.name: p for p in e.pollutants}
    zinc = by_name["Zinc compounds"]
    assert zinc.total_release == pytest.approx(5367.13) and zinc.unit == "lb"
    assert (zinc.total_with_transfers, zinc.total_with_transfers_year) == (13243986, "2024")
    dioxin = by_name["Dioxin and dioxin-like compounds"]
    assert (dioxin.total_release, dioxin.unit, dioxin.total_with_transfers) == (1.38, "g", 1)


def test_sales_signals_in_flat_row(fake_client, bulk_dir):
    row = enrich_plant(fake_client, NUCOR_AR, bulk=BulkIndex(bulk_dir)).to_flat_row()
    assert (row["plant_status"], row["tri_closed"]) == ("operating", False)
    assert row["tri_parent_duns"] == "003446796"
    assert (row["inspections_5yr"], row["last_inspection"]) == (6, "2026-05-21")
    assert (row["formal_actions_5yr"], row["penalties_5yr_usd"]) == (3, 15042)
    assert (row["tri_total_lb_latest"], row["tri_total_lb_latest_year"]) == (15228752, "2024")
    assert row["tri_total_change_1yr_pct"] == -1.4
    assert row["tri_total_change_5yr_pct"] == -20.0
    assert row["tri_total_lb_by_year"].startswith("2024=15228752; 2023=15443672")
    assert row["equipment_capacities"]


def test_dfr_chemical_totals_sum_duplicate_chemicals():
    from frs_pipeline.discovery import _dfr_chemical_totals

    dfr = {
        "TRIReleases": {
            "Header": [{"Year1": "2023", "Year2": "2024"}],
            "Chemicals": [
                {"ChemicalName": "Zinc compounds", "Year1Pounds": "1", "Year2Pounds": "100"},
                {"ChemicalName": "ZINC COMPOUNDS", "Year1Pounds": "2", "Year2Pounds": "50.5"},
                {"ChemicalName": "Lead", "Year1Pounds": "3", "Year2Pounds": "7"},
                {"ChemicalName": "Copper", "Year2Pounds": ""},
            ],
        }
    }
    year, totals = _dfr_chemical_totals(dfr)
    assert year == "2024"
    assert totals == {"zinc compounds": 150.5, "lead": 7.0}


def test_release_change_needs_the_exact_base_year():
    e = EnrichedPlant(
        plant=Plant("1"), release_history=[ReleaseYear("2024", total_lb=5), ReleaseYear("2021", total_lb=9)]
    )
    assert e.release_change_pct(1) is None


def test_plant_without_echo_data_has_blank_signals():
    row = EnrichedPlant(plant=Plant("1")).to_flat_row()
    assert row["inspections_5yr"] is None and row["penalties_5yr_usd"] is None
    assert row["tri_total_lb_latest"] is None and row["plant_status"] == "unknown"


def test_capped_searches_are_noted(fake_client):
    m = search_manufacturer(fake_client, "Honda", max_per_source=3)
    assert len(m.notes) == 3
    assert any("echo_name: only 3 of 2284" in n for n in m.notes)
    assert not search_manufacturer(fake_client, "Nucor", sources=["tri_parent"]).notes


def test_failed_site_lookup_is_not_reported_as_missing(fake_client):
    def fail(registry_id):
        raise EpaApiError("timeout")

    fake_client.get_facility_site = fail
    notes = enrich_plant(fake_client, HONDA_AL).notes
    assert any("lookup failed" in n for n in notes) and not any("not found" in n for n in notes)


def test_bulk_pipeline_fetches_programs_once(fake_client, bulk_dir):
    run_pipeline(fake_client, "Honda", limit=1, sources=["tri_parent"], bulk_dir=bulk_dir)
    assert fake_client.calls.count("programs") == 1


def test_cli_pipeline_csv_without_out(fake_client, monkeypatch, tmp_path, capsys):
    from frs_pipeline import cli

    monkeypatch.setattr(cli, "EpaClient", lambda **kw: fake_client)
    path = tmp_path / "x.csv"
    assert main(["pipeline", "Honda", "--limit", "1", "--csv", str(path)]) == 0
    assert len(list(csv.DictReader(path.open()))) == 1
    assert f"wrote {path}" in capsys.readouterr().out


@pytest.mark.live
def test_live_enrich_honda_alabama():
    c = EpaClient(timeout=15)
    e = enrich_plant(c, HONDA_AL)
    assert e.plant.state == "AL"
    assert e.program_record_count > 10
    assert e.tri_facility_id == "35096HNDMF1800H"
    assert e.tri_latest_year is not None


def test_normalize_company_name_strips_legal_suffixes():
    from frs_pipeline.discovery import company_search_terms, normalize_company_name

    assert normalize_company_name("Nucor Corporation") == "Nucor"
    assert normalize_company_name("Nucor Corp.") == "Nucor"
    assert normalize_company_name("Honda Motor Co., Ltd.") == "Honda Motor"
    assert normalize_company_name("Space Exploration Technologies Corp") == "Space Exploration Technologies"
    assert normalize_company_name("Acme Holdings LLC") == "Acme"
    assert normalize_company_name("Acme L.L.C.") == "Acme"
    assert normalize_company_name("  Tesla, Inc. ") == "Tesla"
    assert normalize_company_name("Incorporated") == "Incorporated"
    assert normalize_company_name("Nucor") == "Nucor"
    assert company_search_terms("Nucor, Inc.") == ["Nucor"]
    assert company_search_terms("SpaceX, Space Exploration Technologies") == [
        "SpaceX",
        "Space Exploration Technologies",
    ]


def test_search_normalizes_suffix_and_merges_aliases(fake_client):
    plain = search_manufacturer(fake_client, "Honda")
    corp = search_manufacturer(fake_client, "Honda Motor Co., Inc.")
    # "Honda Motor Co., Inc." normalizes to "Honda Motor", which the fake TRI parent fixture does not key on,
    # so compare the normalization itself and alias merging separately.
    assert corp.query == "Honda Motor Co., Inc."
    assert any("searched as 'Honda Motor'" in n for n in corp.notes)

    calls_before = len(fake_client.calls)
    merged = search_manufacturer(fake_client, "Honda,Nucor")
    ids = [p.registry_id for p in merged.plants]
    assert len(ids) == len(set(ids)), "aliases must be deduplicated by registry_id"
    nucor = search_manufacturer(fake_client, "Nucor", sources=["tri_parent"])
    assert {p.registry_id for p in plain.plants} <= set(ids)
    assert len(fake_client.calls) > calls_before
    open_plants = [p for p in merged.plants if not p.tri_closed]
    tri_parent_positions = [i for i, p in enumerate(open_plants) if "tri_parent" in p.matched_via]
    assert tri_parent_positions == list(range(len(tri_parent_positions))), "TRI parent matches still rank first"
    assert merged.source_counts["tri_parent"] >= plain.source_counts["tri_parent"]
    assert nucor.plants


def test_batch_reads_csv_and_txt(tmp_path):
    from frs_pipeline.discovery import read_company_list

    csv_path = tmp_path / "companies.csv"
    csv_path.write_text("id,Company Name\n1,Honda\n2,Nucor\n3,honda\n4,\n", encoding="utf-8")
    assert read_company_list(csv_path) == ["Honda", "Nucor"]
    csv2 = tmp_path / "other.csv"
    csv2.write_text("Account,Owner\nHonda,x\nNucor,y\n", encoding="utf-8")
    assert read_company_list(csv2) == ["Honda", "Nucor"]
    assert read_company_list(csv2, "Owner") == ["x", "y"]
    txt = tmp_path / "companies.txt"
    txt.write_text("# comment\nHonda\n\nNucor\n", encoding="utf-8")
    assert read_company_list(txt) == ["Honda", "Nucor"]


def test_cli_batch_csv_and_txt_write_query_company(fake_client, monkeypatch, tmp_path, capsys):
    import frs_pipeline.cli as cli

    monkeypatch.setattr(cli, "EpaClient", lambda **kw: fake_client)
    src = tmp_path / "companies.csv"
    src.write_text("company\nHonda\nNucor\n", encoding="utf-8")
    out = tmp_path / "plants.csv"
    assert main(["batch", str(src), "--limit-per-company", "1", "--csv", str(out)]) == 0
    rows = list(csv.DictReader(out.open()))
    assert list(rows[0].keys())[0] == "query_company"
    assert [r["query_company"] for r in rows] == ["Honda", "Nucor"]

    txt = tmp_path / "companies.txt"
    txt.write_text("Honda\n# skip\n\nNucor\n", encoding="utf-8")
    js = tmp_path / "plants.json"
    assert main(["batch", str(txt), "--limit-per-company", "1", "--out", str(js)]) == 0
    payload = json.loads(js.read_text())
    assert [c["query_company"] for c in payload["companies"]] == ["Honda", "Nucor"]


def test_cli_batch_continues_past_company_errors(fake_client, monkeypatch, tmp_path, capsys):
    import frs_pipeline.cli as cli
    import frs_pipeline.discovery as discovery

    monkeypatch.setattr(cli, "EpaClient", lambda **kw: fake_client)
    real = discovery.run_pipeline

    def flaky(client, name, **kw):
        if name == "Broken":
            raise RuntimeError("boom")
        return real(client, name, **kw)

    monkeypatch.setattr(discovery, "run_pipeline", flaky)
    src = tmp_path / "companies.txt"
    src.write_text("Honda\nBroken\nNucor\n", encoding="utf-8")
    out = tmp_path / "plants.csv"
    assert main(["batch", str(src), "--limit-per-company", "1", "--csv", str(out)]) == 0
    rows = list(csv.DictReader(out.open()))
    assert [r["query_company"] for r in rows] == ["Honda", "Nucor"]
    assert "Broken: error: RuntimeError: boom" in capsys.readouterr().out


def test_client_disk_cache_hit_miss_and_stats(tmp_path):
    class Session:
        headers: dict = {}

        def __init__(self):
            self.calls = 0

        def get(self, url, params=None, timeout=None):
            self.calls += 1
            return _Resp(200, [{"registry_id": HONDA_AL}])

    s = Session()
    cache = tmp_path / "cache"
    c = EpaClient(min_interval=0, session=s, cache_dir=cache)
    first = c.get_facility_site(HONDA_AL)
    second = c.get_facility_site(HONDA_AL)
    assert first == second == {"registry_id": HONDA_AL}
    assert s.calls == 1
    stats = c.stats()
    assert stats["requests"] == 1
    assert stats["cache_hits"] == 1
    assert stats["errors"] == 0
    assert stats["endpoints"]["efservice/frs_facility_site"]["cache_hits"] == 1
    assert len(list(cache.glob("*.json"))) == 1

    expired = EpaClient(min_interval=0, session=s, cache_dir=cache, cache_ttl_seconds=0)
    expired.get_facility_site(HONDA_AL)
    assert s.calls == 2
    assert expired.stats()["cache_hits"] == 0
