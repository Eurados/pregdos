"""Parse TOPAS scorer CSV output and scale it to plan dose.

A finished run directory holds one CSV per scorer, next to the TOPAS input that produced
them.  This module turns those files into rows for the results page.

Reading the CSV
---------------
TOPAS writes a comment header and then the data.  Everything we need is in the header, so
nothing is inferred from the filename::

    # TOPAS Version: 4.2.p3
    # Parameter File: topas_field01.txt
    # Results for scorer: AmBDose_BrainStem
    # Filtered by: OnlyIncludeParticlesNamed = 1 "neutron"
    # Filtered by: OnlyIncludeIfInRTStructure = 1 "BrainStem"
    # Scored in component: Patient
    # AmbientDoseEquivalent ( Sv ) : Sum   Standard_Deviation
    1.049973996636311e-11, 5.038408614663083e-15

The final comment line names the quantity, its unit, and the reported columns.  A scorer
with more than one bin prepends its bin indices to every data row, so the number of leading
index columns is derived per row as ``len(row) - len(reported columns)`` rather than assumed
to be three (structure-average scorers are ``1x1x1`` and have none).

Scaling to plan dose
--------------------
TOPAS reports the dose accumulated over the histories it actually simulated.  To express it
as the dose the *plan* delivers, multiply by the ratio of real particles to simulated
histories.  dicomexport records the plan's particle budget in the TOPAS input's header::

    # TOTAL_NUMBER_OF_PARTICLES: 19063585498
    # REQUESTED_HISTORIES: 20000
    # PARTICLE_SCALING: 953179.27

``PARTICLE_SCALING`` is ``TOTAL_NUMBER_OF_PARTICLES / REQUESTED_HISTORIES`` times a
field-specific factor, so it -- not the raw ratio -- is the value to build on.  But TOPAS does
not simulate ``REQUESTED_HISTORIES``: the per-spot weights are integers, and their sum is what
actually runs (19990 rather than 20000 in the example above; at low statistics whole spots
round away and the gap grows).  dicomexport >= 2.0 records that sum as
``# SIMULATED_HISTORIES:``; older inputs have only ``uv:Tf/spotWeight/Values`` to add up.
Hence::

    scale = PARTICLE_SCALING * REQUESTED_HISTORIES / SIMULATED_HISTORIES

Uncertainty
-----------
TOPAS's ``Standard_Deviation`` column is the sample SD of the *per-history* contributions --
not a standard error, and √N too small as an error on the reported ``Sum``.  The statistical
uncertainty we report depends on how the field was run (see
:meth:`ScorerResult.relative_uncertainty`):

* **sources mode** (dicomexport >= 2.0, the default): the field runs as B identical batches, and
  each scorer writes one result per batch, ``<scorer>_Run_0000.csv`` onwards.  The dose is their
  sum, and its standard error is ``√B · SD(batch sums)`` -- batch means.  TOPAS's own
  ``Standard_Deviation`` is not usable here: it is taken over events, and an event holds one
  proton from every spot still firing, so it measures how unequal the events are, not noise.
  Measured on the head phantom, it overstated the uncertainty 3-26× (#130).  A single batch
  (a "single batch" run) has no uncertainty.
* **time-feature mode**: ``√N · SD / Sum`` with N the protons simulated.  Conservative, since it
  counts the spread between spots as noise (about 2× batch means in-field, same phantom).

Both are invariant under the deterministic plan scaling.

.. warning::
   The **absolute** dose values are still under validation (issue #50): how TOPAS normalises a
   structure-filtered scorer is being confirmed against a known reference dose.  The scaling
   and the uncertainty implemented here are separate, independently correct steps applied to
   whatever TOPAS reports at the units it claims.
"""

from __future__ import annotations

import json
import math
import re
import statistics
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .textio import read_text_lenient

# The final comment line, e.g. `# DoseToMedium ( Gy ) : Sum   Standard_Deviation`
_QUANTITY_RE = re.compile(r"^#\s*(?P<quantity>\w+)\s*\(\s*(?P<unit>[^)]*?)\s*\)\s*:\s*(?P<columns>.+?)\s*$")
_SCORER_RE = re.compile(r"^#\s*Results for scorer:\s*(?P<name>.+?)\s*$")
_PARAMETER_FILE_RE = re.compile(r"^#\s*Parameter File:\s*(?P<name>.+?)\s*$")
_STRUCTURE_RE = re.compile(r'^#\s*Filtered by:\s*OnlyIncludeIfInRTStructure\s*=\s*\d+\s*"(?P<name>.+?)"\s*$')
_PARTICLE_RE = re.compile(r'^#\s*Filtered by:\s*OnlyIncludeParticlesNamed\s*=\s*\d+\s*"(?P<name>.+?)"\s*$')
_COMPONENT_RE = re.compile(r"^#\s*Scored in component:\s*(?P<name>.+?)\s*$")
_VERSION_RE = re.compile(r"^#\s*TOPAS Version:\s*(?P<version>.+?)\s*$")

