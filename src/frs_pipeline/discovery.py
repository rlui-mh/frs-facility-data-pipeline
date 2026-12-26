"""Manufacturer -> plants lookup and plant enrichment pipeline.

Workflow:

1. Search the manufacturer by name across open sources:
   * TRI standardized parent company (best precision for manufacturers, catches
     subsidiaries whose plant names do not contain the manufacturer name)
   * ECHO facility-name search (fast, broad, includes dealers/offices)
   * Envirofacts FRS facility site name (broad)
2. Deduplicate by FRS registry_id.
3. Enrich each registry_id: core facility, coordinates (ECHO DFR), programs and program
   count, NAICS, TRI parent / latest year / contacts / chemicals, GHGRP subparts, and
   optional bulk-only signals (FRS affiliations, FRS contacts, NEI emissions units).
4. Export JSON or CSV.
"""

from __future__ import annotations

import csv
import json
import re
import logging
from collections.abc import Iterable
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any

from .bulk import BulkIndex, clean
from .client import EpaApiError, EpaClient
from .models import (
    Affiliation,
    ComplianceSummary,
    Contact,
    EnrichedPlant,
    EquipmentSignal,
    GhgrpInfo,
    Manufacturer,
    Plant,
    Pollutant,
    Program,
    ReleaseYear,
)

log = logging.getLogger(__name__)

SEARCH_SOURCES = ("tri_parent", "tri_name", "echo_name", "frs_name")

# GHGRP subparts that indicate combustion or heavy process equipment.
GHGRP_SUBPART_HINTS = {
    "C": "Subpart C: stationary fuel combustion (boilers, heaters, furnaces)",
    "D": "Subpart D: electricity generation",
    "Q": "Subpart Q: iron and steel production",
    "F": "Subpart F: aluminum production",
    "H": "Subpart H: cement production",
    "N": "Subpart N: glass production",
    "S": "Subpart S: lime manufacturing",
    "AA": "Subpart AA: pulp and paper manufacturing",
    "EE": "Subpart EE: titanium dioxide production",
}


def _f(value: Any) -> float | None:
    try:
        if value in (None, ""):
            return None
        return float(str(value).replace(",", "").replace("$", ""))
    except (TypeError, ValueError):
        return None


def _duns(value: Any) -> str | None:
    s = clean(value)
    return None if s is None or s.upper() == "NA" else s


def _tri_closed(row: dict[str, Any]) -> bool | None:
    return {"1": True, "0": False}.get(clean(row.get("fac_closed_ind")) or "")


def _sum_known(values: Iterable[float | None]) -> float | None:
    """Sum of the known values, or None when nothing was reported."""
    known = [v for v in values if v is not None]
    return sum(known) if known else None


def _split_codes(value: Any) -> list[str]:
    if not value:
        return []
    return [c.strip() for c in str(value).replace(",", " ").split() if c.strip()]


def is_manufacturing_naics(codes: Iterable[str]) -> bool:
    for c in codes:
        c = str(c)
        if len(c) >= 2 and c[:2] in {"31", "32", "33"}:
            return True
    return False


def _merge(plants: dict[str, Plant], plant: Plant, via: str) -> None:
    existing = plants.get(plant.registry_id)
    if existing is None:
        plant.matched_via = [via]
        plants[plant.registry_id] = plant
        return
    if via not in existing.matched_via:
        existing.matched_via.append(via)
    for attr in (
        "name",
        "address",
        "city",
        "state",
        "postal_code",
        "county",
        "epa_region",
        "tri_parent_company",
        "tri_parent_duns",
    ):
        if getattr(existing, attr) in (None, "") and getattr(plant, attr) not in (None, ""):
            setattr(existing, attr, getattr(plant, attr))
    # A site can hold several TRI ids; it only counts as closed when all of them are.
    if existing.tri_closed is None:
        existing.tri_closed = plant.tri_closed
    elif plant.tri_closed is not None:
        existing.tri_closed = existing.tri_closed and plant.tri_closed
    for code in plant.naics_codes:
        if code not in existing.naics_codes:
            existing.naics_codes.append(code)
    for t in plant.tri_facility_ids:
        if t not in existing.tri_facility_ids:
            existing.tri_facility_ids.append(t)


def _plant_from_tri(row: dict[str, Any]) -> Plant | None:
    rid = clean(row.get("epa_registry_id"))
    if not rid:
        return None
    return Plant(
        registry_id=rid,
        name=clean(row.get("facility_name")),
        address=clean(row.get("street_address")),
        city=clean(row.get("city_name")),
        state=clean(row.get("state_abbr")),
        postal_code=clean(row.get("zip_code")),
        county=clean(row.get("county_name")),
        epa_region=clean(row.get("region")),
        tri_facility_ids=[tri_id] if (tri_id := clean(row.get("tri_facility_id"))) else [],
        tri_parent_company=clean(row.get("standardized_parent_company")) or clean(row.get("parent_co_name")),
        tri_parent_duns=_duns(row.get("parent_co_db_num")),
        tri_closed=_tri_closed(row),
    )


