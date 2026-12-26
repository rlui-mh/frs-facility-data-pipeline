from __future__ import annotations

import gzip
import json
from pathlib import Path
from typing import Any

import pytest

FIXTURES = Path(__file__).parent / "fixtures"


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption("--live", action="store_true", default=False, help="run live EPA API smoke tests")


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if config.getoption("--live"):
        return
    skip = pytest.mark.skip(reason="live test: pass --live to run")
    for item in items:
        if "live" in item.keywords:
            item.add_marker(skip)


@pytest.fixture(scope="session")
def samples() -> dict[str, Any]:
    with gzip.open(FIXTURES / "epa_samples.json.gz", "rt") as fh:
        return json.load(fh)


class FakeEpaClient:
    """Offline stand-in for EpaClient backed by real saved EPA payloads."""

    def __init__(self, samples: dict[str, Any]) -> None:
        self.s = samples
        self.request_count = 0
        self.calls: list[str] = []

    def _hit(self, name: str) -> None:
        self.request_count += 1
        self.calls.append(name)

    def search_tri_by_parent(self, name: str, limit: int = 500):
        self._hit("tri_parent")
        return self.s.get(f"tri_parent_{name.lower()}", [])[:limit]

    def search_tri_by_facility_name(self, name: str, limit: int = 500):
        self._hit("tri_name")
        return []

    def search_frs_by_name(self, name: str, limit: int = 500, begins_with: bool = False):
        self._hit("frs_name")
        # Real facility-site rows for the sampled plants, as a name search would return them.
        return [self.s[k][0] for k in self.s if k.startswith("site_")][:limit]

    def search_echo_by_name(self, name: str, max_rows: int = 500, naics: str | None = None):
        self._hit("echo_name")
        res = self.s["echo_qid_honda"]["Results"]
        return int(res["QueryRows"]), res["Facilities"][:max_rows]

    def get_facility_site(self, registry_id: str):
        self._hit("site")
        rows = self.s.get(f"site_{registry_id}") or []
        return rows[0] if rows else None

    def get_programs(self, registry_id: str):
        self._hit("programs")
        return self.s.get(f"programs_{registry_id}", [])

    def get_naics_for_program(self, program_id: str):
        self._hit("naics")
        rows = []
        for rid, tuples in self.s["naics_by_registry"].items():
            for queried_acr, pid, row_acr, code, primary in tuples:
                if pid == program_id:
                    rows.append(
                        {"pgm_sys_acrnm": row_acr, "pgm_sys_id": pid, "naics_code": code, "primary_indicator": primary}
                    )
        return rows

    def get_echo_dfr(self, registry_id: str):
        self._hit("dfr")
        d = self.s.get(f"dfr_{registry_id}")
        return d["Results"] if d else {}

    def get_tri_facilities(self, registry_id: str):
        self._hit("tri_fac")
        return self.s.get(f"tri_{registry_id}", [])

    def get_tri_forms(self, tri_facility_id: str):
        self._hit("tri_forms")
        return self.s.get(f"forms_{tri_facility_id}", [])

    def get_tri_releases(self, doc_ctrl_num: str):
        self._hit("tri_rel")
        for k, v in self.s.items():
            if k.startswith("releases_"):
                for item in v:
                    if item["doc_ctrl_num"] == doc_ctrl_num:
                        return item["releases"] if isinstance(item["releases"], list) else []
        return []

    def get_ghgrp_facility(self, registry_id: str):
        self._hit("ghgrp")
        return self.s.get(f"ghg_{registry_id}", [])

    def get_ghgrp_emissions(self, facility_id: str):
        self._hit("ghgrp_emis")
        return self.s.get(f"ghg_emis_{facility_id}", [])


@pytest.fixture
def fake_client(samples):
    return FakeEpaClient(samples)


@pytest.fixture
def bulk_dir(samples, tmp_path):
    """Write the saved FRS bulk extract and NEI samples back out as bulk CSV files."""
    import csv

    bulk = samples["bulk_affiliations_contacts"]
    by_state: dict[str, dict[str, list[dict]]] = {}
    for rid, sections in bulk.items():
        st = sections["FACILITY"][0]["STATE_CODE"]
        b = by_state.setdefault(st, {"ORGANIZATION": [], "CONTACT": [], "FACILITY": []})
        b["ORGANIZATION"].extend(sections["ORGANIZATION"])
        b["CONTACT"].extend(sections["CONTACT"])
        b["FACILITY"].extend(sections["FACILITY"])
    for st, sections in by_state.items():
        for sec, rows in sections.items():
            with (tmp_path / f"{st}_{sec}_FILE.CSV").open("w", newline="") as fh:
                w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
                w.writeheader()
                w.writerows(rows)
    nei = samples["nei2023_process_samples"]
    rows = [r for v in nei.values() for r in v["rows"]]
    with (tmp_path / "nei2023_process_sample.csv").open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    return tmp_path