# Plan scaling, from the header dicomexport writes into the TOPAS input.
_HEADER_VALUE_RE = re.compile(r"^#\s*(?P<key>[A-Z_]+):\s*(?P<value>[-\d.eE+]+)\s*$", re.MULTILINE)
# `# SPOT_MODE: sources` -- a word, so `_HEADER_VALUE_RE` does not cover it.
_SPOT_MODE_RE = re.compile(r"^#\s*SPOT_MODE:\s*(?P<mode>\w+)\s*$", re.MULTILINE)
_SPOT_WEIGHT_RE = re.compile(r"uv:Tf/spotWeight/Values\s*=\s*(?P<count>\d+)(?P<values>(?:\s+\d+)+)")
# dicomexport stamps the RTPLAN's SOPInstanceUID into every field it generates:
#     # SOP_INSTANCE_UID 1.2.246.352.221.5164...
# No colon and a non-numeric value, so `_HEADER_VALUE_RE` does not cover it.
_PLAN_UID_RE = re.compile(r"^#\s*SOP_INSTANCE_UID\s+(?P<uid>[0-9.]+)\s*$", re.MULTILINE)

# TOPAS writes `-nan` / `nan` / `inf`; float() accepts them, so a NaN reaches us silently.
_SUM = "Sum"
_STANDARD_DEVIATION = "Standard_Deviation"

# Scorer CSVs produced by a run.  `IfOutputFileAlreadyExists = "Increment"` can append an
# index, so `topas_field01_neutron_Fetus_1.csv` is the same scorer, run again.
_INCREMENT_RE = re.compile(r"^(?P<stem>.+?)_(?P<index>\d+)$")
# `topas_field01_neutron_Fetus_Run_0003`: batch 3 of a sources-mode field, written because
# PregDos sets OutputAfterRun on its scorers there (#130).  TOPAS then writes no total.
_BATCH_RE = re.compile(r"^(?P<stem>.+)_Run_(?P<batch>\d+)$")
#: A batch file written a second time: TOPAS's ``Increment`` policy adds ``_<k>`` when the file
#: exists, which happens when a finished run is submitted again without clearing (#166).
_REPEATED_BATCH_RE = re.compile(r"^(?P<stem>.+)_Run_\d+_\d+$")

# dicomexport >= 1.5.0 names its output `<base>_field<NN>.txt`, where NN is the DICOM
# BeamNumber. `beam_names()` is keyed the same way so the number in the filename lines up
# with the clinical beam name, and the two never drift apart.
_FIELD_NUMBER_RE = re.compile(r"_field(?P<number>\d+)\.txt$")


class ResultsError(Exception):
    """A scorer CSV could not be understood.  Callers flash this, they do not crash on it."""


@dataclass(slots=True)
class PlanScaling:
    """Factor converting scored dose into the dose the whole plan delivers."""

    particle_scaling: float
    """``PARTICLE_SCALING`` from the TOPAS input header."""
    requested_histories: int
    """``REQUESTED_HISTORIES`` -- what was asked for, not what ran."""
    simulated_histories: int
    """Protons TOPAS actually ran: ``SIMULATED_HISTORIES``, or ``sum(uv:Tf/spotWeight/Values)``
    for an input from dicomexport < 2.0.  0 when neither is there."""
    total_particles: Optional[float] = None
    """``TOTAL_NUMBER_OF_PARTICLES``, kept for display."""
    spot_mode: str = "timefeature"
    """``SPOT_MODE``.  Inputs from dicomexport < 2.0 have none, and are time-feature."""
    runs: int = 0
    """``RUNS``: batches in sources mode, spots in time-feature mode.  0 if absent."""
    events_per_run: int = 0
    """``EVENTS_PER_RUN``, sources mode only: the heaviest spot's protons per run."""
    spots: int = 0
    """``SPOTS``: the field's spot count.  0 if absent."""

    @property
    def factor(self) -> float:
        """Multiply a scored value by this to get the plan value."""
        if self.simulated_histories <= 0:
            return self.particle_scaling
        return self.particle_scaling * self.requested_histories / self.simulated_histories

    @property
    def rounding_correction(self) -> float:
        """How much the integer spot weights shifted the scaling, as a ratio.

        1.0 means the simulation ran exactly the requested histories.  Values far from 1.0
        mean the statistics were low enough that whole spots rounded away.
        """
        if self.simulated_histories <= 0:
            return 1.0
        return self.requested_histories / self.simulated_histories