def _plant_from_frs(row: dict[str, Any]) -> Plant | None:
    rid = clean(row.get("registry_id"))
    if not rid:
        return None
    return Plant(
        registry_id=rid,
        name=clean(row.get("primary_name")),
        address=clean(row.get("location_address")),
        city=clean(row.get("city_name")),
        state=clean(row.get("state_code")),
        postal_code=clean(row.get("postal_code")),
        county=clean(row.get("county_name")),
        epa_region=clean(row.get("epa_region_code")),
        site_type=clean(row.get("site_type_name")),
    )


def _plant_from_echo(row: dict[str, Any]) -> Plant | None:
    rid = clean(row.get("RegistryID"))
    if not rid:
        return None
    return Plant(
        registry_id=rid,
        name=clean(row.get("FacName")),
        address=clean(row.get("FacStreet")),
        city=clean(row.get("FacCity")),
        state=clean(row.get("FacState")),
        postal_code=clean(row.get("FacZip")),
        county=clean(row.get("FacCounty")),
        latitude=_f(row.get("FacLat")),
        longitude=_f(row.get("FacLong")),
        naics_codes=_split_codes(row.get("FacNAICSCodes")),
        tri_facility_ids=_split_codes(row.get("TRIIDs")),
    )


# Trailing legal-entity words that stop a CONTAINING search from matching other spellings,
# e.g. "Nucor Corporation" would miss "NUCOR CORP".
_LEGAL_SUFFIXES = {
    "inc",
    "incorporated",
    "corp",
    "corporation",
    "llc",
    "ltd",
    "limited",
    "co",
    "company",
    "lp",
    "llp",
    "plc",
    "holdings",
}


def _suffix_word(token: str) -> str:
    return re.sub(r"[^a-z]", "", token.lower())


def _is_legal_suffix(token: str) -> bool:
    return _suffix_word(token) in _LEGAL_SUFFIXES


def normalize_company_name(name: str) -> str:
    """Strip trailing legal suffixes: "Nucor Corporation" -> "Nucor", "Acme Co., Ltd." -> "Acme".

    Returns the cleaned input unchanged if stripping would leave nothing.
    """
    cleaned = " ".join(str(name).replace(",", " ").split())
    tokens = cleaned.split(" ") if cleaned else []
    while len(tokens) > 1 and _is_legal_suffix(tokens[-1]):
        tokens.pop()
    result = " ".join(tokens).rstrip(" .,")
    return result or cleaned


def split_company_aliases(name: str) -> list[str]:
    """Split "SpaceX,Space Exploration Technologies" into aliases, keeping "Nucor, Inc." whole."""
    aliases: list[str] = []
    for part in (x.strip() for x in str(name).split(",")):
        if not part:
            continue
        if aliases and all(_is_legal_suffix(t) for t in part.split()):
            aliases[-1] = f"{aliases[-1]}, {part}"
        else:
            aliases.append(part)
    return aliases


def company_search_terms(name: str) -> list[str]:
    """Normalized, de-duplicated search terms for a name that may list comma-separated aliases."""
    terms: list[str] = []
    for alias in split_company_aliases(name) or [str(name)]:
        term = normalize_company_name(alias)
        if term and term.upper() not in {t.upper() for t in terms}:
            terms.append(term)
    return terms


def search_manufacturer(
    client: EpaClient,
    name: str,
    sources: Iterable[str] = ("tri_parent", "echo_name", "frs_name"),
    max_per_source: int = 500,
    state: str | None = None,
    manufacturing_only: bool = False,
    exclude_closed: bool = False,
) -> Manufacturer:
    """Find candidate plants for a manufacturer name (or comma-separated aliases).

    Each alias is searched after stripping trailing legal suffixes; results from all
    aliases are merged and deduplicated by registry_id with the usual ranking.
    """
    terms = company_search_terms(name)
    if len(terms) <= 1:
        term = terms[0] if terms else name
        result = _search_one_name(
            client,
            term,
            sources=sources,
            max_per_source=max_per_source,
            state=state,
            manufacturing_only=manufacturing_only,
            exclude_closed=exclude_closed,
        )
        result.query = name
        if term.strip() != name.strip():
            result.notes.insert(0, f"searched as {term!r}")
        return result

    merged = Manufacturer(query=name)
    plants: dict[str, Plant] = {}
    merged.notes.append("searched as " + ", ".join(repr(t) for t in terms))
    for term in terms:
        part = _search_one_name(
            client,
            term,
            sources=sources,
            max_per_source=max_per_source,
            state=state,
            manufacturing_only=manufacturing_only,
            exclude_closed=exclude_closed,
        )
        for src, count in part.source_counts.items():
            merged.source_counts[src] = merged.source_counts.get(src, 0) + count
        merged.notes.extend(f"{term}: {n}" for n in part.notes)
        for plant in part.plants:
            for via in plant.matched_via or ["alias"]:
                _merge(plants, plant, via)
    found = list(plants.values())
    found.sort(
        key=lambda p: (
            bool(p.tri_closed),
            "tri_parent" not in p.matched_via,
            -len(p.matched_via),
            p.state or "",
            p.name or "",
        )
    )
    merged.plants = found
    return merged


