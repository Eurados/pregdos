"""RTSTRUCT mask pre-pass and structure mass/volume metrics.

TOPAS structure-filtered 1x1x1 scorers filter the numerator, but their built-in
normalisation is not useful for absolute structure dose.  PregDos therefore runs a
cheap TOPAS pre-pass that writes a native-CT-grid mask for each scored RT structure,
then combines that mask with the CT Hounsfield units and the HU-to-material table
from the generated TOPAS input.

The pre-pass is one or more TOPAS runs (#175): ``structure_mask_prepass.txt`` holds what they
share, and each ``structure_mask_prepass_NN.txt`` includes it and adds the mask scorers of some
structures.  A full-CT scorer costs 16 bytes a voxel while it runs (master and worker copies
of a double each), and all of them were held at once in a single run: 35 structures of a
512x512x658 CT need about 90 GB.  A conversion writes one structure a run; at submission, or
when a local run starts, :func:`group_prepass` puts as many in a run as the memory allows.

The metrics are computed in the web request that first needs them, so they keep memory down
too: the CT is converted to densities a slice at a time and kept as ``float32``, and each
mask is a boolean read once from TOPAS's ``float64`` file, which is then replaced by a
bit-packed one (``structure_mask_<structure>.npz``).  About 6 bytes a voxel, where it was 50.

The mass comes from the CT numbers alone.  Where a material override (#126) lies inside a
scored structure, TOPAS uses the override's material there and the mass does not know it.
The pre-pass therefore also masks each overridden structure, and the metrics record how much
of every scored structure each override covers (``override_overlaps``), so the report can say
which masses are approximate.
"""

from __future__ import annotations

import json
import math
import re
import zipfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Iterator

import numpy as np
import pydicom

from . import ct_table, portable, provenance, results, topas_include
from .textio import read_text_exact, read_text_lenient, write_text_exact


MASK_PREPASS_FILE = "structure_mask_prepass.txt"
PREPASS_FILE = MASK_PREPASS_FILE
#: One TOPAS input per structure, each including :data:`PREPASS_FILE` (#175).
PREPASS_PART_PREFIX = "structure_mask_prepass_"
# Shared with the executor's sed command (POSIX ERE). Only the numbered filename
# is passed to the shell. Everything after the colon is the DICOM structure name.
PREPASS_PART_ENTRY = rf"^#   ({PREPASS_PART_PREFIX}[0-9]+[.]txt): "

#: The whole CT as one material: vacuum, the composition and density of ``G4_Galactic``.
#: Structure membership is geometry -- the RTSTRUCT contours against the CT voxels -- and does
#: not depend on materials; the masks come out identical to those made with the run's table.
#: What the table did cost is one material per distinct HU value (2809 for a head CT), each
#: with its physics tables: 3.7 GB and most of a minute per run, before any mask (#175).
#: TOPAS clamps every HU outside the table to its ends, so a one-value table covers any CT.
VACUUM_TABLE = """\
# The whole CT as ONE material, vacuum (G4_Galactic: hydrogen at 1e-25 g/cm3).  The masks
# depend only on geometry; the run's own HU table is in the field inputs (#175).
s:Ge/Patient/ImagingToMaterialConverter = "Schneider"
dv:Ge/Patient/DensityCorrection = 1 1.0 g/cm3
iv:Ge/Patient/SchneiderHounsfieldUnitSections = 2 -1000 -999
uv:Ge/Patient/SchneiderDensityOffset = 1 1e-25
uv:Ge/Patient/SchneiderDensityFactor = 1 0.
uv:Ge/Patient/SchneiderDensityFactorOffset = 1 0.
sv:Ge/Patient/SchneiderElements = 1 "Hydrogen"
iv:Ge/Patient/SchneiderHUToMaterialSections = 2 -1000 -999
uv:Ge/Patient/SchneiderMaterialsWeight1 = 1 1.0
iv:Gr/Color/PatientTissue1 = 3 63 63 63
"""
METRICS_FILE = "structure_metrics.json"
MEV_PER_G_TO_GY = 1.602176634e-10


class StructureMetricsError(Exception):
    """Structure metrics could not be generated from the pre-pass output."""


def _sanitize_name(name: str) -> str:
    result = re.sub(r"[^A-Za-z0-9]", "_", name).strip("_")
    return result or "unknown"


def parameter_value(text: str, parameter: str) -> str | None:
    """The raw right-hand side of a TOPAS parameter line, with or without its type prefix.

    Public because :mod:`pregdos.executor` reads ``includeFile`` out of the same generated
    files to record which conversion table produced a run (#108); one parser for that line,
    not two.
    """
    pattern = re.compile(rf"^\s*\w+:{re.escape(parameter)}\s*=\s*(?P<value>.+?)\s*$", re.MULTILINE)
    match = pattern.search(text)
    if not match:
        pattern = re.compile(rf"^\s*{re.escape(parameter)}\s*=\s*(?P<value>.+?)\s*$", re.MULTILINE)
        match = pattern.search(text)
    return match.group("value").strip() if match else None