@dataclass(slots=True)
class ScorerResult:
    """One scorer CSV, parsed and scaled."""

    csv_name: str
    scorer: str
    quantity: str
    unit: str
    columns: List[str]
    rows: List[Tuple[Tuple[int, ...], Dict[str, float]]] = field(default_factory=list)
    """``(bin_index, {column: value})``.  Structure scorers have exactly one row and an
    empty bin index."""
    structure: str = ""
    """RT structure the scorer was restricted to, or "" for an unfiltered scorer."""
    component: str = ""
    """TOPAS component the scorer was attached to, e.g. ``Patient``."""
    particle: str = ""
    """``OnlyIncludeParticlesNamed`` filter, or "" if the scorer counted every particle."""
    parameter_file: str = ""
    topas_version: str = ""
    run_index: Optional[int] = None
    """Set when `IfOutputFileAlreadyExists = Increment` produced `..._1.csv` etc."""
    batch_sums: Optional[List[float]] = None
    """Each batch's ``Sum``, in order, when this result adds up a sources-mode field's
    ``_Run_NNNN`` files (:func:`combine_batches`).  None for a result TOPAS accumulated."""

    @property
    def field_number(self) -> Optional[int]:
        """DICOM ``BeamNumber`` of the field that produced this scorer, from dicomexport's
        ``_field<NN>`` TOPAS input name."""
        if (m := _FIELD_NUMBER_RE.search(self.parameter_file)):
            return int(m.group("number"))
        return None

    @property
    def is_single_bin(self) -> bool:
        return len(self.rows) == 1 and not self.rows[0][0]

    def _value(self, column: str) -> Optional[float]:
        if not self.is_single_bin:
            return None
        return self.rows[0][1].get(column)

    @property
    def raw_sum(self) -> Optional[float]:
        return self._value(_SUM)

    @property
    def raw_standard_deviation(self) -> Optional[float]:
        return self._value(_STANDARD_DEVIATION)

    @property
    def problem(self) -> Optional[str]:
        """Why this result must not be shown as a dose, or None when it is usable.

        A NaN ``Sum`` is the signature of the OpenTOPAS < 4.2.3 multithreaded scorer merge
        (issue #49): the value is not a small dose, it is not a dose at all.
        """
        if not self.is_single_bin:
            return None  # multi-bin grids are not summarised as a single dose
        total = self.raw_sum
        if total is None:
            return f"scorer reported no {_SUM} column"
        if math.isnan(total):
            return ("scorer Sum is NaN — this run used OpenTOPAS < 4.2.3, whose multithreaded "
                    "scorer merge corrupts Sum and under-estimates the uncertainty (see #49)")
        if math.isinf(total):
            return "scorer Sum is infinite"
        return None

    @property
    def usable(self) -> bool:
        return self.problem is None

    def relative_uncertainty(self, scaling: Optional[PlanScaling]) -> Optional[float]:
        """Fractional 1σ Monte-Carlo statistical uncertainty on the dose, or None.

        **Batches** (sources mode): the dose is the sum of B independent, identical batches, so

            SE(dose)/dose = √B · SD(batch sums) / Σ batch sums

        with B >= 2.  A sources-mode field that ran as one batch -- "single batch" on the setup page -- has none:
        TOPAS's per-event ``Standard_Deviation`` overstates it many times (module docstring).

        **Time-feature mode**: TOPAS reports ``Sum`` (the total over ``N`` simulated histories) and
        ``Standard_Deviation`` = ``s``, the sample SD of the *per-history* contributions --
        **not** a standard error, and not the uncertainty on ``Sum``.  The estimate we report
        is the mean dose per proton (``Sum/N``) multiplied by the plan's proton count, so the
        relevant error is the standard error of that mean:

            SE(dose)/dose = √N · s / Sum   =   (s / mean) / √N

        ``N`` is the number of histories actually simulated (``SIMULATED_HISTORIES``), which we
        already parse for the plan scaling.  This ratio is dimensionless and **invariant under
        the plan scaling** -- multiplying ``Sum`` by a constant to reach plan dose multiplies
        the absolute error by the same constant -- so it applies unchanged to the scaled dose.
        It depends on how many histories were *simulated*, never on the plan's proton count.
        """
        if self.batch_sums is not None:
            total = sum(self.batch_sums)
            if len(self.batch_sums) < 2 or total == 0.0 or math.isnan(total):
                return None
            return math.sqrt(len(self.batch_sums)) * statistics.stdev(self.batch_sums) / abs(total)
        if scaling is None or scaling.spot_mode == "sources":
            return None
        sd = self.raw_standard_deviation
        total = self.raw_sum
        n = scaling.simulated_histories
        if sd is None or math.isnan(sd) or total in (None, 0.0) or math.isnan(total) or n <= 0:
            return None
        return math.sqrt(n) * sd / abs(total)

    def scaled(self, scaling: Optional[PlanScaling]) -> Tuple[Optional[float], Optional[float]]:
        """``(dose, uncertainty)`` scaled to plan dose, or ``(None, None)`` if unusable.

        ``uncertainty`` is the **absolute 1σ statistical uncertainty** on the reported dose
        (``dose × relative_uncertainty``), not the raw ``Standard_Deviation`` column -- see
        :meth:`relative_uncertainty`.  It is None when the histories needed to form a proper
        error are unavailable (no plan scaling).
        """
        if not self.usable:
            return None, None
        factor = scaling.factor if scaling else 1.0
        total = self.raw_sum
        dose = None if total is None else total * factor
        rel = self.relative_uncertainty(scaling)
        uncertainty = None if (dose is None or rel is None) else abs(dose) * rel
        return dose, uncertainty


