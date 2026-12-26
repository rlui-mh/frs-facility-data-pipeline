"""HTTP client for the open (no API key) EPA endpoints verified in the live tests.

Sources
-------
* Envirofacts Data Service API: https://data.epa.gov/efservice/<table>/<col>/<op>/<value>/.../JSON
  Tables used: frs_facility_site, frs_program_facility, frs_naics, frs_alt_name,
  tri_facility, tri_reporting_form, tri_release_qty, pub_dim_facility (GHGRP),
  pub_facts_sector_ghg_emission (GHGRP).
* ECHO REST services: https://echodata.epa.gov/echo/echo_rest_services.get_facilities /
  get_qid and dfr_rest_services.get_dfr.

Every request uses a strict timeout (default 15 s), bounded retries with backoff on
transient errors, and a minimum interval between requests (politeness).
"""

from __future__ import annotations

import logging
import time
from typing import Any
from urllib.parse import quote

import requests

log = logging.getLogger(__name__)

ENVIROFACTS = "https://data.epa.gov/efservice/"
ECHO = "https://echodata.epa.gov/echo/"
USER_AGENT = "frs-plant-data-pipeline/0.1 (personal research)"

RETRY_STATUSES = {429, 500, 502, 503, 504}


class EpaApiError(RuntimeError):
    """Raised when an EPA endpoint fails after retries or returns an error payload."""


def _segment(value: str) -> str:
    """URL-encode one Envirofacts path segment (spaces, slashes, etc.)."""
    return quote(str(value).strip(), safe="")


