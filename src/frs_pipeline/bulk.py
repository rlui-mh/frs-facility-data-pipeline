"""Optional local FRS / NEI bulk-download support.

Live tests showed that some FRS data is **not** exposed by the open Envirofacts API:
frs_affiliation / organization tables, frs_contact, frs_association and any
GIS/coordinate table all return 404 ("The table is not available"). EPA does publish the
same data as free state bulk downloads ("FRS state combined" CSV files), and the 2023
National Emissions Inventory (NEI) publishes process-level files with emissions units.

Point --bulk-dir (or FRS_BULK_DIR) at a directory containing any of:

* <ST>_ORGANIZATION_FILE.CSV  - OWNER / OPERATOR / PARENT COMPANY affiliations
* <ST>_CONTACT_FILE.CSV       - regulatory contacts (name, title, phone, email)
* <ST>_FACILITY_FILE.CSV      - LATITUDE83 / LONGITUDE83
* <ST>_SUPP_INTEREST_FILE.CSV - supplemental program links
* NEI process CSVs (e.g. emis_sum_proc_*.csv) - emissions units (equipment signals)

Files may also sit inside .zip archives in that directory. Nothing is downloaded
automatically.
"""

from __future__ import annotations

import csv
import io
import logging
import zipfile
from collections import defaultdict
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

csv.field_size_limit(10_000_000)


def _iter_csv_sources(bulk_dir: Path, needle: str) -> Iterator[tuple[str, io.TextIOBase]]:
    needle = needle.upper()
    # The same CSV is often present extracted *and* inside one or more zips (e.g. the
    # NEI regional zips also sit inside the national nei2023_process.zip). Scan each
    # distinct file name only once, preferring the extracted copy.
    seen: set[str] = set()
    paths = sorted((p for p in bulk_dir.rglob("*") if p.is_file()), key=lambda p: (p.suffix.lower() == ".zip", str(p)))
    for path in paths:
        if path.suffix.lower() == ".csv" and needle in path.name.upper():
            if path.name.upper() in seen:
                continue
            seen.add(path.name.upper())
            with path.open("r", encoding="utf-8", errors="replace", newline="") as fh:
                yield path.name, fh
        elif path.suffix.lower() == ".zip":
            try:
                zf = zipfile.ZipFile(path)
            except zipfile.BadZipFile:
                continue
            with zf:
                for member in zf.namelist():
                    base = Path(member).name.upper()
                    if base.endswith(".CSV") and needle in base:
                        if base in seen:
                            continue
                        seen.add(base)
                        with zf.open(member) as raw:
                            yield (
                                f"{path.name}:{member}",
                                io.TextIOWrapper(raw, encoding="utf-8", errors="replace", newline=""),
                            )
                    elif base.endswith(".ZIP") and needle in base:
                        # NEI national zip contains one zip per EPA region.
                        with zf.open(member) as raw:
                            inner_bytes = io.BytesIO(raw.read())
                        try:
                            inner = zipfile.ZipFile(inner_bytes)
                        except zipfile.BadZipFile:
                            continue
                        with inner:
                            for m2 in inner.namelist():
                                if m2.upper().endswith(".CSV"):
                                    if Path(m2).name.upper() in seen:
                                        continue
                                    seen.add(Path(m2).name.upper())
                                    with inner.open(m2) as raw2:
                                        yield (
                                            f"{path.name}:{member}:{m2}",
                                            io.TextIOWrapper(raw2, encoding="utf-8", errors="replace", newline=""),
                                        )


def _rows_for_ids(
    bulk_dir: Path, needle: str, key: str, ids: set[str], states: set[str] | None = None
) -> dict[str, list[dict[str, str]]]:
    out: dict[str, list[dict[str, str]]] = defaultdict(list)
    if not ids:
        return out
    for name, fh in _iter_csv_sources(bulk_dir, needle):
        upper = name.upper()
        if states and "_FILE" in upper:
            prefix = Path(upper.split(":")[-1]).name[:2]
            if prefix.isalpha() and prefix not in states:
                continue
        reader = csv.DictReader(fh)
        if reader.fieldnames:
            reader.fieldnames = [f.strip().lower() for f in reader.fieldnames]
        if reader.fieldnames and key not in reader.fieldnames:
            continue
        for row in reader:
            rid = (row.get(key) or "").strip()
            if rid in ids:
                out[rid].append(row)
        log.debug("scanned %s", name)
    return out