# ---------------------------------------------------------------------------
# Plan scaling
# ---------------------------------------------------------------------------

def plan_uid(run_dir: str | Path) -> Optional[str]:
    """The RTPLAN ``SOPInstanceUID`` this run simulated, or None if it cannot be determined.

    Read from the *generated TOPAS input* rather than from the study's RTPLAN file, so the UID
    names the plan that was actually simulated.  The study directory can be re-uploaded or
    replaced after a run; the inputs in the run directory cannot.

    Every field of one plan carries the same UID.  If the fields disagree, the run mixes plans
    and no single UID describes it, so return None rather than name one of them.
    """
    uids = set()
    for topas_input in field_inputs(run_dir).values():
        try:
            text = read_text_lenient(topas_input)
        except OSError:
            continue
        if (m := _PLAN_UID_RE.search(text)):
            uids.add(m.group("uid"))
    return uids.pop() if len(uids) == 1 else None


# `# BEAM_NAME: Field 1` -- the TPS's name for the field, dicomexport >= 2.0 (#129).
_BEAM_NAME_RE = re.compile(r"^#\s*BEAM_NAME:\s*(?P<name>.+?)\s*$")
_HEADER_LINES = 40


def field_beam_name(topas_input: str | Path) -> str:
    """The field's ``BEAM_NAME`` from the head of its TOPAS input, or "" if absent.

    Reads only the first lines: the run page asks for every field on every poll, and a
    sources-mode input runs to thousands of lines.
    """
    try:
        with open(topas_input, encoding="utf-8", errors="replace") as handle:
            for _, line in zip(range(_HEADER_LINES), handle):
                if (m := _BEAM_NAME_RE.match(line)):
                    return m.group("name")
    except OSError:
        pass
    return ""


def parse_plan_scaling(topas_input: str | Path) -> Optional[PlanScaling]:
    """Read the plan particle budget from a generated TOPAS input file.

    Returns None when the header is absent -- an older dicomexport, or a hand-written file --
    so callers can fall back to reporting unscaled values rather than failing.
    """
    try:
        text = read_text_lenient(topas_input)
    except OSError:
        return None

    header = {m.group("key"): m.group("value") for m in _HEADER_VALUE_RE.finditer(text)}
    if "PARTICLE_SCALING" not in header or "REQUESTED_HISTORIES" not in header:
        return None

    try:
        particle_scaling = float(header["PARTICLE_SCALING"])
        requested = int(float(header["REQUESTED_HISTORIES"]))
        total = float(header["TOTAL_NUMBER_OF_PARTICLES"]) if "TOTAL_NUMBER_OF_PARTICLES" in header else None
    except ValueError:
        return None

    # TOPAS runs SIMULATED_HISTORIES protons, not `requested`: the spot weights are integers.
    # Inputs from dicomexport < 2.0 lack the key; there it is sum(spotWeight).
    simulated = 0
    try:
        if "SIMULATED_HISTORIES" in header:
            simulated = int(float(header["SIMULATED_HISTORIES"]))
        elif (match := _SPOT_WEIGHT_RE.search(text)):
            simulated = sum(int(v) for v in match.group("values").split())
        runs = int(float(header.get("RUNS", 0)))
        events_per_run = int(float(header.get("EVENTS_PER_RUN", 0)))
        spots = int(float(header.get("SPOTS", 0)))
    except ValueError:
        return None
    mode = _SPOT_MODE_RE.search(text)

    return PlanScaling(
        particle_scaling=particle_scaling,
        requested_histories=requested,
        simulated_histories=simulated,
        total_particles=total,
        spot_mode=mode.group("mode") if mode else "timefeature",
        runs=runs,
        events_per_run=events_per_run,
        spots=spots,
    )