def quoted_or_raw(value: str) -> str:
    """Unwrap a TOPAS value that may be quoted, else take its first whitespace-run token.

    Deliberately not ``shlex.split``: TOPAS paths are not shell words, and on Windows the
    generated ``..\\HUtoMaterial.txt`` would have its separator eaten as an escape.
    """
    value = value.strip()
    if value.startswith('"'):
        # End at the closing quote, not at the end of the line: a quoted path may be
        # followed by a trailing `# comment`, and it may legitimately contain spaces.
        closing = value.find('"', 1)
        if closing > 0:
            return value[1:closing]
    # Unquoted, so the path cannot contain spaces -- and the first token drops any comment.
    return value.split()[0] if value.split() else ""


def _copy_parameters(source: str, names: Iterable[str]) -> list[str]:
    out: list[str] = []
    for line in source.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        for name in names:
            if re.match(rf"^(?:\w+:)?{re.escape(name)}\s*=", stripped):
                out.append(line)
                break
    return out


def _unique_safe_names(names: Iterable[str]) -> dict[str, str]:
    """A file- and parameter-safe name for each structure, distinct across all of them.

    Sanitising alone maps "Femoral Head" and "Femoral-Head" to the same name, and TOPAS stops
    on the scorer then defined twice (Codex review of #132).  A clash gets a counter; the
    pre-pass file records which mask belongs to which structure (:func:`_prepass_structures`).
    """
    out: dict[str, str] = {}
    taken: set[str] = set()
    for name in names:
        safe = base = _sanitize_name(name)
        counter = 2
        while safe.lower() in taken:          # case-insensitive file systems, too
            safe = f"{base}_{counter}"
            counter += 1
        taken.add(safe.lower())
        out[name] = safe
    return out


def prepass_part_name(index: int, count: int) -> str:
    """``structure_mask_prepass_NN.txt``: zero-padded, so a plain sort is the run order."""
    return f"{PREPASS_PART_PREFIX}{index:0{max(2, len(str(count)))}d}.txt"