def _search_one_name(
    client: EpaClient,
    name: str,
    sources: Iterable[str] = ("tri_parent", "echo_name", "frs_name"),
    max_per_source: int = 500,
    state: str | None = None,
    manufacturing_only: bool = False,
    exclude_closed: bool = False,
) -> Manufacturer:
    """Find candidate plants for one search term and dedupe by registry_id."""

    def note_if_capped(src: str, fetched: int, total: int | None = None) -> None:
        if total is not None and total > fetched:
            result.notes.append(f"{src}: only {fetched} of {total} matches were read (max per source {max_per_source})")
        elif total is None and fetched >= max_per_source:
            result.notes.append(f"{src}: stopped at the {max_per_source}-row limit; there may be more matches")

    plants: dict[str, Plant] = {}
    result = Manufacturer(query=name)
    for src in sources:
        try:
            if src == "tri_parent":
                rows = client.search_tri_by_parent(name, max_per_source)
                result.source_counts[src] = len(rows)
                note_if_capped(src, len(rows))
                for r in rows:
                    p = _plant_from_tri(r)
                    if p:
                        _merge(plants, p, src)
            elif src == "tri_name":
                rows = client.search_tri_by_facility_name(name, max_per_source)
                result.source_counts[src] = len(rows)
                note_if_capped(src, len(rows))
                for r in rows:
                    p = _plant_from_tri(r)
                    if p:
                        _merge(plants, p, src)
            elif src == "echo_name":
                total, rows = client.search_echo_by_name(name, max_per_source)
                result.source_counts[src] = total
                note_if_capped(src, len(rows), total)
                for r in rows:
                    p = _plant_from_echo(r)
                    if p:
                        _merge(plants, p, src)
            elif src == "frs_name":
                rows = client.search_frs_by_name(name, max_per_source)
                result.source_counts[src] = len(rows)
                note_if_capped(src, len(rows))
                for r in rows:
                    p = _plant_from_frs(r)
                    if p:
                        _merge(plants, p, src)
            else:
                result.notes.append(f"unknown source {src}")
        except EpaApiError as exc:
            result.notes.append(f"{src} failed: {exc}")
            log.warning("%s search failed: %s", src, exc)

    found = list(plants.values())
    if state:
        found = [p for p in found if (p.state or "").upper() == state.upper()]
    if manufacturing_only:
        # Keep TRI-parent matches (TRI reporters are manufacturers/industrial sites) and
        # anything already carrying a manufacturing NAICS; other candidates are kept only
        # if enrichment later shows a 31-33 NAICS, so flag rather than drop here.
        for p in found:
            if "tri_parent" not in p.matched_via and p.naics_codes and not is_manufacturing_naics(p.naics_codes):
                p.matched_via.append("non_manufacturing_naics")
        found = [p for p in found if "non_manufacturing_naics" not in p.matched_via]

    if exclude_closed:
        found = [p for p in found if not p.tri_closed]

    # Plants TRI marks as closed go last. Otherwise TRI parent matches come first (highest
    # precision), then plants seen by several sources.
    found.sort(
        key=lambda p: (
            bool(p.tri_closed),
            "tri_parent" not in p.matched_via,
            -len(p.matched_via),
            p.state or "",
            p.name or "",
        )
    )
    result.plants = found
    return result


# ---------------------------------------------------------------------- enrichment
def _programs(rows: list[dict[str, Any]]) -> list[Program]:
    seen: set[tuple[str, str]] = set()
    out: list[Program] = []
    for r in rows:
        acr = clean(r.get("pgm_sys_acrnm")) or ""
        pid = clean(r.get("pgm_sys_id")) or ""
        if (acr, pid) in seen:
            continue
        seen.add((acr, pid))
        out.append(
            Program(acronym=acr, program_id=pid, name=clean(r.get("primary_name")), state=clean(r.get("state_code")))
        )
    return out


def _naics_from_programs(client: EpaClient, programs: list[Program], notes: list[str]) -> list[str]:
    codes: list[str] = []
    queried: set[str] = set()
    for prog in programs:
        if not prog.program_id or prog.program_id in queried:
            continue
        queried.add(prog.program_id)
        try:
            rows = client.get_naics_for_program(prog.program_id)
        except EpaApiError as exc:
            notes.append(f"NAICS lookup failed for {prog.acronym} {prog.program_id}: {exc}")
            continue
        same_id_acronyms = {p.acronym for p in programs if p.program_id == prog.program_id}
        for r in rows:
            if clean(r.get("pgm_sys_acrnm")) not in same_id_acronyms:
                continue  # program-id collision with another program system
            code = clean(r.get("naics_code"))
            if code and code not in codes:
                codes.append(code)
    return codes


def _dfr_naics(dfr: dict[str, Any]) -> list[str]:
    codes: list[str] = []
    for src in (dfr.get("NAICS") or {}).get("Sources") or []:
        for c in src.get("NAICSCodes") or []:
            code = clean(c.get("NAICSCode"))
            if code and code not in codes:
                codes.append(code)
    return codes


def _air_permits(dfr: dict[str, Any]) -> list[dict[str, Any]]:
    """ICIS-Air permits, operating ones first."""
    permits = [p for p in dfr.get("Permits") or [] if p.get("EPASystem") == "ICIS-Air"]
    return sorted(permits, key=lambda p: (clean(p.get("FacilityStatus")) or "").upper() != "OPERATING")