# ---------------------------------------------------------------------------
# Scorer CSV
# ---------------------------------------------------------------------------

def parse_scorer_csv(path: str | Path) -> ScorerResult:
    """Parse one TOPAS scorer CSV.

    Raises :class:`ResultsError` on anything unrecognisable; callers turn that into a flashed
    warning rather than a 500.
    """
    path = Path(path)
    try:
        lines = read_text_lenient(path).splitlines()
    except OSError as e:
        raise ResultsError(f"{path.name}: cannot read ({e})") from e

    scorer = quantity = unit = structure = component = parameter_file = topas_version = particle = ""
    columns: List[str] = []
    data: List[str] = []

    for line in lines:
        if not line.startswith("#"):
            if line.strip():
                data.append(line)
            continue
        if (m := _SCORER_RE.match(line)):
            scorer = m.group("name")
        elif (m := _STRUCTURE_RE.match(line)):
            structure = m.group("name")
        elif (m := _COMPONENT_RE.match(line)):
            component = m.group("name")
        elif (m := _PARTICLE_RE.match(line)):
            particle = m.group("name")
        elif (m := _PARAMETER_FILE_RE.match(line)):
            parameter_file = m.group("name")
        elif (m := _VERSION_RE.match(line)):
            topas_version = m.group("version")
        elif (m := _QUANTITY_RE.match(line)):
            # The quantity line is the last comment before the data.  Other `# Filtered by:`
            # lines never match, because they have no `( unit )`.
            quantity = m.group("quantity")
            unit = m.group("unit")
            columns = m.group("columns").split()

    if not columns:
        raise ResultsError(f"{path.name}: no quantity/column header found")
    if not data:
        raise ResultsError(f"{path.name}: no data rows (job may still be running)")

    rows: List[Tuple[Tuple[int, ...], Dict[str, float]]] = []
    for line in data:
        cells = [c.strip() for c in line.split(",")]
        # A multi-bin scorer prepends its bin indices; a 1x1x1 scorer prepends nothing.
        n_index = len(cells) - len(columns)
        if n_index < 0:
            raise ResultsError(f"{path.name}: row has {len(cells)} values, expected at least {len(columns)}")
        try:
            index = tuple(int(c) for c in cells[:n_index])
            values = {name: float(cells[n_index + i]) for i, name in enumerate(columns)}
        except ValueError as e:
            raise ResultsError(f"{path.name}: unparseable row {line!r}") from e
        rows.append((index, values))

    # `IfOutputFileAlreadyExists = Increment` only appends `_1` when the un-suffixed file is
    # already there, so require that sibling before reading a trailing number as a run index.
    # Otherwise a structure legitimately named e.g. "PTV_2" would be mistaken for a re-run.
    run_index = None
    if (m := _INCREMENT_RE.match(path.stem)) and (path.with_name(m.group("stem") + path.suffix)).exists():
        run_index = int(m.group("index"))

    return ScorerResult(
        csv_name=path.name,
        scorer=scorer or path.stem,
        quantity=quantity,
        unit=unit,
        columns=columns,
        rows=rows,
        structure=structure,
        component=component,
        particle=particle,
        parameter_file=parameter_file,
        topas_version=topas_version,
        run_index=run_index,
    )


def _delivering_beam_numbers(ds) -> Optional[set[int]]:
    """BeamNumbers referenced by the first fraction group with a BeamMeterset.

    dicomexport skips beams that have no meterset in ``ReferencedBeamSequence``. These are
    typically setup beams, and including them would make PregDos show names for fields that
    dicomexport never wrote. None means the plan has no usable fraction-group beam list, so
    callers should fall back to all beams.
    """
    groups = getattr(ds, "FractionGroupSequence", None)
    if not groups:
        return None
    refs = getattr(groups[0], "ReferencedBeamSequence", None)
    if not refs:
        return None

    numbers: set[int] = set()
    for ref in refs:
        if not hasattr(ref, "BeamMeterset"):
            continue
        number = getattr(ref, "ReferencedBeamNumber", None)
        if number is not None:
            numbers.add(int(number))
    # A referenced-beam list that names no meterset at all selects nothing, and a filter that
    # selects nothing would blank every name on the results page.  Treat it as "no usable
    # list" instead: an unfiltered map keyed by BeamNumber is still correct, because callers
    # look up the fields dicomexport actually wrote and any extra entry is simply never read.
    return numbers or None