class EpaClient:
    """Small, polite HTTP client for Envirofacts and ECHO."""

    def __init__(
        self,
        timeout: float = 15.0,
        retries: int = 2,
        min_interval: float = 0.25,
        backoff: float = 1.0,
        session: requests.Session | None = None,
    ) -> None:
        if timeout <= 0 or timeout > 15:
            # Project rule: strict <= 15 s timeout on every HTTP call.
            timeout = 15.0
        self.timeout = timeout
        self.retries = max(0, retries)
        self.min_interval = max(0.0, min_interval)
        self.backoff = backoff
        self.session = session or requests.Session()
        self.session.headers.update({"User-Agent": USER_AGENT, "Accept": "application/json"})
        self._last_request = 0.0
        self.request_count = 0

    # ------------------------------------------------------------------ transport
    def _throttle(self) -> None:
        wait = self.min_interval - (time.monotonic() - self._last_request)
        if wait > 0:
            time.sleep(wait)

    def get_json(self, url: str, params: dict[str, Any] | None = None) -> Any:
        last_err: Exception | None = None
        for attempt in range(self.retries + 1):
            self._throttle()
            try:
                self.request_count += 1
                resp = self.session.get(url, params=params, timeout=self.timeout)
                self._last_request = time.monotonic()
                if resp.status_code in RETRY_STATUSES:
                    last_err = EpaApiError(f"HTTP {resp.status_code} from {resp.url}")
                    log.debug("transient %s (attempt %s)", last_err, attempt + 1)
                elif resp.status_code == 404:
                    # Envirofacts returns 404 + {"error": ...} for unknown tables.
                    return []
                else:
                    resp.raise_for_status()
                    try:
                        return resp.json()
                    except ValueError as exc:
                        raise EpaApiError(f"Non-JSON response from {resp.url}: {resp.text[:200]}") from exc
            except requests.HTTPError as exc:
                raise EpaApiError(str(exc)) from exc
            except (
                requests.Timeout,
                requests.ConnectionError,
                requests.exceptions.ChunkedEncodingError,  # connection dropped mid-body
                requests.exceptions.ContentDecodingError,
            ) as exc:
                self._last_request = time.monotonic()
                last_err = exc
                log.debug("network error %s (attempt %s)", exc, attempt + 1)
            except requests.RequestException as exc:
                raise EpaApiError(str(exc)) from exc
            if attempt < self.retries:
                time.sleep(self.backoff * (2**attempt))
        raise EpaApiError(f"GET {url} failed after {self.retries + 1} attempts: {last_err}")

    def efs(self, path: str) -> list[dict[str, Any]]:
        """GET an Envirofacts path and return a list of rows ([] when nothing matches)."""
        data = self.get_json(ENVIROFACTS + path)
        if isinstance(data, dict):
            if "error" in data:
                raise EpaApiError(str(data["error"]))
            return [data]
        if not isinstance(data, list):
            return []
        return data

    # ------------------------------------------------------------------ manufacturer search
    def search_tri_by_parent(self, name: str, limit: int = 500) -> list[dict[str, Any]]:
        """TRI facilities whose standardized parent company contains name."""
        return self.efs(
            f"tri_facility/standardized_parent_company/CONTAINING/{_segment(name.upper())}/rows/0:{max(0, limit - 1)}/JSON"
        )

    def search_tri_by_facility_name(self, name: str, limit: int = 500) -> list[dict[str, Any]]:
        return self.efs(
            f"tri_facility/facility_name/CONTAINING/{_segment(name.upper())}/rows/0:{max(0, limit - 1)}/JSON"
        )

    def search_frs_by_name(self, name: str, limit: int = 500, begins_with: bool = False) -> list[dict[str, Any]]:
        op = "BEGINNING" if begins_with else "CONTAINING"
        return self.efs(
            f"frs_facility_site/primary_name/{op}/{_segment(name.upper())}/rows/0:{max(0, limit - 1)}/JSON"
        )

    def search_echo_by_name(
        self, name: str, max_rows: int = 500, naics: str | None = None
    ) -> tuple[int, list[dict[str, Any]]]:
        """ECHO all-media facility search by facility name.

        Returns (total_rows, facilities). ECHO answers in two steps: get_facilities
        returns a QueryID, then get_qid pages through the rows.
        """
        params: dict[str, Any] = {"output": "JSON", "p_fn": name}
        if naics:
            params["p_ncs"] = naics
        first = self.get_json(ECHO + "echo_rest_services.get_facilities", params)
        results = first.get("Results", {}) if isinstance(first, dict) else {}
        if results.get("Error"):
            err = results["Error"]
            raise EpaApiError(str(err.get("ErrorMessage", err)) if isinstance(err, dict) else str(err))
        total = int(results.get("QueryRows") or 0)
        qid = results.get("QueryID")
        facilities: list[dict[str, Any]] = []
        if not qid or total == 0:
            return total, facilities
        page = 1
        while len(facilities) < min(total, max_rows) and page <= 50:
            data = self.get_json(ECHO + "echo_rest_services.get_qid", {"output": "JSON", "qid": qid, "pageno": page})
            rows = (data.get("Results", {}) or {}).get("Facilities") or []
            if not rows:
                break
            before = len(facilities)
            facilities.extend(rows)
            if len(facilities) == before:
                break
            page += 1
        return total, facilities[:max_rows]

    # ------------------------------------------------------------------ facility core
    def get_facility_site(self, registry_id: str) -> dict[str, Any] | None:
        rows = self.efs(f"frs_facility_site/registry_id/=/{_segment(registry_id)}/JSON")
        return rows[0] if rows else None

    def get_programs(self, registry_id: str) -> list[dict[str, Any]]:
        return self.efs(f"frs_program_facility/registry_id/=/{_segment(registry_id)}/JSON")

    def get_naics_for_program(self, program_id: str) -> list[dict[str, Any]]:
        """NAICS rows for a program-system id.

        frs_naics has no registry_id, so NAICS is reached through the facility's program
        ids. Program ids are not unique across program systems, so callers must keep only
        rows whose pgm_sys_acrnm matches the program record.
        """
        return self.efs(f"frs_naics/pgm_sys_id/=/{_segment(program_id)}/JSON")

    def get_echo_dfr(self, registry_id: str) -> dict[str, Any]:
        """ECHO Detailed Facility Report: coordinates, permits, NAICS by source, TRI history."""
        data = self.get_json(ECHO + "dfr_rest_services.get_dfr", {"output": "JSON", "p_id": registry_id})
        results = (data.get("Results") or {}) if isinstance(data, dict) else {}
        if results.get("Error"):
            err = results["Error"]
            raise EpaApiError(str(err.get("ErrorMessage", err)) if isinstance(err, dict) else str(err))
        return results

    # ------------------------------------------------------------------ TRI
    def get_tri_facilities(self, registry_id: str) -> list[dict[str, Any]]:
        return self.efs(f"tri_facility/epa_registry_id/=/{_segment(registry_id)}/JSON")

    def get_tri_forms(self, tri_facility_id: str) -> list[dict[str, Any]]:
        return self.efs(f"tri_reporting_form/tri_facility_id/=/{_segment(tri_facility_id)}/JSON")

    def get_tri_releases(self, doc_ctrl_num: str) -> list[dict[str, Any]]:
        return self.efs(f"tri_release_qty/doc_ctrl_num/=/{_segment(doc_ctrl_num)}/JSON")

    # ------------------------------------------------------------------ GHGRP
    def get_ghgrp_facility(self, registry_id: str) -> list[dict[str, Any]]:
        return self.efs(f"pub_dim_facility/frs_id/=/{_segment(registry_id)}/JSON")

    def get_ghgrp_emissions(self, facility_id: str) -> list[dict[str, Any]]:
        return self.efs(f"pub_facts_sector_ghg_emission/facility_id/=/{_segment(facility_id)}/JSON")