def _compliance(dfr: dict[str, Any]) -> ComplianceSummary | None:
    rows = (dfr.get("EnforcementComplianceSummaries") or {}).get("Summaries") or []
    if not rows:
        return None
    dates = []
    for r in rows:
        try:
            dates.append(datetime.strptime(str(r.get("LastInspection")), "%m/%d/%Y").date())
        except ValueError:
            continue
    inspections = _sum_known(_f(r.get("Inspections")) for r in rows)
    actions = _sum_known(_f(r.get("FormalActions")) for r in rows)
    return ComplianceSummary(
        inspections_5yr=None if inspections is None else int(inspections),
        last_inspection=max(dates).isoformat() if dates else None,
        formal_actions_5yr=None if actions is None else int(actions),
        penalties_5yr_usd=_sum_known(_f(r.get("TotalPenalties")) for r in rows),
    )


def _release_history(dfr: dict[str, Any]) -> list[ReleaseYear]:
    """Yearly TRI totals, newest first, summed over every TRI id at the site."""
    by_year: dict[str, list[dict[str, Any]]] = {}
    for src in (dfr.get("TRIHistory") or {}).get("Sources") or []:
        for r in src.get("ReleaseYear") or []:
            year = clean(r.get("Year"))
            if year and year.isdigit():
                by_year.setdefault(year, []).append(r)
    return [
        ReleaseYear(
            year=y,
            on_site_lb=_sum_known(_f(r.get("TotalOnSiteReleases")) for r in rows),
            off_site_lb=_sum_known(_f(r.get("TotalOffSiteReleases")) for r in rows),
            total_lb=_sum_known(_f(r.get("TotalReleasesTransfers")) for r in rows),
        )
        for y, rows in sorted(by_year.items(), reverse=True)
    ]


def _chem_key(name: str) -> str:
    return name.lower().replace("(in grams)", "").strip()


def _dfr_chemical_totals(dfr: dict[str, Any]) -> tuple[str | None, dict[str, float]]:
    """(latest year, {chemical: on-site releases + off-site transfers}) from the ECHO report."""
    tri = dfr.get("TRIReleases") or {}
    header = (tri.get("Header") or [{}])[0]
    years = {k: v for k, v in header.items() if k.startswith("Year") and str(v).isdigit()}
    if not years:
        return None, {}
    column = max(years, key=lambda k: int(years[k]))
    totals: dict[str, float] = {}
    for c in tri.get("Chemicals") or []:
        amount = _f(c.get(f"{column}Pounds"))
        if c.get("ChemicalName") and amount is not None:
            # A site with several TRI ids can list the same chemical more than once.
            key = _chem_key(c["ChemicalName"])
            totals[key] = totals.get(key, 0.0) + amount
    return str(years[column]), totals


def _tri_contacts_and_pollutants(
    client: EpaClient,
    tri_id: str,
    notes: list[str],
    with_releases: bool,
    dfr_totals: tuple[str | None, dict[str, float]] = (None, {}),
) -> tuple[str | None, int, list[Contact], list[Pollutant]]:
    try:
        forms = client.get_tri_forms(tri_id)
    except EpaApiError as exc:
        notes.append(f"TRI forms lookup failed: {exc}")
        return None, 0, [], []
    years = sorted({str(f.get("reporting_year")) for f in forms if f.get("reporting_year")})
    if not years:
        return None, 0, [], []
    latest = years[-1]
    latest_forms = [f for f in forms if str(f.get("reporting_year")) == latest]

    contacts: list[Contact] = []
    seen: set[tuple[str, str]] = set()

    def add(name: Any, role: str, phone: Any, email: Any, title: Any = None) -> None:
        n = clean(name)
        if not n:
            return
        key = (n.upper(), role)
        if key in seen:
            return
        seen.add(key)
        contacts.append(
            Contact(
                name=n,
                role=role,
                title=clean(title),
                phone=clean(phone),
                email=clean(email),
                program_acronym="TRIS",
                reporting_year=latest,
                source="tri_reporting_form",
            )
        )

    pollutants: list[Pollutant] = []
    for f in latest_forms:
        add(
            f.get("public_contact_person"),
            "TRI public contact",
            f.get("public_contact_phone"),
            f.get("public_contact_email"),
        )
        add(
            f.get("technical_contact_person"),
            "TRI technical contact",
            f.get("technical_contact_phone"),
            f.get("technical_contact_email"),
        )
        add(f.get("certif_name"), "TRI certifying official", None, None, f.get("certif_official_title"))
        chem = clean(f.get("cas_chem_name")) or clean(f.get("tri_chem_id")) or "unknown"
        # TRI reports dioxins (category N150) in grams and every other chemical in pounds.
        unit = "g" if clean(f.get("tri_chem_id")) == "N150" or "dioxin and" in chem.lower() else "lb"
        pol = Pollutant(name=chem, year=latest, unit=unit, source="tri_reporting_form")
        total_year, totals = dfr_totals
        if _chem_key(chem) in totals:
            pol.total_with_transfers = totals[_chem_key(chem)]
            pol.total_with_transfers_year = total_year
        if with_releases and f.get("doc_ctrl_num"):
            try:
                rel = client.get_tri_releases(str(f["doc_ctrl_num"]))
            except EpaApiError as exc:
                notes.append(f"TRI release lookup failed for {chem}: {exc}")
                rel = []
            total = 0.0
            any_val = False
            for q in rel:
                v = _f(q.get("total_release"))
                medium = clean(q.get("environmental_medium")) or "unknown"
                if v is not None:
                    pol.media[medium] = pol.media.get(medium, 0.0) + v
                    total += v
                    any_val = True
            pol.total_release = round(total, 3) if any_val else None
        pollutants.append(pol)

    def pounds(p: Pollutant) -> float:
        amount = p.total_release if p.total_release is not None else p.total_with_transfers
        return (amount or 0) / (453.592 if p.unit == "g" else 1)

    pollutants.sort(key=pounds, reverse=True)
    chemicals = {p.name for p in pollutants}
    return latest, len(chemicals), contacts, pollutants