def beam_names(rtplan_path: Optional[str | Path]) -> Dict[int, str]:
    """Map delivered DICOM ``BeamNumber`` to ``BeamName``.

    Clinicians identify a field by its name ("RPO", "Field 2"), not just by a number.
    dicomexport >= 1.5.0 numbers its ``_field<NN>`` outputs by DICOM ``BeamNumber`` and
    skips beams that the first fraction group gives no ``BeamMeterset``. PregDos mirrors that
    selection so setup beams do not appear in the results map and per-field names line up with
    the generated TOPAS inputs.

    Proton plans are *RT Ion Plan* and use ``IonBeamSequence``; photon plans use
    ``BeamSequence`` -- the two are mutually exclusive, and dicomexport only ever reads
    ``IonBeamSequence``, so we take a single sequence (ion preferred) rather than merging
    both (which would let ordinals collide).  Returns an empty mapping when the plan is
    missing or unreadable, so a results page still renders with bare field numbers.
    """
    if rtplan_path is None:
        return {}
    try:
        import pydicom

        ds = pydicom.dcmread(str(rtplan_path), stop_before_pixels=True)
    except Exception:  # noqa: BLE001 - a bad RTPLAN must not break the results page
        return {}

    seq = getattr(ds, "IonBeamSequence", None) or getattr(ds, "BeamSequence", None) or []
    delivering = _delivering_beam_numbers(ds)
    names: Dict[int, str] = {}
    for beam in seq:
        number = getattr(beam, "BeamNumber", None)
        if number is None:
            continue
        number = int(number)
        if delivering is not None and number not in delivering:
            continue
        name = getattr(beam, "BeamName", None) or getattr(beam, "BeamDescription", None)
        if name:
            names[number] = str(name).strip()
    return names


def planned_fractions(rtplan_path: Optional[str | Path]) -> Optional[int]:
    """Number of planned fractions from an RTPLAN, or None when unavailable.

    RT Ion Plan and classic RT Plan both carry this in ``FractionGroupSequence``.  Most
    plans have exactly one fraction group; if a plan has several groups with the same
    fraction count, that count is still unambiguous.  Anything missing, corrupt, or
    inconsistent falls back to None so the results page can render per-fraction values.
    """
    if rtplan_path is None:
        return None
    try:
        import pydicom

        ds = pydicom.dcmread(str(rtplan_path), stop_before_pixels=True)
    except Exception:  # noqa: BLE001 - a bad RTPLAN must not break the results page
        return None

    counts = set()
    for group in getattr(ds, "FractionGroupSequence", []) or []:
        value = getattr(group, "NumberOfFractionsPlanned", None)
        if value is None:
            continue
        try:
            count = int(value)
        except (TypeError, ValueError):
            continue
        if count > 0:
            counts.add(count)
    if len(counts) == 1:
        return counts.pop()
    return None


# `<basename>_field<nn>.txt`: the basename is the setup page's "output basename", `topas` by
# default.  The scorer outputs are .csv, the logs .log and the pre-pass input names no field, so
# nothing else in a run directory matches.
_FIELD_INPUT_RE = re.compile(r"^(?P<base>.+)_field(?P<number>\d+)\.txt$")


def field_inputs(run_dir: str | Path) -> Dict[int, Path]:
    """The generated TOPAS input of each field of a run, by field number.

    Found by pattern, whatever the output basename: a fix that only looked for ``topas_`` was
    bypassed by a run named otherwise (Codex review of #132).
    """
    found: Dict[int, Path] = {}
    for path in sorted(Path(run_dir).glob("*_field*.txt")):
        if (m := _FIELD_INPUT_RE.match(path.name)):
            found.setdefault(int(m.group("number")), path)
    return found


#: The run's record of what it submitted (``executor.RUN_METADATA``).  Named here rather than
#: imported, as the executor imports this module.
RUN_METADATA = "run.json"


