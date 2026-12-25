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
    #: Total reported release across media (pounds for TRI, tons for NEI) when known.
    total_release: float | None = None
    unit: str | None = None
    media: dict[str, float] = field(default_factory=dict)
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
    tri_latest_year: str | None = None
    tri_chemical_count: int = 0
    contacts: list[Contact] = field(default_factory=list)
    pollutants: list[Pollutant] = field(default_factory=list)
    equipment_signals: list[EquipmentSignal] = field(default_factory=list)
    ghgrp: GhgrpInfo | None = None
    air_permit_universe: str | None = None
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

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
            "notes": join(self.notes),
        }