def _ghgrp(client: EpaClient, registry_id: str, notes: list[str]) -> GhgrpInfo | None:
    try:
        rows = client.get_ghgrp_facility(registry_id)
    except EpaApiError as exc:
        notes.append(f"GHGRP lookup failed: {exc}")
        return None
    if not rows:
        return None
    latest = max(rows, key=lambda r: str(r.get("year")))
    info = GhgrpInfo(
        facility_id=clean(latest.get("facility_id")),
        latest_year=clean(latest.get("year")),
        parent_company=clean(latest.get("parent_company")),
        naics_code=clean(latest.get("naics_code")),
        reported_subparts=_split_codes(latest.get("reported_subparts")),
        facility_type=clean(latest.get("facility_types")),
    )
    if info.facility_id:
        try:
            emis = client.get_ghgrp_emissions(info.facility_id)
            yrs = sorted({str(e.get("year")) for e in emis if e.get("year") is not None})
            if yrs:
                last = yrs[-1]
                info.latest_co2e_metric_tons = round(
                    sum(_f(e.get("co2e_emission")) or 0.0 for e in emis if str(e.get("year")) == last), 1
                )
                if info.latest_year is None:
                    info.latest_year = last
        except EpaApiError as exc:
            notes.append(f"GHGRP emissions lookup failed: {exc}")
    return info