def recorded_fields(run_dir: str | Path) -> set:
    """The field numbers ``run.json`` says were submitted; empty before submission.

    The mask pre-pass is not a field.  An unreadable record reads as empty: the inputs on
    disk then still count (:func:`run_fields`).
    """
    try:
        raw = json.loads((Path(run_dir) / RUN_METADATA).read_text())
    except (OSError, ValueError):
        return set()
    entries = raw.get("fields") if isinstance(raw, dict) else None
    numbers = set()
    for entry in entries if isinstance(entries, list) else []:
        name = entry.get("topas_file") if isinstance(entry, dict) else None
        if isinstance(name, str) and (m := _FIELD_INPUT_RE.match(Path(name).name)):
            numbers.add(int(m.group("number")))
    return numbers


def run_fields(run_dir: str | Path) -> set:
    """The field numbers a run has: each generated input, and each field ``run.json`` records.

    The inputs and the record, not the results, say which fields there are, so a field with no
    result at all is still counted -- the same rule as
    :func:`pregdos.rtdose.missing_field_cubes`.  The record counts too (#166): a field whose
    input has gone since it was submitted is still a field of the run, and a total or a plan
    dose without it would describe itself as the whole course.
    """
    return set(field_inputs(run_dir)) | recorded_fields(run_dir)


def collect_results(run_dir: str | Path, finished: Optional[set] = None) -> Tuple[List[ScorerResult], List[str]]:
    """Parse every scorer CSV in a run directory.

    Returns the results (sorted for a stable table) and a list of warnings for files that
    could not be parsed.  Never raises: a broken CSV must not take the results page down.

    ``finished`` names the TOPAS inputs (``topas_field01.txt``) of the fields that have ended.
    A scorer of such a field still missing a batch will never be complete: it is left out, as
    while running, but now with a warning, since leaving it out silently would lose that field
    from the results without a trace.
    """
    run_dir = Path(run_dir)
    results: List[ScorerResult] = []
    warnings: List[str] = []

    batches: Dict[str, List[Tuple[int, Path]]] = {}
    repeated: set = set()
    for csv_path in sorted(run_dir.glob("*.csv")):
        # TOPAS creates each scorer's file when it sets the scorer up and only writes it at
        # the end of the session, so an empty CSV means "this field has not finished yet",
        # not "this file is broken".  Parsing it produced a "no quantity/column header found"
        # banner on every render of a running job (issue #67).  It also covers the case an
        # explicit check used to handle on its own: a base file left empty by
        # `IfOutputFileAlreadyExists = Increment`, whose data lives in `..._1.csv`.
        if csv_path.stat().st_size == 0:
            continue
        if (m := _REPEATED_BATCH_RE.match(csv_path.stem)):
            repeated.add(m.group("stem"))
            continue
        if (m := _BATCH_RE.match(csv_path.stem)):
            batches.setdefault(m.group("stem"), []).append((int(m.group("batch")), csv_path))
            continue
        try:
            results.append(parse_scorer_csv(csv_path))
        except ResultsError as e:
            warnings.append(str(e))

    # Batches written twice cannot be told apart from one run's: neither the old nor the new
    # set is known to be whole, and each `_<k>` file would otherwise read as a whole field.
    for stem in sorted(repeated):
        batches.pop(stem, None)
        warnings.append(
            f"{stem}: batch files were written more than once (..._Run_0000_1.csv), so the run "
            f"was submitted again without clearing its results; this scorer is left out. Use "
            f"Rerun, which clears them.")

    for stem, files in sorted(batches.items()):
        files.sort()
        try:
            parts = [parse_scorer_csv(path) for _, path in files]
        except ResultsError as e:
            warnings.append(str(e))
            continue
        # TOPAS writes each batch's file as that batch ends.  Until all of them are there the
        # field is still running, and a partial sum would look like a plausible, low dose --
        # so wait, as for an empty CSV above.
        layout = scaling_for(parts[0], run_dir)
        expected = layout.runs if layout is not None else 0
        present = [n for n, _ in files]
        if present != list(range(expected or len(files))):
            source = Path(parts[0].parameter_file or "").name
            if finished is not None and source in finished:
                missing = sorted(set(range(expected or len(files))) - set(present))
                warnings.append(
                    f"{stem}: {source} has ended, but batch(es) {', '.join(map(str, missing))} of "
                    f"{expected or '?'} wrote no result, so this scorer is left out for that field.")
            continue
        try:
            results.append(combine_batches(parts, f"{stem}_Run_*.csv"))
        except ResultsError as e:
            warnings.append(str(e))

    # Group by field first: a clinician reads the table one field at a time.
    results.sort(key=lambda r: (r.field_number or 0, r.structure, r.quantity, r.scorer, r.run_index or 0))
    return results, warnings