def _part_entries(names: list[str], per_run: int) -> list[tuple[str, str]]:
    """``(input, structure)`` for every structure, ``per_run`` structures to an input."""
    runs = max(1, math.ceil(len(names) / max(1, per_run)))
    return [(prepass_part_name(i // max(1, per_run) + 1, runs), name) for i, name in enumerate(names)]


def _write_parts(run_dir: Path, names: list[str], entries: list[tuple[str, str]]) -> None:
    """Write each numbered input: the shared file, then the mask scorers of its structures.

    ``names`` is every structure in the order the safe names were made from, so a regrouping
    keeps each mask's file name."""
    for stale in prepass_parts(run_dir):
        stale.unlink()
    safe_names = _unique_safe_names(names)
    grouped: dict[str, list[str]] = {}
    for part, structure in entries:
        grouped.setdefault(part, []).append(structure)
    for part, structures in grouped.items():
        lines = [f"# PregDos RTSTRUCT mask pre-pass for {', '.join(structures)}",
                 f"includeFile = {PREPASS_FILE}"]
        for structure in structures:
            safe = safe_names[structure]
            scorer = f"PregDosMask_{safe}"
            lines += [
                "",
                f's:Sc/{scorer}/Quantity = "StepCount"',
                f's:Sc/{scorer}/Component = "Patient"',
                f'b:Sc/{scorer}/SetBinToMinusOneIfNotInRTStructure = "True"',
                f'sv:Sc/{scorer}/OnlyIncludeIfInRTStructure = 1 "{structure}"',
                f's:Sc/{scorer}/OutputType = "binary"',
                f's:Sc/{scorer}/OutputFile = "structure_mask_{safe}"',
                f's:Sc/{scorer}/IfOutputFileAlreadyExists = "Overwrite"',
                f'sv:Sc/{scorer}/Report = 1 "Sum"',
            ]
        write_text_exact(run_dir / part, "\n".join(lines) + "\n")


def group_prepass(run_dir: str | Path, per_run: int) -> int | None:
    """Regroup a run's pre-pass to ``per_run`` structures a TOPAS run; the number of runs.

    Done at submission, or when a local run starts, once it is known how much memory a run
    may take (:func:`pregdos.executor._fit_to_memory`).  None for a run made before #175,
    whose single input holds every scorer and is left as it is.
    """
    run_dir = Path(run_dir)
    shared = run_dir / PREPASS_FILE
    text = read_text_exact(shared)
    listed = re.findall(PREPASS_PART_ENTRY + r"(.*?)\r?$", text, re.MULTILINE)
    if not listed:
        return None
    names = list(dict.fromkeys(structure for _, structure in listed))
    entries = _part_entries(names, per_run)
    runs = len({part for part, _ in entries})
    if entries == listed and all((run_dir / part).is_file() for part, _ in entries):
        return runs
    header = iter(f"#   {part}: {structure}" for part, structure in entries)
    text = re.sub(PREPASS_PART_ENTRY + r".*?(?=\r?$)", lambda _m: next(header), text, flags=re.MULTILINE)
    write_text_exact(shared, text)
    _write_parts(run_dir, names, entries)
    return runs


def prepass_parts(run_dir: str | Path) -> list[Path]:
    """The per-structure pre-pass inputs of a run, in run order; empty for a run made before
    #175, whose single pre-pass input holds every scorer itself."""
    return sorted(p for p in Path(run_dir).glob(f"{PREPASS_PART_PREFIX}*.txt")
                  if p.stem.removeprefix(PREPASS_PART_PREFIX).isdigit())


def write_prepass_input(run_dir: str | Path, reference_topas: str | Path, structures: Iterable[str],
                        overridden: Iterable[str] = ()) -> str | None:
    """Write the TOPAS structure mask pre-pass: the shared input and one input per structure.

    Returns the shared input's filename when at least one structure was requested, otherwise
    None.  ``overridden`` structures are masked too, but only alongside scored ones: their
    masks serve only to find where an override lies inside a scored structure.
    """
    scored = {s for s in structures if s}
    if not scored:
        return None
    names = sorted(scored | {s for s in overridden if s})

    run_dir = Path(run_dir)
    # Parameters are copied from the field's own text, so the pre-pass voxelises the same
    # DICOM with the same geometry.  The pasted files -- the material table above all, and
    # materials for overrides or free TOPAS code -- are left out: the table is replaced by
    # VACUUM_TABLE, and free code could add sources or scorers to a pass that must stay cheap.
    own = topas_include.without_inline_includes(read_text_lenient(reference_topas))
    parameters = [
        "Rt/Plan/IsoCenterX",
        "Rt/Plan/IsoCenterY",
        "Rt/Plan/IsoCenterZ",
        "Ge/Patient/DicomOriginX",
        "Ge/Patient/DicomOriginY",
        "Ge/Patient/DicomOriginZ",
        "Ge/Patient/IgnoreInconsistentFrameOfReferenceUID",
        "Ge/World/Type",
        "Ge/World/Material",
        "Ge/World/HLX",
        "Ge/World/HLY",
        "Ge/World/HLZ",
        "Ge/World/Invisible",
        "Ge/Patient/Parent",
        "Ge/Patient/Type",
        "Ge/Patient/DicomDirectory",
        "Ge/Patient/DicomModalityTags",
        "Ge/Patient/CloneRTDoseGridFrom",
        "Ge/Patient/TransX",
        "Ge/Patient/TransY",
        "Ge/Patient/TransZ",
        "Ge/Patient/RotX",
        "Ge/Patient/RotY",
        "Ge/Patient/RotZ",
        "Ge/Patient/Color",
    ]

    # One structure a run until it is known how much memory a run may take (group_prepass).
    entries = _part_entries(names, 1)
    lines = [
        "# PregDos RTSTRUCT mask pre-pass: what every structure's run shares.  Not run on its",
        "# own: each structure_mask_prepass_NN.txt includes it and adds the mask scorers of the",
        "# structures listed against it (#175).",
        f"# Generated from {Path(reference_topas).name}",
        *(f"#   {part}: {structure}" for part, structure in entries),
        "",
        VACUUM_TABLE,
        *_copy_parameters(own, parameters),
        "",
        'i:Ts/NumberOfThreads = 1',
        'b:Ts/DumpParameters = "False"',
        'b:Ts/PauseBeforeQuit = "False"',
        "",
        's:Ge/PregDosMaskSourcePosition/Parent = "World"',
        's:Ge/PregDosMaskSourcePosition/Type = "Group"',
        "d:Ge/PregDosMaskSourcePosition/TransZ = -900 mm",
        "",
        's:So/PregDosMaskDummy/Type = "Beam"',
        's:So/PregDosMaskDummy/Component = "PregDosMaskSourcePosition"',
        's:So/PregDosMaskDummy/BeamParticle = "gamma"',
        "d:So/PregDosMaskDummy/BeamEnergy = 1 MeV",
        "u:So/PregDosMaskDummy/BeamEnergySpread = 0",
        's:So/PregDosMaskDummy/BeamPositionDistribution = "Flat"',
        's:So/PregDosMaskDummy/BeamPositionCutoffShape = "Rectangle"',
        "d:So/PregDosMaskDummy/BeamPositionCutoffX = 1 mm",
        "d:So/PregDosMaskDummy/BeamPositionCutoffY = 1 mm",
        's:So/PregDosMaskDummy/BeamAngularDistribution = "None"',
        "i:So/PregDosMaskDummy/NumberOfHistoriesInRun = 1",
    ]
    write_text_exact(run_dir / PREPASS_FILE, "\n".join(lines).rstrip() + "\n")
    # Rewriting a conversion drops the inputs of structures no longer wanted.
    _write_parts(run_dir, names, entries)
    return PREPASS_FILE


def write_mask_prepass(reference_topas: str | Path, structures: Iterable[str],
                       overridden: Iterable[str] = ()) -> str | None:
    """Compatibility wrapper used by the web route.

    ``reference_topas`` is one generated field input inside the run directory.  The pre-pass
    lands next to it and reuses its DICOM geometry.
    """
    reference = Path(reference_topas)
    return write_prepass_input(reference.parent, reference, structures, overridden)


def _run_overrides(run_dir: Path) -> list[tuple[str, str]]:
    """``(structure, material)`` of the run's overrides, from a generated field input's header.

    Every field of a run has the same overrides; dicomexport records each as
    ``# MATERIAL_OVERRIDE: ROI=MATERIAL``.
    """
    for path in results.field_inputs(run_dir).values():
        if (record := provenance.of_field(path)) is not None:
            pairs = (o.rsplit("=", 1) for o in record.material_overrides if "=" in o)
            return [(roi.strip(), material.strip()) for roi, material in pairs]
    return []


@dataclass(slots=True)
class CTSeries:
    """The CT slices in patient order, their pixels not yet read."""

    paths: list[Path]
    shape: tuple[int, int, int]
    voxel_volume_cm3: float

    def hu_slices(self) -> Iterator[np.ndarray]:
        """Each slice's CT numbers, read one file at a time."""
        for path in self.paths:
            ds = pydicom.dcmread(path)
            slope = float(getattr(ds, "RescaleSlope", 1.0))
            intercept = float(getattr(ds, "RescaleIntercept", 0.0))
            hu = ds.pixel_array.astype(np.float64) * slope + intercept
            if hu.shape != self.shape[1:]:
                raise StructureMetricsError(
                    f"CT slice {path.name} is {hu.shape[0]}x{hu.shape[1]}, "
                    f"the others {self.shape[1]}x{self.shape[2]}")
            yield hu


@dataclass(slots=True)
class CTData:
    densities: np.ndarray
    """Mass density in g/cm³ per CT voxel, ``float32``, indexed (slice, row, column)."""
    voxel_volume_cm3: float
    dicom_directory: Path


def _ct_series(dicom_dir: Path) -> CTSeries:
    """The CT slices of ``dicom_dir``, sorted along the slice normal, from their headers."""
    slices = []
    # Intake and TOPAS select slices by modality, including .DCM and extensionless
    # files. Counting only some slices also undersizes the field and pre-pass budgets.
    for path in sorted(dicom_dir.glob("*")):
        if not path.is_file():
            continue
        try:
            ds = pydicom.dcmread(path, stop_before_pixels=True)
        except Exception:
            continue
        if getattr(ds, "Modality", None) == "CT":
            slices.append((path, ds))
    if not slices:
        raise StructureMetricsError(f"no CT slices found in {dicom_dir}")

    first = slices[0][1]
    row_dir = np.asarray(first.ImageOrientationPatient[:3], dtype=float)
    col_dir = np.asarray(first.ImageOrientationPatient[3:], dtype=float)
    normal = np.cross(row_dir, col_dir)

    def position(ds) -> float:
        return float(np.dot(np.asarray(ds.ImagePositionPatient, dtype=float), normal))

    slices.sort(key=lambda item: position(item[1]))
    positions = [position(ds) for _, ds in slices]
    if len(positions) > 1:
        slice_spacing = float(np.median(np.diff(positions)))
    else:
        slice_spacing = float(getattr(first, "SliceThickness", 1.0))
    row_spacing = float(first.PixelSpacing[0])
    col_spacing = float(first.PixelSpacing[1])
    return CTSeries(
        paths=[path for path, _ in slices],
        shape=(len(slices), int(first.Rows), int(first.Columns)),
        voxel_volume_cm3=abs(row_spacing * col_spacing * slice_spacing) / 1000.0,
    )


def _load_ct(dicom_dir: Path, table: ct_table.SchneiderTable) -> CTData:
    """The CT as mass densities, converted a slice at a time.

    Only the densities are kept, as ``float32``: 4 bytes a voxel, where holding the CT
    numbers and the lookup's temporaries for the whole volume took about 50 (#175).
    """
    series = _ct_series(dicom_dir)
    densities = np.empty(series.shape, dtype=np.float32)
    for index, hu in enumerate(series.hu_slices()):
        densities[index] = table.density(hu)
    return CTData(densities=densities, voxel_volume_cm3=series.voxel_volume_cm3,
                  dicom_directory=dicom_dir)


def _schneider_table(material_table: topas_include.InlineInclude | Path) -> ct_table.SchneiderTable:
    """The table pasted into a field input or, for a run converted by dicomexport 1.x, the
    file its ``includeFile`` names, checked.

    The table is checked as TOPAS would read it (:mod:`pregdos.ct_table`, #131): the correction
    vector starts at the table's own ``MinImagingValue``, not at a guess.  A table TOPAS would
    read out of bounds gives no mass at all rather than one that disagrees with the run.
    """
    if isinstance(material_table, topas_include.InlineInclude):
        text = material_table.content
        name = material_table.path
    else:
        text = read_text_lenient(material_table)
        name = str(material_table)
    try:
        return ct_table.parse(text)
    except ct_table.TableError as e:
        raise StructureMetricsError(f"CT-number-to-material table {name}: {e}") from e


def _resolve_topas_path(run_dir: Path, value: str | None) -> Path:
    if not value:
        raise StructureMetricsError("required path parameter is missing")
    path = Path(quoted_or_raw(value))
    return path if path.is_absolute() else (run_dir / path).resolve()


def _prepass_structures(run_dir: Path) -> list[tuple[str, str]]:
    """``(structure, safe name)`` of every mask the pre-pass writes, in run order.

    The scorers are in the per-structure parts (#175), or, for a run made before them, in the
    single pre-pass input itself.
    """
    prepass = run_dir / PREPASS_FILE
    if not prepass.is_file():
        return []
    text = read_text_lenient(prepass)
    parts = re.findall(PREPASS_PART_ENTRY + r"(.*)$", text, re.MULTILINE)
    if not parts:
        scorers = _mask_scorers(text, legacy=True)
        if not scorers:
            raise StructureMetricsError(f"no mask scorers or parts in {PREPASS_FILE}")
        return scorers

    # A missing override part would silently suppress the overlap warning. Check the
    # original list even when the job finished successfully and metrics were cached.
    listed: dict[str, list[str]] = {}
    for filename, structure in parts:
        listed.setdefault(filename, []).append(structure)
    found = []
    for filename, structures in listed.items():
        named = ", ".join(structures)
        try:
            scorers = _mask_scorers(read_text_lenient(run_dir / filename))
        except OSError as exc:
            raise StructureMetricsError(f"missing or unreadable pre-pass input {filename} for {named}") from exc
        if sorted(name for name, _ in scorers) != sorted(structures):
            raise StructureMetricsError(f"expected the mask scorers of {named} in {filename}")
        safe = dict(scorers)
        found.extend((structure, safe[structure]) for structure in structures)
    return found


def _mask_scorers(text: str, *, legacy: bool = False) -> list[tuple[str, str]]:
    """Read each mask scorer's structure and output name from a TOPAS input."""
    scorers: dict[str, dict[str, str]] = {}
    pattern = re.compile(
        r'^\s*\w+:Sc/(?P<scorer>[^/]+)/(?P<param>OnlyIncludeIfInRTStructure|OutputFile)\s*=\s*(?P<value>.+?)\s*$',
        re.MULTILINE,
    )
    for match in pattern.finditer(text):
        scorer = match.group("scorer")
        param = match.group("param")
        value = match.group("value")
        entry = scorers.setdefault(scorer, {})
        if param == "OnlyIncludeIfInRTStructure":
            name_match = re.search(r'\d+\s*"(?P<name>[^"]+)"', value)
            if name_match:
                entry["name"] = name_match.group("name")
        elif param == "OutputFile":
            output = quoted_or_raw(value)
            if output.startswith("structure_mask_"):
                entry["safe"] = output.removeprefix("structure_mask_")

    found = [
        (entry["name"], entry["safe"])
        for entry in scorers.values()
        if "name" in entry and "safe" in entry
    ]
    if found or not legacy:
        return found
    for match in re.finditer(r'OnlyIncludeIfInRTStructure\s*=\s*\d+\s*"(?P<name>[^"]+)"', text):
        name = match.group("name")
        found.append((name, _sanitize_name(name)))
    return found


def _run_material_table(run_dir: Path, prepass_text: str):
    """``(pasted, table)``: the HU-to-material table the run's fields use, for densities.

    Read from a field input, since the pre-pass carries a vacuum table of its own (#175).  A
    run made before that has no other table in its pre-pass than the fields', so the pre-pass
    is the fallback when no field input is left to read.  ``pasted`` is the table pasted by
    dicomexport >= 2.0, else None and ``table`` is the file dicomexport 1.x's ``includeFile``
    names.
    """
    fields = results.field_inputs(run_dir)
    sources = [read_text_lenient(fields[min(fields)])] if fields else []
    for text in [*sources, prepass_text]:
        if (pasted := topas_include.material_table(text)) is not None:
            return pasted, pasted
        if (value := parameter_value(text, "includeFile")) and value.strip() != PREPASS_FILE:
            return None, _resolve_topas_path(run_dir, value)
    raise StructureMetricsError("no CT-number-to-material table in the run's field inputs")


def compute_metrics(run_dir: str | Path) -> dict:
    """Compute and write ``structure_metrics.json`` from the pre-pass masks."""
    run_dir = Path(run_dir)
    prepass = run_dir / PREPASS_FILE
    if not prepass.is_file():
        raise StructureMetricsError(f"{PREPASS_FILE} not found")
    text = read_text_lenient(prepass)
    structures = _prepass_structures(run_dir)
    _require_masks(run_dir, structures)
    dicom_dir = _resolve_topas_path(run_dir, parameter_value(text, "Ge/Patient/DicomDirectory"))
    pasted, material_table = _run_material_table(run_dir, text)
    ct = _load_ct(dicom_dir, _schneider_table(material_table))
    densities = ct.densities

    patient_voxels = int(densities.size)
    patient_volume = patient_voxels * ct.voxel_volume_cm3
    patient_mass = float(densities.sum(dtype=np.float64) * ct.voxel_volume_cm3)

    payload = {
        "source": "TOPAS SetBinToMinusOneIfNotInRTStructure pre-pass",
        "prepass_file": PREPASS_FILE,
        "dicom_directory": str(dicom_dir),
        "material_table": pasted.path if pasted else str(material_table),
        "material_table_sha256": pasted.sha256 if pasted else "",
        "ct_shape_zyx": list(densities.shape),
        "voxel_volume_cm3": ct.voxel_volume_cm3,
        "patient": {
            "voxel_count": patient_voxels,
            "volume_cm3": patient_volume,
            "mass_g": patient_mass,
            "average_density_g_cm3": patient_mass / patient_volume if patient_volume else math.nan,
        },
        "structures": {},
    }

    # Where overrides overlap, TOPAS uses the first one given, which is the header's order.  So
    # each override's mask is reduced to the voxels it actually decides: an enclosing water
    # override listed after a steel implant does not claim the implant's voxels (Codex review
    # of #132).  The masks are kept for the whole loop, as booleans (one byte a voxel).
    masked = dict(structures)
    override_masks = []
    claimed = None
    for roi, material in _run_overrides(run_dir):
        if roi not in masked:
            raise StructureMetricsError(f"no pre-pass mask listed for material override {roi}")
        mask = _read_mask(run_dir, masked[roi], densities.shape)
        override_masks.append((roi, material, mask if claimed is None else mask & ~claimed))
        claimed = mask.copy() if claimed is None else claimed | mask

    for structure, safe in structures:
        mask = _read_mask(run_dir, safe, densities.shape)
        voxels = int(np.count_nonzero(mask))
        volume = voxels * ct.voxel_volume_cm3
        # where= sums in place: indexing with the mask would copy the structure's densities.
        mass = float(np.sum(densities, where=mask, dtype=np.float64) * ct.voxel_volume_cm3) if voxels else 0.0
        payload["structures"][structure] = {
            "mask_file": mask_file(safe),
            "voxel_count": voxels,
            "volume_cm3": volume,
            "mass_g": mass,
            "average_density_g_cm3": mass / volume if volume else math.nan,
            "patient_to_structure_mass_ratio": patient_mass / mass if mass else math.nan,
            "patient_to_structure_volume_ratio": patient_volume / volume if volume else math.nan,
            "override_overlaps": _override_overlaps(mask, override_masks, ct.voxel_volume_cm3),
        }

    _write_metrics(run_dir, payload)
    return payload


def mask_file(safe: str) -> str:
    """The structure mask as PregDos keeps it: one bit a CT voxel (#175)."""
    return f"structure_mask_{safe}.npz"


def _topas_mask_file(safe: str) -> str:
    """The mask as the pre-pass writes it: one ``float64`` a CT voxel, -1 outside."""
    return f"structure_mask_{safe}.bin"


def _require_masks(run_dir: Path, structures: list[tuple[str, str]]) -> None:
    """Fail before loading the CT if any expected mask is absent or empty."""
    missing = []
    for name, safe in structures:
        # Compaction publishes the .npz before removing the .bin. Check in this
        # order so a cache check concurrent with compaction sees at least one.
        for filename in (_topas_mask_file(safe), mask_file(safe)):
            try:
                if (run_dir / filename).stat().st_size:
                    break
            except FileNotFoundError:
                continue
        else:
            missing.append(f"{name} ({_topas_mask_file(safe)})")
    if missing:
        raise StructureMetricsError("missing or empty masks for " + ", ".join(missing)
                                    + ". Re-run the structure mask pre-pass to restore them.")


def _read_mask(run_dir: Path, safe: str, shape: tuple[int, ...]) -> np.ndarray:
    """Read one required mask. A missing override would hide its overlap warnings.

    The first read compacts TOPAS's file: a structure's membership is one bit a voxel, and
    TOPAS writes it as a ``float64``, 1.4 GB for a 512x512x658 CT.  The compact file is
    written whole before TOPAS's is removed, so a crash in between leaves one of the two to
    read, never neither -- deleting the masks outright once lost a structure's metrics.
    """
    compact = run_dir / mask_file(safe)
    topas = run_dir / _topas_mask_file(safe)
    if compact.is_file():
        mask = _load_compact_mask(compact, shape)
    elif topas.is_file() and topas.stat().st_size:
        mask = _mask_from_topas(topas, shape)
        _save_compact_mask(compact, mask)
    else:
        raise StructureMetricsError(f"missing or empty mask {topas.name} and no {compact.name}. "
                                    "Re-run the structure mask pre-pass.")
    topas.unlink(missing_ok=True)
    topas.with_suffix(".binheader").unlink(missing_ok=True)
    return mask


#: ``float64`` values read at a time when compacting a TOPAS mask: 64 MiB.
_TOPAS_MASK_CHUNK = 1 << 23


def _mask_from_topas(path: Path, shape: tuple[int, ...]) -> np.ndarray:
    """Membership from the sign of each TOPAS bin, read in chunks rather than whole."""
    count = math.prod(shape)
    size = path.stat().st_size
    if size != 8 * count:
        raise StructureMetricsError(f"{path.name} has {size // 8} bins, expected {count}")
    mask = np.empty(count, dtype=bool)
    with path.open("rb") as stream:
        for start in range(0, count, _TOPAS_MASK_CHUNK):
            expected = min(_TOPAS_MASK_CHUNK, count - start)
            values = np.fromfile(stream, dtype="<f8", count=expected)
            if values.size != expected:
                raise StructureMetricsError(f"{path.name} ended early at bin {start + values.size}, expected {count}")
            np.greater_equal(values, 0, out=mask[start:start + expected])
    return mask.reshape(shape)


def _save_compact_mask(path: Path, mask: np.ndarray) -> None:
    """Write ``bits`` (``np.packbits`` of the C-ordered mask) and ``shape``, atomically."""
    tmp = path.with_name(path.stem + ".tmp.npz")
    with tmp.open("wb") as stream:
        np.savez_compressed(stream, bits=np.packbits(mask, axis=None),
                            shape=np.asarray(mask.shape, dtype=np.int64))
    tmp.replace(path)


def _load_compact_mask(path: Path, shape: tuple[int, ...]) -> np.ndarray:
    count = math.prod(shape)
    try:
        with np.load(path) as stored:
            stored_shape = tuple(int(n) for n in stored["shape"])
            bits = stored["bits"]
    except (OSError, ValueError, KeyError, zipfile.BadZipFile) as e:
        raise StructureMetricsError(f"{path.name} is unreadable: {e}") from e
    if stored_shape != tuple(shape) or bits.size != (count + 7) // 8:
        raise StructureMetricsError(f"{path.name} is a {stored_shape} mask, the CT is {tuple(shape)}")
    return np.unpackbits(bits, count=count).view(bool).reshape(shape)


def _override_overlaps(mask: np.ndarray, override_masks, voxel_volume_cm3: float) -> list[dict]:
    """How much of a structure each override covers, for those that cover any of it."""
    overlaps = []
    for roi, material, override in override_masks:
        voxels = int(np.count_nonzero(mask & override))
        if voxels:
            overlaps.append({"override": roi, "material": material, "voxel_count": voxels,
                             "volume_cm3": voxels * voxel_volume_cm3})
    return overlaps


def _write_metrics(run_dir: Path, payload: dict) -> None:
    """Write ``structure_metrics.json`` atomically.

    Two page renders can reach :func:`compute_metrics` at once -- the run page refreshes every
    few seconds -- and a half-written file that :func:`load_metrics` then fails to parse would
    read as "no metrics at all".  A rename is atomic, so a reader sees either the previous file
    or the whole new one, never a fragment.
    """
    target = run_dir / METRICS_FILE
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")
    tmp.replace(target)


def load_metrics(run_dir: str | Path) -> dict | None:
    path = Path(run_dir) / METRICS_FILE
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return None


def _usable_cache(run_dir: Path) -> tuple[dict, list[str]] | None:
    """A cached result good enough to serve, or None when it should be recomputed.

    A partial cache may lack an override and its overlap warnings. Rebuild it only
    with all the masks present. Complete metrics remain usable after archival.
    """
    metrics = load_metrics(run_dir)
    if not metrics:
        return None
    structures = _prepass_structures(run_dir)
    have = metrics.get("structures") or {}
    if all(name in have for name, _ in structures):
        return metrics, []
    _require_masks(run_dir, structures)
    return None


@contextmanager
def metrics_lock(run_dir: Path) -> Iterator[None]:
    """Serialize compaction with other computations and the archive's file listing."""
    # The pre-pass input stays in place. Windows locking requires write access.
    with (run_dir / PREPASS_FILE).open("r+") as lock, portable.exclusive_lock(lock):
        yield


def ensure_metrics(run_dir: str | Path) -> tuple[dict | None, list[str]]:
    """Return cached metrics, or compute them if the pre-pass has completed."""
    run_dir = Path(run_dir)
    try:
        if cached := _usable_cache(run_dir):
            return cached
    except OSError:
        return None, [f"{PREPASS_FILE} is unreadable"]
    except StructureMetricsError as exc:
        return None, [str(exc)]
    prepass_exit = run_dir / "structure_mask_prepass.exit_code"
    if not prepass_exit.is_file():
        return None, []
    try:
        code = int(prepass_exit.read_text().strip())
    except (OSError, ValueError):
        return None, ["structure mask pre-pass exit code is unreadable"]
    if code != 0:
        return None, ["structure mask pre-pass failed; absolute structure normalisation is unavailable"]

    # One computation at a time per run.  The run page refreshes every few seconds, so two
    # renders routinely arrive together; without this both do the whole job, and the slower
    # one overwrites the faster one's complete result with a partial one -- built by reading
    # masks the winner had already discarded.  That is exactly how one structure's metrics
    # went missing while the other survived.
    try:
        with metrics_lock(run_dir):
            if cached := _usable_cache(run_dir):   # the winner may have just written it
                return cached
            return compute_metrics(run_dir), []
    except OSError:
        return None, [f"{PREPASS_FILE} is unreadable"]
    except StructureMetricsError as exc:
        return None, [str(exc)]


def structure_metric(metrics: dict | None, structure: str) -> dict | None:
    """Return the cached metric record for one structure, if available."""
    if not metrics or not structure:
        return None
    structures = metrics.get("structures")
    if not isinstance(structures, dict):
        return None
    value = structures.get(structure)
    return value if isinstance(value, dict) else None


def energy_deposit_to_gy(
    metrics: dict | None,
    structure: str,
    unit: str,
    total: float | None,
    sd: float | None,
) -> tuple[float | None, float | None] | None:
    """Convert scaled TOPAS EnergyDeposit to absorbed dose in Gy using structure mass."""
    if total is None or unit.strip().lower() != "mev":
        return None
    metric = structure_metric(metrics, structure)
    if not metric:
        return None
    try:
        mass_g = float(metric["mass_g"])
    except (KeyError, TypeError, ValueError):
        return None
    if mass_g <= 0:
        return None
    factor = MEV_PER_G_TO_GY / mass_g
    return total * factor, None if sd is None else sd * factor


def fluence_volume_correction_factor(metrics: dict | None, structure: str) -> float | None:
    """Correction for structure-filtered fluence scorers attached to the whole patient."""
    metric = structure_metric(metrics, structure)
    if not metric or not metrics:
        return None
    try:
        patient_volume = float(metrics["patient"]["volume_cm3"])
        structure_volume = float(metric["volume_cm3"])
    except (KeyError, TypeError, ValueError):
        return None
    if patient_volume <= 0 or structure_volume <= 0:
        return None
    return patient_volume / structure_volume


# NOTE: a "mass_correction_factor" (M_patient / M_structure) was intentionally removed.
# A single-bin structure scorer on ``Patient`` is normalized by TOPAS to the whole patient
# box: EnergyDeposit (energy) is divided by nothing and needs ÷ structure mass
# (energy_deposit_to_gy); every intensive dose/fluence quantity (DoseToWater, DoseToMedium,
# AmbientDoseEquivalent) is already divided by the patient volume and needs the volume ratio
# V_patient / V_structure (fluence_volume_correction_factor). The mass ratio is never the
# right correction for a dose quantity, so it is not offered.