def enrich_plant(
    client: EpaClient,
    registry_id: str,
    plant: Plant | None = None,
    bulk: BulkIndex | None = None,
    bulk_rows: dict[str, dict[str, list[dict[str, str]]]] | None = None,
    with_releases: bool = True,
    with_naics_lookup: bool | None = None,
    detailed_releases: bool = False,
    program_rows: list[dict[str, Any]] | None = None,
) -> EnrichedPlant:
    """Pull everything available for one registry_id.

    with_naics_lookup: query frs_naics once per program id. ``None`` does so only when the
    ECHO report has no NAICS codes.
    detailed_releases: request on-site releases by medium, one call per TRI form. Without
    it, that happens only when the ECHO report has no per-chemical totals.
    with_releases: ``False`` never makes the per-form calls.
    program_rows: frs_program_facility rows, when the caller already has them.
    """
    notes: list[str] = []
    plant = plant or Plant(registry_id=registry_id)

    try:
        site = client.get_facility_site(registry_id)
        if not site:
            notes.append("registry_id not found in frs_facility_site")
    except EpaApiError as exc:
        site = None
        notes.append(f"facility site lookup failed: {exc}")
    if site:
        plant.name = clean(site.get("primary_name")) or plant.name
        plant.address = clean(site.get("location_address")) or plant.address
        plant.city = clean(site.get("city_name")) or plant.city
        plant.state = clean(site.get("state_code")) or plant.state
        plant.postal_code = clean(site.get("postal_code")) or plant.postal_code
        plant.county = clean(site.get("county_name")) or plant.county
        plant.epa_region = clean(site.get("epa_region_code")) or plant.epa_region
        plant.site_type = clean(site.get("site_type_name")) or plant.site_type

    try:
        prog_rows = client.get_programs(registry_id) if program_rows is None else program_rows
    except EpaApiError as exc:
        prog_rows = []
        notes.append(f"program lookup failed: {exc}")
    programs = _programs(prog_rows)

    dfr: dict[str, Any] = {}
    try:
        dfr = client.get_echo_dfr(registry_id)
    except EpaApiError as exc:
        notes.append(f"ECHO DFR lookup failed: {exc}")
    spatial = dfr.get("SpatialMetadata") or {}
    if plant.latitude is None:
        plant.latitude = _f(spatial.get("Latitude83"))
        plant.longitude = _f(spatial.get("Longitude83"))
    if plant.latitude is None:
        for p in dfr.get("Permits") or []:
            if p.get("EPASystem") == "FRS" and _f(p.get("Latitude")) is not None:
                plant.latitude, plant.longitude = _f(p.get("Latitude")), _f(p.get("Longitude"))
                break

    naics = _dfr_naics(dfr)
    if with_naics_lookup or (with_naics_lookup is None and not naics):
        for c in _naics_from_programs(client, programs, notes):
            if c not in naics:
                naics.append(c)
    for c in plant.naics_codes:
        if c not in naics:
            naics.append(c)

    enriched = EnrichedPlant(plant=plant, programs=programs, notes=notes)
    enriched.program_record_count = len(programs)
    enriched.program_acronyms = sorted({p.acronym for p in programs if p.acronym})
    enriched.distinct_program_count = len(enriched.program_acronyms)
    enriched.naics_codes = naics
    enriched.manufacturing_naics = is_manufacturing_naics(naics)
    enriched.compliance = _compliance(dfr)
    enriched.release_history = _release_history(dfr)

    # TRI
    tri_ids = [p.program_id for p in programs if p.acronym == "TRIS"]
    try:
        tri_facs = client.get_tri_facilities(registry_id)
    except EpaApiError as exc:
        tri_facs = []
        notes.append(f"TRI facility lookup failed: {exc}")
    if tri_facs:
        # Describe the plant by a TRI id that is still open when it has several.
        tf = next((t for t in tri_facs if _tri_closed(t) is False), tri_facs[0])
        flags = [c for c in map(_tri_closed, tri_facs) if c is not None]
        if flags:
            plant.tri_closed = all(flags)
        enriched.tri_parent_duns = _duns(tf.get("parent_co_db_num"))
        enriched.tri_foreign_parent_duns = _duns(tf.get("foreign_parent_co_db_num"))
        enriched.tri_facility_id = clean(tf.get("tri_facility_id"))
        enriched.tri_parent_company = clean(tf.get("standardized_parent_company")) or clean(tf.get("parent_co_name"))
        fp = clean(tf.get("foreign_parent_co_name"))
        enriched.tri_foreign_parent_company = None if fp in (None, "NA") else fp
        if clean(tf.get("asgn_public_contact")):
            enriched.contacts.append(
                Contact(
                    name=clean(tf.get("asgn_public_contact")) or "",
                    role="TRI public contact",
                    phone=clean(tf.get("asgn_public_phone")),
                    email=clean(tf.get("asgn_public_contact_email")),
                    program_acronym="TRIS",
                    source="tri_facility",
                )
            )
        if clean(tf.get("asgn_technical_contact")):
            enriched.contacts.append(
                Contact(
                    name=clean(tf.get("asgn_technical_contact")) or "",
                    role="TRI technical contact",
                    phone=clean(tf.get("asgn_technical_phone")),
                    email=clean(tf.get("asgn_technical_contact_email")),
                    program_acronym="TRIS",
                    source="tri_facility",
                )
            )
    elif tri_ids:
        enriched.tri_facility_id = tri_ids[0]

    if enriched.tri_facility_id:
        dfr_totals = _dfr_chemical_totals(dfr)
        latest, n_chem, contacts, pollutants = _tri_contacts_and_pollutants(
            client,
            enriched.tri_facility_id,
            notes,
            with_releases and (detailed_releases or not dfr_totals[1]),
            dfr_totals,
        )
        enriched.tri_latest_year = latest
        enriched.tri_chemical_count = n_chem
        known = {(c.name.upper(), c.role) for c in enriched.contacts}
        for contact in contacts:
            if (contact.name.upper(), contact.role) not in known:
                enriched.contacts.append(contact)
        enriched.pollutants = pollutants
    else:
        notes.append("no TRI reporter linked to this registry_id")

    # GHGRP (combustion / process subparts are an equipment hint)
    enriched.ghgrp = _ghgrp(client, registry_id, notes)
    if enriched.ghgrp:
        for sp in enriched.ghgrp.reported_subparts:
            enriched.equipment_signals.append(
                EquipmentSignal(
                    kind="ghgrp_subpart",
                    unit_type=sp,
                    description=GHGRP_SUBPART_HINTS.get(sp, f"GHGRP subpart {sp}"),
                    source="ghgrp_pub_dim_facility",
                )
            )

    # Air permit universe from ECHO DFR permits (Major / Synthetic Minor / Minor emissions)
    air_permits = _air_permits(dfr)
    enriched.air_permit_status = next((s for p in air_permits if (s := clean(p.get("FacilityStatus")))), None)
    for air in air_permits:
        if clean(air.get("Universe")):
            enriched.air_permit_universe = clean(air.get("Universe"))
            enriched.equipment_signals.append(
                EquipmentSignal(
                    kind="air_permit_universe",
                    unit_type=enriched.air_permit_universe,
                    description=clean(air.get("Areas")),
                    source="echo_dfr",
                )
            )
            break

    # Bulk-only FRS data: affiliations, contacts, coordinates, NEI units
    if bulk_rows is None and bulk is not None and bulk.available:
        states = {plant.state.upper()} if plant.state else None
        bulk_rows = {
            "org": bulk.organizations([registry_id], states),
            "contact": bulk.contacts([registry_id], states),
            "facility": bulk.facilities([registry_id], states),
        }
    if bulk_rows:
        apply_bulk_rows(enriched, bulk_rows)
        if bulk is not None and bulk.available:
            eis_ids = [p.program_id for p in programs if p.acronym == "EIS"]
            tri_ids = [enriched.tri_facility_id] if enriched.tri_facility_id else []
            regions = {enriched.plant.epa_region} if enriched.plant.epa_region else None
            nei = bulk.nei_process_rows(eis_ids, tri_ids, regions=regions)
            rows: list[dict[str, str]] = []
            for key in eis_ids + tri_ids:
                for r in nei.get(key, []):
                    if not any(r is x for x in rows):
                        rows.append(r)
            add_nei_units(enriched, rows)
            if not rows:
                notes.append("no NEI process rows matched this facility's EIS/TRI ids")
    elif bulk is None or not bulk.available:
        notes.append("FRS affiliations/contacts need the FRS state bulk files (pass --bulk-dir); not on the open API")

    return enriched


