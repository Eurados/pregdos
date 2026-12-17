"""How much memory a TOPAS field needs, and how many threads fit a budget (#81, #175).

TOPAS runs a field as a ``G4MTRunManager``: the master and every worker thread hold their own
copy of each scorer's arrays.  A scorer on a dose grid of 21.8 M bins costs 174 MB a copy, and
28 copies of it took a 31 GB machine down.  Everything else -- the CT, the materials and their
physics tables -- is shared, and does not depend on the thread count.  So::

    memory(threads) = fixed + (threads + 1) * scorers + threads * per-thread overhead

``fixed`` is a calibrated function of the CT: its voxel count, and the number of materials
TOPAS makes from it, one per distinct CT number (``TsImagingToMaterialSchneider`` creates
them as the CT's values are met).  ``scorers`` follows ``TsVBinnedScorer``, which allocates a
``double`` a bin for the sum, and a second moment and a count a bin as well when the standard
deviation, variance or mean is reported.  ``ProtonLET`` carries a denominator sub-scorer of
its own, the same size.

The estimate lowers the thread count to fit; it never raises it, and it never refuses a run:
when not even one thread fits, the field runs on one, with a warning.
"""

from __future__ import annotations

import math
import re
import sys
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pydicom

MIB = 1 << 20
GIB = 1 << 30

# Calibrated on OpenTOPAS 4.3.0 with PregDos's default physics (#175).  Peak RSS of real
# fields, stopped once their first run was underway: the head phantom (46.4 M CT voxels, 2809
# materials, 15.3 M-bin dose grid) on 1, 2, 4 and 8 threads with a dose scorer, with dose and
# LETd, and with dose and its standard deviation; the same CT as one vacuum material; and a
# 62.5 M-voxel CT of 2 materials.  The model is within 2 % of every one of them.
#: Per CT voxel: TOPAS's voxel geometry and navigation, and Geant4's own start, folded in.
CT_BYTES_PER_VOXEL = 15
#: Per material TOPAS makes from the CT: the material and its physics tables.
BYTES_PER_MATERIAL = int(1.05 * MIB)
#: Per worker thread, besides its scorer copies (measured: 6 MiB).
THREAD_OVERHEAD_BYTES = 16 * MIB
#: Left over on top of the estimate, for what the model does not see.
MARGIN = 1.10

# `<type>:Sc/<scorer>/<parameter> = <value>`, and the same for Ge/ (component binning) and the
# RTDOSE grid the patient's dose grid is cloned from.
_SC_RE = re.compile(r"^\s*\w+:Sc/(?P<scorer>[^/\s]+)/(?P<param>[^\s=]+)\s*=\s*(?P<value>.*?)\s*(?:#.*)?$",
                    re.MULTILINE)
_GE_BINS_RE = re.compile(r"^\s*i:Ge/(?P<component>[^/\s]+)/(?P<axis>[XYZ])Bins\s*=\s*(?P<value>\d+)", re.MULTILINE)
_QUOTED_RE = re.compile(r'"([^"]*)"')


@dataclass(frozen=True)
class Scorer:
    name: str
    bins: int
    bytes_per_bin: int

    @property
    def bytes(self) -> int:
        return self.bins * self.bytes_per_bin


def _bytes_per_bin(reports: set[str]) -> int:
    """``TsVBinnedScorer::...`` allocates these maps for these reports (OpenTOPAS 4.3.0)."""
    reports = {r.lower() for r in reports} or {"sum"}
    second = bool(reports & {"second_moment", "variance", "standard_deviation"})
    mean = "mean" in reports
    count = second or mean or "count_in_bin" in reports
    first = second or mean or bool(reports & {"sum", "cumulativevolumehistogram",
                                              "differentialvolumehistogram"})
    arrays = first + (second or mean) + count + ("min" in reports) + ("max" in reports)
    return 8 * arrays


def scorers(text: str, ct_voxels: int, dose_grid_bins: int) -> list[Scorer]:
    """The binned scorers of a TOPAS input, with their bins and bytes per bin, one copy each.

    Bins come from the scorer's own ``XBins``/``YBins``/``ZBins`` when it gives any.  Without
    them, a scorer on ``Patient`` covers the CT, one on ``Patient/RTDoseGrid`` the RTDOSE grid,
    and one on another component that component's own ``Ge`` binning.
    """
    params: dict[str, dict[str, str]] = {}
    for m in _SC_RE.finditer(text):
        params.setdefault(m.group("scorer"), {})[m.group("param")] = m.group("value")
    ge_bins: dict[str, dict[str, int]] = {}
    for m in _GE_BINS_RE.finditer(text):
        ge_bins.setdefault(m.group("component"), {})[m.group("axis")] = int(m.group("value"))

    found = []
    for name, p in params.items():
        if "Quantity" not in p or "Component" not in p:
            continue
        if _unquote(p.get("Active", "")).lower() in ("false", "f", "0"):
            continue
        component = _unquote(p["Component"])
        own = [int(p[f"{axis}Bins"]) for axis in "XYZ" if p.get(f"{axis}Bins", "").isdigit()]
        if own:
            bins = math.prod(own)
        elif component == "Patient":
            bins = ct_voxels
        elif component.endswith("/RTDoseGrid"):
            bins = dose_grid_bins
        else:
            bins = math.prod(ge_bins.get(component, {}).values() or [1])
        per_bin = _bytes_per_bin(set(_QUOTED_RE.findall(p.get("Report", ""))))
        if _unquote(p["Quantity"]) == "ProtonLET":
            per_bin *= 2          # TsScoreProtonLET_Denominator, a sub-scorer of the same grid
        found.append(Scorer(name, bins, per_bin))
    return found