def combine_batches(parts: List[ScorerResult], name: str) -> ScorerResult:
    """One result for a scorer of a field run in batches: the ``Sum`` of every bin added up
    over the batches, and each batch's ``Sum`` for the uncertainty.

    TOPAS's per-batch ``Standard_Deviation`` is dropped: in sources mode it is taken over
    events and does not measure the noise (module docstring).
    """
    first = parts[0]
    bins = [index for index, _ in first.rows]
    for part in parts[1:]:
        if (part.scorer, part.quantity, part.unit, [index for index, _ in part.rows]) != (
                first.scorer, first.quantity, first.unit, bins):
            raise ResultsError(f"{name}: the batches do not describe the same scorer")

    def batch_sum(part: ScorerResult, k: int) -> float:
        value = part.rows[k][1].get(_SUM)
        return math.nan if value is None else value

    rows = [(index, {_SUM: sum(batch_sum(part, k) for part in parts)}) for k, index in enumerate(bins)]
    return ScorerResult(
        csv_name=name, scorer=first.scorer, quantity=first.quantity, unit=first.unit,
        columns=[_SUM], rows=rows, structure=first.structure, component=first.component,
        particle=first.particle, parameter_file=first.parameter_file,
        topas_version=first.topas_version,
        batch_sums=[batch_sum(part, 0) for part in parts] if first.is_single_bin else None,
    )


def scaling_for(result: ScorerResult, run_dir: str | Path) -> Optional[PlanScaling]:
    """Plan scaling for one result, from the TOPAS input its header names.

    The CSV records which parameter file produced it, so a run directory holding several
    fields scales each scorer by its own field's particle budget.
    """
    if not result.parameter_file:
        return None
    return parse_plan_scaling(Path(run_dir) / Path(result.parameter_file).name)


# ── Human-readable SI-prefixed display ────────────────────────────────────────────────
# Out-of-field doses span many orders of magnitude (Gy down to nGy). Engineering notation
# keeps the mantissa in [1, 1000) so a value reads as "3.8 mSv" or "163 µGy" instead of
# "0.0038 Sv". This is for the results view only; CSV export keeps full-precision base units.
_SI_PREFIXES: Tuple[Tuple[float, str], ...] = (
    (1e9, "G"), (1e6, "M"), (1e3, "k"), (1.0, ""),
    (1e-3, "m"), (1e-6, "µ"), (1e-9, "n"), (1e-12, "p"), (1e-15, "f"),
)


def _si_prefix(value: float) -> Tuple[float, str]:
    """Pick the SI ``(factor, prefix)`` that puts ``abs(value)`` in ``[1, 1000)``."""
    magnitude = abs(value)
    if magnitude == 0 or not math.isfinite(magnitude):
        return 1.0, ""
    for factor, prefix in _SI_PREFIXES:
        if magnitude >= factor:
            return factor, prefix
    return _SI_PREFIXES[-1]


def humanize_dose(value: Optional[float], sd: Optional[float], unit: str) -> Dict[str, Optional[str]]:
    """Format a dose and its 1σ uncertainty with a single shared SI prefix.

    Returns display strings ``{"value", "sd", "pct", "unit"}`` (``sd``/``pct`` are ``None``
    when no uncertainty is given). The prefix is chosen from ``value`` — falling back to
    ``sd`` when the value is zero — so the pair reads consistently:
    ``humanize_dose(0.008636, 0.00024, "Sv")`` → value "8.64", sd "0.24", unit "mSv".
    """
    if value is None:
        return {"value": None, "sd": None, "pct": None, "unit": unit}
    reference = value if value else (sd or 0.0)
    factor, prefix = _si_prefix(reference)
    display: Dict[str, Optional[str]] = {"unit": f"{prefix}{unit}", "value": f"{value / factor:.3g}"}
    if sd is None:
        display["sd"] = display["pct"] = None
    else:
        display["sd"] = f"{sd / factor:.3g}"
        display["pct"] = f"{100 * sd / value:.3g}" if value else None
    return display


def one_significant_digit(value: Optional[str]) -> Optional[str]:
    """Round a formatted numeric string to one significant digit for compact display."""
    if value is None:
        return None
    try:
        number = float(value)
    except ValueError:
        return value
    if number == 0 or not math.isfinite(number):
        return value
    magnitude = math.floor(math.log10(abs(number)))
    if magnitude >= 0:
        return f"{round(number, -magnitude):.0f}"
    decimals = -magnitude
    return f"{round(number, decimals):.{decimals}f}"