def apply_bulk_rows(enriched: EnrichedPlant, bulk_rows: dict[str, dict[str, list[dict[str, str]]]]) -> None:
    rid = enriched.plant.registry_id
    seen_aff: set[tuple[str, str]] = set()
    for o in bulk_rows.get("org", {}).get(rid, []):
        atype = clean(o.get("affiliation_type")) or ""
        org = clean(o.get("org_name"))
        if not org or atype.upper() == "MAILING ADDRESS":
            continue
        key = (atype.upper(), org.upper())
        if key in seen_aff:
            continue
        seen_aff.add(key)
        enriched.affiliations.append(
            Affiliation(
                affiliation_type=atype,
                org_name=org,
                program_acronym=clean(o.get("pgm_sys_acrnm")),
                program_id=clean(o.get("pgm_sys_id")),
            )
        )
    seen_c: set[tuple[str, str]] = {(c.name.upper(), (c.role or "").upper()) for c in enriched.contacts}
    for c in bulk_rows.get("contact", {}).get(rid, []):
        name = clean(c.get("full_name"))
        role = clean(c.get("affiliation_type"))
        if not name:
            continue
        key = (name.upper(), (role or "").upper())
        if key in seen_c:
            continue
        seen_c.add(key)
        enriched.contacts.append(
            Contact(
                name=name,
                role=role,
                title=clean(c.get("title")),
                phone=clean(c.get("phone_number")),
                email=clean(c.get("email_address")),
                program_acronym=clean(c.get("pgm_sys_acrnm")),
                source="frs_bulk_contact",
            )
        )
    for f in bulk_rows.get("facility", {}).get(rid, [])[:1]:
        if enriched.plant.latitude is None and _f(f.get("latitude83")) is not None:
            enriched.plant.latitude = _f(f.get("latitude83"))
            enriched.plant.longitude = _f(f.get("longitude83"))


def add_nei_units(enriched: EnrichedPlant, rows: list[dict[str, str]]) -> None:
    units: dict[str, dict[str, Any]] = {}
    for r in rows:
        uid = clean(r.get("eis unit id")) or ""
        u = units.setdefault(
            uid,
            {
                "unit_type": clean(r.get("unit type")),
                "description": clean(r.get("unit description")),
                "design_capacity": clean(r.get("design capacity")),
                "capacity_uom": clean(r.get("design capacity uom")),
                "processes": set(),
            },
        )
        if u["design_capacity"] is None and clean(r.get("design capacity")):
            u["design_capacity"] = clean(r.get("design capacity"))
            u["capacity_uom"] = clean(r.get("design capacity uom"))
        if clean(r.get("eis process id")):
            u["processes"].add(clean(r.get("eis process id")))
    for uid, u in units.items():
        enriched.equipment_signals.append(
            EquipmentSignal(
                kind="emissions_unit",
                unit_type=u["unit_type"],
                description=u["description"],
                design_capacity=u["design_capacity"],
                capacity_uom=u["capacity_uom"],
                process_count=len(u["processes"]),
                source="nei2023_bulk",
            )
        )


def run_pipeline(
    client: EpaClient,
    name: str,
    limit: int = 5,
    sources: Iterable[str] = ("tri_parent", "echo_name", "frs_name"),
    state: str | None = None,
    manufacturing_only: bool = False,
    bulk_dir: str | None = None,
    with_releases: bool = True,
    max_per_source: int = 500,
    exclude_closed: bool = False,
    with_naics_lookup: bool | None = None,
    detailed_releases: bool = False,
) -> tuple[Manufacturer, list[EnrichedPlant]]:
    manufacturer = search_manufacturer(
        client,
        name,
        sources=sources,
        max_per_source=max_per_source,
        state=state,
        manufacturing_only=manufacturing_only,
        exclude_closed=exclude_closed,
    )
    selected = manufacturer.plants[: max(0, limit)]
    bulk = BulkIndex(bulk_dir) if bulk_dir else None
    preloaded: dict[str, dict[str, list[dict[str, str]]]] | None = None
    program_rows: dict[str, list[dict[str, Any]]] = {}
    if bulk is not None and bulk.available and selected:
        ids = [p.registry_id for p in selected]
        states = {p.state.upper() for p in selected if p.state} or None
        preloaded = {
            "org": bulk.organizations(ids, states),
            "contact": bulk.contacts(ids, states),
            "facility": bulk.facilities(ids, states),
        }
        # One NEI scan for every selected plant (the process files are ~0.7 GB per region).
        tri_ids: list[str] = []
        for p in selected:
            tri_ids.extend(p.tri_facility_ids)
            try:
                program_rows[p.registry_id] = client.get_programs(p.registry_id)
                tri_ids.extend(x.program_id for x in _programs(program_rows[p.registry_id]) if x.acronym == "TRIS")
            except EpaApiError:
                pass
        regions = {p.epa_region for p in selected if p.epa_region}
        bulk.nei_process_rows((), tri_ids, regions=regions or None)
    enriched: list[EnrichedPlant] = []
    for p in selected:
        try:
            enriched.append(
                enrich_plant(
                    client,
                    p.registry_id,
                    plant=p,
                    bulk=bulk,
                    bulk_rows=preloaded,
                    with_releases=with_releases,
                    with_naics_lookup=with_naics_lookup,
                    detailed_releases=detailed_releases,
                    program_rows=program_rows.get(p.registry_id),
                )
            )
        except EpaApiError as exc:
            manufacturer.notes.append(f"enriching {p.registry_id} failed: {exc}")
            log.warning("enrich %s failed: %s", p.registry_id, exc)
    return manufacturer, enriched


