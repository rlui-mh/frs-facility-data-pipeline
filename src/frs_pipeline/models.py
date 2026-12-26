"""Typed data models for the FRS plant data pipeline (stdlib dataclasses)."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass
class Plant:
    """A facility (plant) identified by its FRS ``registry_id``."""

    registry_id: str
    name: str | None = None
    address: str | None = None
    city: str | None = None
    state: str | None = None
    postal_code: str | None = None
    county: str | None = None
    epa_region: str | None = None
    latitude: float | None = None
    longitude: float | None = None
    site_type: str | None = None
    naics_codes: list[str] = field(default_factory=list)
    tri_facility_ids: list[str] = field(default_factory=list)
    #: Where this registry_id was found, e.g. ``tri_parent``, ``echo_name``, ``frs_name``.
    matched_via: list[str] = field(default_factory=list)
    tri_parent_company: str | None = None
    #: D&B number of the TRI parent company. A string, because leading zeros matter.
    tri_parent_duns: str | None = None
    #: TRI closed flag. ``None`` when no TRI record was seen for this plant.
    tri_closed: bool | None = None


@dataclass
class Manufacturer:
    """A manufacturer search and the plants found for it."""

    query: str
    plants: list[Plant] = field(default_factory=list)
    #: Hit counts per search source, e.g. ``{"tri_parent": 10, "echo_name": 2284}``.
    source_counts: dict[str, int] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)


@dataclass
class Program:
    """One program-system record linked to a facility (``frs_program_facility``)."""

    acronym: str
    program_id: str
    name: str | None = None
    state: str | None = None


@dataclass
class Affiliation:
    """An organization affiliated with a facility (OWNER, OPERATOR, PARENT COMPANY, ...)."""

    affiliation_type: str
    org_name: str
    program_acronym: str | None = None
    program_id: str | None = None
    source: str = "frs_bulk_organization"


@dataclass
class Contact:
    """A regulatory contact reported for a facility."""

    name: str
    role: str | None = None
    title: str | None = None
    phone: str | None = None
    email: str | None = None
    program_acronym: str | None = None
    reporting_year: str | None = None
    source: str = "tri_reporting_form"


@dataclass
class Pollutant:
    """A pollutant/chemical reported by a facility."""

    name: str
    year: str | None = None
    #: On-site release across media in ``year``, from the individual TRI forms.
    total_release: float | None = None
    #: Unit for both amounts: "lb", or "g" for dioxins.
    unit: str | None = None
    media: dict[str, float] = field(default_factory=dict)
    #: On-site releases plus off-site transfers in ``total_with_transfers_year`` (ECHO).
    #: Not comparable with ``total_release``: metals are mostly transferred off site.
    total_with_transfers: float | None = None
    total_with_transfers_year: str | None = None
    source: str = "tri"


@dataclass
class EquipmentSignal:
    """An emissions unit / process / combustion signal that hints at plant equipment."""

    kind: str  # "emissions_unit" | "ghgrp_subpart" | "air_permit_universe"
    unit_type: str | None = None
    description: str | None = None
    design_capacity: str | None = None
    capacity_uom: str | None = None
    process_count: int | None = None
    source: str = "nei2023_bulk"


@dataclass
class GhgrpInfo:
    """Greenhouse Gas Reporting Program summary for a facility."""

    facility_id: str | None = None
    latest_year: str | None = None
    parent_company: str | None = None
    naics_code: str | None = None
    reported_subparts: list[str] = field(default_factory=list)
    facility_type: str | None = None
    latest_co2e_metric_tons: float | None = None


@dataclass
class ComplianceSummary:
    """Five-year inspection and enforcement totals across EPA statutes (ECHO)."""

    inspections_5yr: int | None = None
    last_inspection: str | None = None  # ISO date
    formal_actions_5yr: int | None = None
    penalties_5yr_usd: float | None = None


@dataclass
class ReleaseYear:
    """Plant-wide TRI pounds for one reporting year (ECHO)."""

    year: str
    on_site_lb: float | None = None
    off_site_lb: float | None = None
    total_lb: float | None = None


@dataclass
class EnrichedPlant:
    """A plant plus everything the enrichment step could pull for it."""

    plant: Plant
    programs: list[Program] = field(default_factory=list)
    program_record_count: int = 0
    distinct_program_count: int = 0
    program_acronyms: list[str] = field(default_factory=list)
    naics_codes: list[str] = field(default_factory=list)
    manufacturing_naics: bool = False
    affiliations: list[Affiliation] = field(default_factory=list)
    tri_facility_id: str | None = None
    tri_parent_company: str | None = None
    tri_foreign_parent_company: str | None = None
    tri_parent_duns: str | None = None
    tri_foreign_parent_duns: str | None = None
    tri_latest_year: str | None = None
    tri_chemical_count: int = 0
    contacts: list[Contact] = field(default_factory=list)
    pollutants: list[Pollutant] = field(default_factory=list)
    equipment_signals: list[EquipmentSignal] = field(default_factory=list)
    ghgrp: GhgrpInfo | None = None
    air_permit_universe: str | None = None
    air_permit_status: str | None = None
    compliance: ComplianceSummary | None = None
    #: Newest year first.
    release_history: list[ReleaseYear] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def plant_status(self) -> str:
        """ "closed", "operating", "conflicting" or "unknown", from the TRI flag and air permit.

        An unset TRI closed flag is not evidence that a plant is running, so on its own
        it gives "unknown".
        """
        air = (self.air_permit_status or "").upper()
        closed = bool(self.plant.tri_closed) or air == "PERMANENTLY CLOSED"
        operating = air == "OPERATING"
        if closed and (operating or self.plant.tri_closed is False):
            return "conflicting"
        if closed:
            return "closed"
        return "operating" if operating else "unknown"

    def release_change_pct(self, years: int) -> float | None:
        """Percent change in total TRI pounds from ``years`` before the latest year."""
        if not self.release_history:
            return None
        latest = self.release_history[0]
        base = next((r for r in self.release_history if int(r.year) == int(latest.year) - years), None)
        if base is None or not base.total_lb or latest.total_lb is None:
            return None
        return round(100 * (latest.total_lb - base.total_lb) / base.total_lb, 1)

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "plant_status": self.plant_status}

    def to_flat_row(self) -> dict[str, Any]:
        """One CSV row summarising the plant."""
        p = self.plant

        def join(values: Any) -> str:
            return "; ".join(str(v) for v in values if v not in (None, ""))

        # "PARENT OWNER" (GHGRP) is a parent relationship, so it is listed under parents.
        owners = [
            a.org_name
            for a in self.affiliations
            if "OWNER" in a.affiliation_type.upper() and "PARENT" not in a.affiliation_type.upper()
        ]
        operators = [a.org_name for a in self.affiliations if "OPERATOR" in a.affiliation_type.upper()]
        parents = [a.org_name for a in self.affiliations if "PARENT" in a.affiliation_type.upper()]
        public = [c for c in self.contacts if "PUBLIC" in (c.role or "").upper()]
        technical = [c for c in self.contacts if "TECHNICAL" in (c.role or "").upper()]
        units = [
            f"{e.unit_type}: {e.description}" if e.description else str(e.unit_type)
            for e in self.equipment_signals
            if e.kind == "emissions_unit"
        ]
        capacities = [
            f"{e.description or e.unit_type}: {e.design_capacity} {e.capacity_uom or ''}".strip()
            for e in self.equipment_signals
            if e.kind == "emissions_unit" and e.design_capacity
        ]
        comp = self.compliance or ComplianceSummary()
        latest_release = self.release_history[0] if self.release_history else None
        return {
            "registry_id": p.registry_id,
            "name": p.name,
            "address": p.address,
            "city": p.city,
            "state": p.state,
            "postal_code": p.postal_code,
            "epa_region": p.epa_region,
            "latitude": p.latitude,
            "longitude": p.longitude,
            "matched_via": join(p.matched_via),
            "naics_codes": join(self.naics_codes),
            "manufacturing_naics": self.manufacturing_naics,
            "program_record_count": self.program_record_count,
            "distinct_program_count": self.distinct_program_count,
            "program_acronyms": join(self.program_acronyms),
            "owners": join(dict.fromkeys(owners)),
            "operators": join(dict.fromkeys(operators)),
            "parents": join(dict.fromkeys(parents)),
            "tri_facility_id": self.tri_facility_id,
            "tri_parent_company": self.tri_parent_company,
            "tri_latest_year": self.tri_latest_year,
            "tri_chemical_count": self.tri_chemical_count,
            "public_contacts": join(
                dict.fromkeys(f"{c.name} <{c.email or ''}> {c.phone or ''}".strip() for c in public)
            ),
            "technical_contacts": join(dict.fromkeys(f"{c.name} {c.title or ''}".strip() for c in technical)),
            "contact_count": len(self.contacts),
            "pollutants": join(x.name for x in self.pollutants[:25]),
            "equipment_units": join(units),
            "ghgrp_subparts": join(self.ghgrp.reported_subparts) if self.ghgrp else "",
            "ghgrp_latest_co2e_metric_tons": self.ghgrp.latest_co2e_metric_tons if self.ghgrp else None,
            "air_permit_universe": self.air_permit_universe,
            "plant_status": self.plant_status,
            "tri_closed": p.tri_closed,
            "air_permit_status": self.air_permit_status,
            "tri_parent_duns": self.tri_parent_duns,
            "tri_foreign_parent_duns": self.tri_foreign_parent_duns,
            "equipment_capacities": join(capacities),
            "inspections_5yr": comp.inspections_5yr,
            "last_inspection": comp.last_inspection,
            "formal_actions_5yr": comp.formal_actions_5yr,
            "penalties_5yr_usd": comp.penalties_5yr_usd,
            "tri_total_lb_latest": latest_release.total_lb if latest_release else None,
            "tri_total_lb_latest_year": latest_release.year if latest_release else None,
            "tri_total_change_1yr_pct": self.release_change_pct(1),
            "tri_total_change_5yr_pct": self.release_change_pct(5),
            "tri_total_lb_by_year": join(
                f"{r.year}={r.total_lb:.0f}" for r in self.release_history if r.total_lb is not None
            ),
            "notes": join(self.notes),
        }