class BulkIndex:
    """Lazy index over local bulk files for a set of registry ids / EIS ids."""

    def __init__(self, bulk_dir: str | Path | None) -> None:
        self.bulk_dir = Path(bulk_dir).expanduser() if bulk_dir else None
        self._cache: dict[tuple[str, frozenset[str]], dict[str, list[dict[str, str]]]] = {}
        self._nei_cache: dict[str, list[dict[str, str]]] = {}
        self._nei_scanned: set[str] = set()
        self._nei_regions: set[str] | None = set()

    @property
    def available(self) -> bool:
        return bool(self.bulk_dir and self.bulk_dir.is_dir())

    def _get(
        self, needle: str, key: str, ids: Iterable[str], states: set[str] | None
    ) -> dict[str, list[dict[str, str]]]:
        idset = frozenset(i for i in ids if i)
        if not self.available or not idset:
            return {}
        ck = (needle + "|" + ",".join(sorted(states or [])), idset)
        if ck not in self._cache:
            self._cache[ck] = _rows_for_ids(self.bulk_dir, needle, key, set(idset), states)  # type: ignore[arg-type]
        return self._cache[ck]

    def organizations(
        self, registry_ids: Iterable[str], states: set[str] | None = None
    ) -> dict[str, list[dict[str, str]]]:
        return self._get("ORGANIZATION_FILE", "registry_id", registry_ids, states)

    def contacts(self, registry_ids: Iterable[str], states: set[str] | None = None) -> dict[str, list[dict[str, str]]]:
        return self._get("CONTACT_FILE", "registry_id", registry_ids, states)

    def facilities(
        self, registry_ids: Iterable[str], states: set[str] | None = None
    ) -> dict[str, list[dict[str, str]]]:
        return self._get("FACILITY_FILE", "registry_id", registry_ids, states)

    def nei_process_rows(
        self,
        eis_ids: Iterable[str] = (),
        tri_ids: Iterable[str] = (),
        regions: Iterable[str] | None = None,
    ) -> dict[str, list[dict[str, str]]]:
        """NEI process rows keyed by EIS facility id or TRI facility id.

        Not every NEI facility is linked in FRS under the EIS acronym (e.g. Nucor
        Steel Arkansas, EIS id 1084511), but the NEI process file carries the TRI
        facility id, so matching on either id raises the hit rate.
        """
        eis_set = {i for i in eis_ids if i}
        tri_set = {i for i in tri_ids if i}
        if not self.available or not (eis_set or tri_set):
            return {}
        wanted = eis_set | tri_set
        req_regions = {str(int(r)) for r in (regions or []) if str(r).strip().isdigit()} or None
        regions_covered = self._nei_regions is None or (req_regions is not None and req_regions <= self._nei_regions)
        if wanted <= self._nei_scanned and regions_covered:
            return {k: self._nei_cache[k] for k in wanted if k in self._nei_cache}
        # Scan for every id already requested plus the new ones, so cached ids stay complete.
        scan_ids = wanted | self._nei_scanned
        if self._nei_scanned and not regions_covered:
            req_regions = None  # need regions not scanned before: fall back to all regions
        scan_regions = None if req_regions is None else req_regions | (self._nei_regions or set())
        if self._nei_regions is None and self._nei_scanned:
            scan_regions = None
        region_tags = {f"_R{int(r)}" for r in (scan_regions or [])}
        out: dict[str, list[dict[str, str]]] = defaultdict(list)
        seen_files: set[str] = set()
        for needle in ("PROCESS", "EMIS_SUM_PROC"):
            for name, fh in _iter_csv_sources(self.bulk_dir, needle):  # type: ignore[arg-type]
                base = Path(name.split(":")[-1]).name.upper()
                if base in seen_files:
                    continue  # same regional file extracted and/or inside another zip
                seen_files.add(base)
                upper_name = name.upper()
                if (
                    region_tags
                    and "_R" in upper_name
                    and not any(t + ".ZIP" in upper_name or t + ".CSV" in upper_name for t in region_tags)
                ):
                    continue
                reader = csv.DictReader(fh)
                if reader.fieldnames:
                    reader.fieldnames = [f.strip().lower() for f in reader.fieldnames]
                if not reader.fieldnames or "eis facility id" not in reader.fieldnames:
                    continue
                for row in reader:
                    fid = (row.get("eis facility id") or "").strip()
                    tid = (row.get("tri facility id") or "").strip()
                    keys = ([fid] if fid in scan_ids else []) + ([tid] if tid in scan_ids else [])
                    for k in keys:
                        out[k].append(row)
        self._nei_scanned |= scan_ids
        self._nei_regions = None if scan_regions is None else set(scan_regions)
        for k in scan_ids:
            self._nei_cache[k] = out.get(k, [])
        return {k: self._nei_cache[k] for k in wanted if self._nei_cache.get(k)}


def clean(value: Any) -> str | None:
    if value is None:
        return None
    s = " ".join(str(value).split())
    return s or None