def export(path: str | Path, manufacturer: Manufacturer | None, plants: list[EnrichedPlant]) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.suffix.lower() == ".csv":
        rows = [e.to_flat_row() for e in plants]
        with path.open("w", newline="", encoding="utf-8") as fh:
            if rows:
                writer = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
                writer.writeheader()
                writer.writerows(rows)
    else:
        payload: dict[str, Any] = {"plants": [e.to_dict() for e in plants]}
        if manufacturer is not None:
            payload = {
                "manufacturer": manufacturer.query,
                "source_counts": manufacturer.source_counts,
                "candidate_plants": len(manufacturer.plants),
                "notes": manufacturer.notes,
                **payload,
            }
        path.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
    return path


def manufacturer_to_dict(m: Manufacturer) -> dict[str, Any]:
    return asdict(m)


# ---------------------------------------------------------------------- batch
NAME_COLUMNS = ("company", "company_name", "name", "manufacturer", "query_company")


def read_company_list(path: str | Path, name_col: str | None = None) -> list[str]:
    """Read company names from a .csv (one column) or .txt (one name per line).

    CSV: uses `name_col` if given, else the first of company / company_name / name /
    manufacturer (case-insensitive), else the first column. TXT: blank lines and lines
    starting with "#" are ignored.
    """
    path = Path(path)
    names: list[str] = []
    if path.suffix.lower() == ".csv":
        with path.open(newline="", encoding="utf-8-sig") as fh:
            reader = csv.reader(fh)
            rows = [r for r in reader if any(c.strip() for c in r)]
        if not rows:
            return []
        header = [h.strip() for h in rows[0]]
        lower = [h.lower().replace(" ", "_") for h in header]
        if name_col:
            if name_col.strip().lower().replace(" ", "_") not in lower:
                raise ValueError(f"column {name_col!r} not found in {path}; columns: {', '.join(header)}")
            idx = lower.index(name_col.strip().lower().replace(" ", "_"))
        else:
            idx = next((lower.index(c) for c in NAME_COLUMNS if c in lower), 0)
        names = [r[idx].strip() for r in rows[1:] if idx < len(r) and r[idx].strip()]
    else:
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                names.append(line)
    seen: set[str] = set()
    unique: list[str] = []
    for n in names:
        if n.lower() not in seen:
            seen.add(n.lower())
            unique.append(n)
    return unique


def run_batch(
    client: EpaClient,
    companies: Iterable[str],
    limit_per_company: int = 5,
    **pipeline_kwargs: Any,
) -> list[dict[str, Any]]:
    """Run the pipeline for each company name; a failure is recorded and the batch continues."""
    results: list[dict[str, Any]] = []
    for company in companies:
        entry: dict[str, Any] = {"query_company": company, "manufacturer": None, "plants": [], "error": None}
        try:
            manufacturer, enriched = run_pipeline(client, company, limit=limit_per_company, **pipeline_kwargs)
            entry["manufacturer"] = manufacturer
            entry["plants"] = enriched
        except Exception as exc:  # keep going: one bad company must not abort the batch
            entry["error"] = f"{type(exc).__name__}: {exc}"
            log.warning("batch: %s failed: %s", company, exc)
        results.append(entry)
    return results


def export_batch_csv(path: str | Path, results: list[dict[str, Any]]) -> Path:
    """One flat row per (query_company, plant), with query_company as the first column."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    rows: list[dict[str, Any]] = []
    for entry in results:
        for e in entry["plants"]:
            rows.append({"query_company": entry["query_company"], **e.to_flat_row()})
    fieldnames = ["query_company"]
    for row in rows:
        for k in row:
            if k not in fieldnames:
                fieldnames.append(k)
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)
    return path


def batch_to_dict(results: list[dict[str, Any]]) -> dict[str, Any]:
    companies = []
    for entry in results:
        m: Manufacturer | None = entry["manufacturer"]
        companies.append(
            {
                "query_company": entry["query_company"],
                "source_counts": m.source_counts if m else {},
                "candidate_plants": len(m.plants) if m else 0,
                "notes": m.notes if m else [],
                "error": entry["error"],
                "plants": [e.to_dict() for e in entry["plants"]],
            }
        )
    return {"companies": companies}