def _unquote(value: str) -> str:
    m = _QUOTED_RE.search(value)
    return m.group(1) if m else value.strip()


@dataclass(frozen=True)
class FieldMemory:
    """A field's estimated memory: what is shared, and what each scorer copy costs."""

    fixed: int
    scorers: int

    def at(self, threads: int) -> int:
        raw = self.fixed + (threads + 1) * self.scorers + threads * THREAD_OVERHEAD_BYTES
        return int(raw * MARGIN)

    def threads_within(self, budget: int, requested: int) -> int:
        """The most threads, up to ``requested``, whose estimate fits ``budget``; at least 1."""
        threads = max(1, requested)
        while threads > 1 and self.at(threads) > budget:
            threads -= 1
        return threads


def fixed_bytes(ct_voxels: int, materials: int) -> int:
    return CT_BYTES_PER_VOXEL * ct_voxels + BYTES_PER_MATERIAL * materials


#: Per CT voxel and structure in a mask pre-pass run: the mask scorer's sum, held by the
#: master and the one worker (16 B), and TOPAS's bit of RTSTRUCT membership.
PREPASS_BYTES_PER_VOXEL_PER_STRUCTURE = 16.125


def prepass_bytes(ct_voxels: int, structures: int) -> int:
    """A mask pre-pass run of ``structures`` masks: one thread, one material (vacuum).

    Measured on the head phantom with 1, 2, 4 and 8 structures a run: 1.36, 2.06, 3.47 and
    6.28 GiB, within 1 % of this before the margin."""
    raw = (fixed_bytes(ct_voxels, 1) + THREAD_OVERHEAD_BYTES
           + structures * PREPASS_BYTES_PER_VOXEL_PER_STRUCTURE * ct_voxels)
    return int(raw * MARGIN)


def structures_per_prepass_run(budget: int, ct_voxels: int, structures: int) -> int:
    """The most structures, up to all of them, one pre-pass run can mask within ``budget``;
    at least 1."""
    per_run = max(1, structures)
    while per_run > 1 and prepass_bytes(ct_voxels, per_run) > budget:
        per_run -= 1
    return per_run


# ---------------------------------------------------------------------------
# What the machine or the job has
# ---------------------------------------------------------------------------

def parse_slurm_memory(value: str) -> int | None:
    """``[scheduler] memory`` in bytes, read as ``sbatch --mem`` reads it: megabytes unless
    a K, M, G or T suffix says otherwise.  None when empty or not a size."""
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([KMGT]?)B?\s*", value.upper())
    if not m:
        return None
    scale = {"K": 1 << 10, "": MIB, "M": MIB, "G": GIB, "T": 1 << 40}[m.group(2)]
    return int(float(m.group(1)) * scale)


def available_memory() -> int | None:
    """What a field started now could use on this machine, in bytes, or None if unknown.

    ``MemAvailable``, not ``MemTotal``: page cache counts as free, other programs do not.  A
    cgroup limit on the web process -- a systemd ``MemoryMax``, a container -- binds the
    fields it starts too, so the headroom under it counts when it is smaller.
    """
    if not sys.platform.startswith("linux"):
        return None
    try:
        meminfo = Path("/proc/meminfo").read_text()
    except OSError:
        return None
    m = re.search(r"^MemAvailable:\s+(\d+) kB", meminfo, re.MULTILINE)
    if not m:
        return None
    available = int(m.group(1)) * 1024
    headroom = _cgroup_headroom()
    return min(available, headroom) if headroom is not None else available


def _cgroup_headroom() -> int | None:
    """The smallest ``memory.max - memory.current`` from this process's cgroup (v2) up."""
    try:
        line = next(ln for ln in Path("/proc/self/cgroup").read_text().splitlines() if ln.startswith("0::"))
    except (OSError, StopIteration):
        return None
    root = Path("/sys/fs/cgroup")
    group = root / line[3:].lstrip("/")
    headroom = None
    while True:
        try:
            limit = (group / "memory.max").read_text().strip()
            current = int((group / "memory.current").read_text().strip())
            if limit.isdigit():
                left = max(0, int(limit) - current)
                headroom = left if headroom is None else min(headroom, left)
        except (OSError, ValueError):
            pass
        if group == root or root not in group.parents:
            return headroom
        group = group.parent


# ---------------------------------------------------------------------------
# What the CT costs
# ---------------------------------------------------------------------------

def ct_materials(series, sections_low: int, sections_high: int) -> int:
    """How many materials TOPAS makes from this CT: its distinct CT numbers, clamped to the
    table's sections as ``TsImagingToMaterialSchneider`` clamps them."""
    seen = np.zeros(sections_high - sections_low, dtype=bool)
    for hu in series.hu_slices():
        values = np.clip(np.rint(hu), sections_low, sections_high - 1).astype(np.int64) - sections_low
        seen[np.unique(values)] = True
    return int(np.count_nonzero(seen))


def dose_grid_bins(path: Path) -> int:
    """Voxels of the RTDOSE grid a patient's dose grid is cloned from."""
    ds = pydicom.dcmread(path, stop_before_pixels=True)
    return int(ds.Rows) * int(ds.Columns) * int(getattr(ds, "NumberOfFrames", 1) or 1)
