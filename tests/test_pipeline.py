from __future__ import annotations

import csv
import json

import pytest
import requests

from frs_pipeline.bulk import BulkIndex
from frs_pipeline.cli import main
from frs_pipeline.client import EpaClient
from frs_pipeline.discovery import enrich_plant, export, run_pipeline, search_manufacturer
from frs_pipeline.models import EnrichedPlant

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
    assert e.pollutants and e.pollutants[0].total_release is not None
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
    import frs_pipeline.cli as cli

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


@pytest.mark.live
def test_live_enrich_honda_alabama():
    c = EpaClient(timeout=15)
    e = enrich_plant(c, HONDA_AL)
    assert e.plant.state == "AL"
    assert e.program_record_count > 10
    assert e.tri_facility_id == "35096HNDMF1800H"
    assert e.tri_latest_year is not None
