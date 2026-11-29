"""Turn the raw TOPAS dose cubes into RTDOSE files a TPS will import (issue #62).

The in-field scorer dicomexport writes is a valid enough RTDOSE for TOPAS, but not for a
clinical TPS: Type-1 attributes are missing (Eclipse rejects the file on ``DoseSummationType``
(3004,000A), then on ``DoseType`` (3004,0004)), and the dose is raw *simulation* dose rather than
what the plan delivers.

**Bit depth is decided before PregDos sees the cube, and nothing here can repair it.**  TOPAS
scales each cube to its own peak, so at 16 bits it writes every voxel below about 1/65535 of the
field's peak as zero: on a grid whose peak is the target dose, that is the out-of-field (fetal)
region.  The zeros are in the file, and re-encoding them at any depth keeps them zeros.
dicomexport >= 2.0, the minimum PregDos accepts, has TOPAS write 32 bits per pixel instead
(#127), which keeps that region.  The cube is read as ``pixel_array * DoseGridScaling``
whatever its depth, and written at the depth of the clinical template, re-scaled if the dose
would not fit (:func:`_encode`).

Rather than repair the TOPAS cube tag by tag, **each output is built from the study's own
clinical RTDOSE as a template**, with only the dose grid replaced: a field dose from Eclipse's
dose for that beam, the plan dose from Eclipse's plan dose, each when the study has one (#125).  Everything a TPS is fussy
about -- geometry, ``FrameOfReferenceUID``, patient/study identity, and above all the
``ReferencedRTPlanSequence`` -- is then byte-for-byte what the TPS itself wrote, so it cannot
disagree with us about it.  Only the identity of the new object (SOP/Series UID) and the dose
itself are ours.

For a run with N fields this writes **N+1** files: one ``BEAM`` dose per field, plus the summed
``PLAN`` dose -- the latter being what clinical staff actually review for QA.  The same doses
go into the Eclipse import bundle, one folder per Eclipse plan: the plan dose, and all field
doses together (:func:`postprocess`, #158, #163).

A run that scored LET (dicomexport ``--dlet`` / ``--tlet``) also gets each field's LET and the
plan dLET, the same way (:data:`LET_KINDS`, #155): keV/um stored in an RTDOSE that says Gy,
with none of the dose's scaling, and masked where the dose is low.

**These files carry Gy(RBE), not physical dose.**  A clinical proton RTDOSE holds
``Gy(RBE) = physical x 1.1`` while still declaring ``DoseType = PHYSICAL`` -- the long-standing
TPS convention.  Exporting true physical dose would display ~9% below the clinical plan purely
from the convention mismatch, which is a trap for visual QA.  So the export follows its
destination: the constant RBE is applied here and said so in ``DoseComment``.  Everything
PregDos shows in its own web UI stays **physical**.
"""

from __future__ import annotations

import copy
import io
import re
import textwrap
import zipfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np
import pydicom
from pydicom.dataset import Dataset
from pydicom.uid import ExplicitVRLittleEndian, ImplicitVRLittleEndian, generate_uid

from . import config, portable, results
from .textio import read_text_lenient

# The in-field cube is named like the input it came from: ``<basename>_field<nn>.dcm`` for
# ``<basename>_field<nn>.txt`` (results.field_inputs), the basename being ``topas`` unless the
# setup page named it otherwise.  dicomexport before 2.0 wrote the cube unpadded
# (``topas_field<n>.dcm``), and runs made with it still exist on disk.  Cubes are looked up from
# the inputs, never by a pattern of their own: ``*_field<nn>.dcm`` would also match the
# export's own ``rtdose_field<nn>.dcm``.

FIELD_DOSE_PREFIX = "rtdose_field"
PLAN_DOSE_NAME = "rtdose_plan.dcm"
#: Ends the bundle's name, ``<study>__<run id>_rtdose.zip`` (:func:`bundle_name`).
BUNDLE_SUFFIX = "_rtdose"
#: The bundle's layout, in its zip comment.  A bundle without this one was built by an earlier
#: PregDos -- one plan per field before #163 -- and is built again on the next download
#: (:func:`ensure_dose_export`), rather than handed out in the old layout.  Change it with the
#: layout or the README.
BUNDLE_LAYOUT = b"PregDos RTDOSE bundle, layout 3 (#163)"
#: Bundle names of earlier PregDos versions: the flat bundle of #125, and before it the one
#: holding the original RTPLAN and the plan dose only.  Deleted when the export is rebuilt.
_FORMER_BUNDLE_NAMES = ("rtdose_eclipse_import.zip", "rtdose_plan_eclipse_import.zip")
#: Serialises the export of one run (:func:`ensure_dose_export`); ``portable.lock_file`` adds
#: ``.lock``.  A dot-file, so the run's file list does not show it.
EXPORT_LOCK_NAME = ".rtdose_export"

# The bundle's layout (#158, #163).  Eclipse's DICOM Import drops field doses that come with a
# plan dose for the same plan, and refuses field doses for a plan that already has a plan dose.
# So each folder is one Eclipse plan: its own copy of the RTPLAN (:func:`plan_copy`) and the
# doses referencing that copy.  The plan dose is one plan; the field doses, each attached to its
# beam, are another, as the import users asked (#163).
#: The RTPLAN copy in every folder.
PLAN_COPY_NAME = "rtplan.dcm"
README_NAME = "README.txt"
PLAN_DOSE_FOLDER = "1_dose_plan"
#: The folder of the field doses: one plan, one dose per field.  Every folder sits at the top,
#: so each is a click away.
FIELD_DOSE_FOLDER = "2_dose_fields"
#: Plan ID tags, appended as ``<Eclipse Plan ID>_<tag>`` (:func:`plan_id`).  ``MC`` for Monte
#: Carlo, so the copy is not taken for the Eclipse plan; ``F`` for the fields.
PLAN_DOSE_TAG = "MCDose"
FIELD_DOSE_TAG = "MCDoseF"
#: The longest Plan ID PregDos writes.  DICOM allows 16 characters (``RTPlanLabel`` is SH),
#: and Eclipse's DICOM Import accepts 16, but Eclipse reserves the last 3 for a running number
#: of its own: the first time the plan is edited, it cuts the ID to 13.  A tag cut off there
#: would leave plans that cannot be told apart, so every Plan ID stays within 13.
PLAN_ID_MAX = 13
#: The SeriesDescription of every dose PregDos makes.  A TPS shows a series by one
#: description, so it names no single dose; each dose says which it is in its DoseComment
#: (:func:`_dose_comment`).
DOSE_SERIES_DESCRIPTION = "PregDos TOPAS doses"
#: The SeriesDescription of the LET exports: Eclipse lists them as doses and shows "Gy", so
#: the description has to say otherwise wherever the series is listed.
LET_SERIES_DESCRIPTION = "PregDos TOPAS LET in keV/um - not dose"


@dataclass(frozen=True)
class LetKind:
    """One LET quantity dicomexport >= 2.1 can score next to the dose (``--dlet``, ``--tlet``).

    TOPAS writes it as ``<field input stem>_<scorer>.dcm`` on the dose grid: protons only,
    mass LET in the voxel's own material, in MeV/mm/(g/cm3) -- keV/um at density 1.  The
    export stores those values as they are in an RTDOSE that says Gy, which is how Eclipse
    will load them (#155): no RBE, no plan scaling, since LET scales with neither.
    """

    #: The TOPAS scorer dicomexport writes, ``Sc/LETd``, and the end of its cube's name.
    scorer: str
    #: How the export names it, ``dLET``: in folders, Plan IDs, comments and the README.
    label: str
    #: The loose files, ``rtdose_dlet_field01.dcm``; under the reserved ``rtdose`` basename.
    loose_prefix: str
    #: The bundle folder of the fields' LET, one plan, ``4_dLET_fields``.
    field_folder: str
    #: The Plan ID tag of that plan, ``MCdLETF``.
    field_tag: str
    #: The plan's LET, or None where the fields' LET cannot be combined from what is scored.
    plan_name: Optional[str] = None
    plan_folder: Optional[str] = None
    plan_tag: Optional[str] = None


#: The LET exports, in bundle order after the dose's ``1_`` and ``2_`` folders.  The numbers
#: are fixed, so a folder's name does not depend on which LET a run asked for.
#:
#: Plan dLET is the dose-weighted mean of the fields' dLET (:func:`_write_doses`).  There is no
#: plan tLET: it weights by proton fluence, which is not scored (#155).
LET_KINDS = (
    LetKind("LETd", "dLET", "rtdose_dlet_field", "4_dLET_fields", "MCdLETF",
            plan_name="rtdose_dlet_plan.dcm", plan_folder="3_dLET_plan", plan_tag="MCdLET"),
    LetKind("LETt", "tLET", "rtdose_tlet_field", "5_tLET_fields", "MCtLETF"),
)


#: The most of the study name the bundle's name carries.  Study names have no length cap of
#: their own, and the bundle's name has to fit a file system's 255 bytes -- with ``.zip.partial``
#: while it is written -- and, unpacked twice over (``<stem>/<stem>/2_dose_fields/...``), Windows'
#: 260-character paths.  64 leaves the whole name near 110 characters.
BUNDLE_STUDY_MAX = 64


def bundle_stem(run_dir: str | Path) -> str:
    """``<study>__<run id>_rtdose``: the bundle's name without ``.zip``, and its one folder.

    The Eclipse users tell bundles apart by this name, so the zip and the folder it unpacks to
    carry the same one.  It follows the scheme of the run's other downloads
    (``webserver._download_name``), except that a study name longer than
    :data:`BUNDLE_STUDY_MAX` is cut.  The study and run names are safe file names already, and
    ASCII: a study name passes ``studies.safe_study_name``, and a run id matches
    ``studies._RUN_ID_RE``.
    """
    run_dir = Path(run_dir)
    study = run_dir.parent.name
    if len(study) > BUNDLE_STUDY_MAX:
        study = study[:BUNDLE_STUDY_MAX].rstrip("_-.") or study[:BUNDLE_STUDY_MAX]
    return f"{study}__{run_dir.name}{BUNDLE_SUFFIX}"


def bundle_name(run_dir: str | Path) -> str:
    """The bundle's file name, on disk and as downloaded."""
    return bundle_stem(run_dir) + ".zip"


def plan_id(eclipse_id: str, tag: str) -> str:
    """``<Eclipse Plan ID>_<tag>`` within :data:`PLAN_ID_MAX` characters, the tag kept whole.

    The tag is what tells the plans apart, so the Eclipse Plan ID gives way: its end is cut,
    and a separator left dangling by the cut goes too: ``ABCD_EF`` with ``MCDoseF`` leaves
    room for ``ABCD_``, giving ``ABCD_MCDoseF``.
    The plan name carries the full Eclipse Plan ID (:func:`_plan_name`).
    """
    suffix = "_" + tag
    room = PLAN_ID_MAX - len(suffix)
    if room < 1:
        raise RTDoseError(f"the Plan ID tag {tag!r} leaves no room for the Eclipse Plan ID "
                          f"within {PLAN_ID_MAX} characters")
    eclipse_id = eclipse_id or "PLAN"
    head = eclipse_id[:room]
    if len(head) < len(eclipse_id):
        head = head.rstrip("_-. ") or head
    return head + suffix


def _plan_name(what: str, eclipse_id: str, run_id: str) -> str:
    """``PregDos field 1 dose, SW_PcsV3, run_20261127_234016``: the copy's ``RTPlanName``.

    LO allows 64 characters.  The longest possible ("field 12", a 16-character Eclipse ID, a
    run id with a same-second suffix) fits, and the cut is only a guard.
    """
    return f"PregDos {what}, {eclipse_id}, {run_id}"[:64]


def _dose_comment(what: str) -> str:
    """``PregDos/TOPAS field 1: Gy(RBE)=physical x1.1, whole course``, within LO's 64 characters."""
    return f"PregDos/TOPAS {what}: Gy(RBE)=physical x1.1, whole course"[:64]


def _let_comment(what: str, kind: LetKind) -> str:
    """``PregDos/TOPAS field 12 dLET: keV/um shown as Gy, not dose``, within LO's 64."""
    return f"PregDos/TOPAS {what} {kind.label}: keV/um shown as Gy, not dose"[:64]

#: Constant proton RBE.  Applied *only* on the way out to a TPS, so the cube overlays the
#: clinical plan (which is Gy(RBE)).  PregDos itself never reports RBE-weighted dose.
PROTON_RBE = 1.1

_UINT32_MAX = 2**32 - 1


class RTDoseError(Exception):
    """The TOPAS dose cubes could not be turned into importable RTDOSE files."""


def _study_dicom(run_dir: Path) -> Path:
    return run_dir.parent / "dicom"


def _rtplan_path(run_dir: Path) -> Optional[Path]:
    """The study's RTPLAN, which the run's TOPAS inputs were generated from."""
    for pattern in ("RN*.dcm", "RP*.dcm"):
        found = sorted(_study_dicom(run_dir).glob(pattern))
        if found:
            return found[0]
    return None


def _beam_references(ds: Dataset) -> Tuple[int, ...]:
    """The beam numbers an RTDOSE references: one for a field dose, none for a plan dose."""
    beams = []
    for ref_plan in getattr(ds, "ReferencedRTPlanSequence", None) or []:
        for group in getattr(ref_plan, "ReferencedFractionGroupSequence", None) or []:
            for beam in getattr(group, "ReferencedBeamSequence", None) or []:
                if getattr(beam, "ReferencedBeamNumber", None) is not None:
                    beams.append(int(beam.ReferencedBeamNumber))
    return tuple(beams)


def _referenced_plan_uid(ds: Dataset) -> Optional[str]:
    refs = getattr(ds, "ReferencedRTPlanSequence", None) or []
    uid = getattr(refs[0], "ReferencedSOPInstanceUID", None) if refs else None
    return str(uid) if uid else None


def _clinical_rtdoses(run_dir: Path, plan_uid: Optional[str]) -> List[Dataset]:
    """The study's clinical RTDOSEs, the templates for everything we write, pixels included.

    An Eclipse export holds a plan dose or one dose per field, rarely both (#125).  Doses
    referencing another plan are left out, unless none references this one.
    """
    doses: List[Dataset] = [pydicom.dcmread(path) for path in sorted(_study_dicom(run_dir).glob("RD*.dcm"))]
    this_plan = [ds for ds in doses if plan_uid is not None and _referenced_plan_uid(ds) == plan_uid]
    return this_plan or doses


_GEOMETRY = ("Rows", "Columns", "NumberOfFrames", "ImagePositionPatient", "ImageOrientationPatient",
             "PixelSpacing", "GridFrameOffsetVector")


def _same_grid(a: Dataset, b: Dataset) -> bool:
    """Whether two RTDOSEs lay their voxels out alike, to 0.01 mm.

    TOPAS writes positions with fewer digits than Eclipse, hence the tolerance.
    """
    for keyword in _GEOMETRY:
        x, y = getattr(a, keyword, None), getattr(b, keyword, None)
        if x is None or y is None:
            if x is not y:
                return False
            continue
        x, y = np.atleast_1d(np.asarray(x, dtype=float)), np.atleast_1d(np.asarray(y, dtype=float))
        if x.shape != y.shape or not np.allclose(x, y, rtol=0, atol=0.01):
            return False
    return True


def _field_template(doses: List[Dataset], field_number: int, cube: Dataset) -> Dataset:
    """Eclipse's dose for this beam; else its plan dose; else any dose on the cube's grid.

    :func:`_derive` rewrites the beam reference, so a borrowed template still says which field.
    """
    on_grid = [ds for ds in doses if _same_grid(ds, cube)]
    for wanted in ((field_number,), ()):
        for ds in on_grid:
            if _beam_references(ds) == wanted:
                return ds
    if on_grid:
        return on_grid[0]
    raise RTDoseError(
        f"no clinical RTDOSE has the dose grid of field {field_number}'s TOPAS cube; "
        f"the TOPAS scorer must clone it")


def _plan_template(doses: List[Dataset], cube: Dataset) -> Tuple[Dataset, bool]:
    """``(template, is_plan_dose)``: Eclipse's plan dose if the study has one on the cube's
    grid, else a field dose, whose beam reference :func:`_derive` then drops."""
    on_grid = [ds for ds in doses if _same_grid(ds, cube)]
    for ds in on_grid:
        if not _beam_references(ds):
            return ds, True
    if on_grid:
        return on_grid[0], False
    raise RTDoseError("no clinical RTDOSE has the dose grid of the TOPAS cubes; "
                      "the TOPAS scorer must clone it")


def field_cubes(run_dir: str | Path) -> list[tuple[int, Path]]:
    """``(field_number, cube_path)`` for every TOPAS dose cube in the run, in field order."""
    out = []
    for number, topas_input in results.field_inputs(run_dir).items():
        base = topas_input.name.rsplit("_field", 1)[0]
        for cube in (topas_input.with_suffix(".dcm"), topas_input.with_name(f"{base}_field{number}.dcm")):
            if cube.is_file():
                out.append((number, cube))
                break
    return sorted(out)


def missing_field_cubes(run_dir: str | Path) -> list[int]:
    """Field numbers of the run (:func:`results.run_fields`) with no dose cube found.

    A run reports COMPLETED once every field has *exited cleanly*, which is not the same as
    every field having written its cube: the file can be removed afterwards, or a write can
    fail without a non-zero exit.  :func:`postprocess` then sums whichever cubes it finds and
    the PLAN dose silently omits those fields -- while still describing itself as the whole
    course, which is what makes it dangerous rather than merely incomplete.

    The generated inputs and ``run.json`` together say which fields the run has
    (:func:`results.run_fields`), so a field whose input has gone counts as missing too: its
    cube is found through its input (#166).
    """
    expected = results.run_fields(run_dir)
    return sorted(expected - {number for number, _ in field_cubes(run_dir)})


def _let_requested(topas_input: Path) -> List[LetKind]:
    """The LET a field's TOPAS input scores: its ``Sc/LETd`` / ``Sc/LETt`` scorers (#155).

    The input is the record of what was asked, as it is of which fields there are
    (:func:`missing_field_cubes`): a cube that is absent then reads as missing, not as never
    requested.  Only dicomexport writes these scorers: PregDos's own are named after the
    quantity and the structure.
    """
    text = read_text_lenient(topas_input)
    return [kind for kind in LET_KINDS
            if re.search(rf"^\s*s:Sc/{kind.scorer}/Quantity\s*=", text, re.MULTILINE)]


def let_requested(run_dir: str | Path) -> List[LetKind]:
    """The LET any field of the run scores, in :data:`LET_KINDS` order."""
    wanted = {kind for topas_input in results.field_inputs(run_dir).values()
              for kind in _let_requested(topas_input)}
    return [kind for kind in LET_KINDS if kind in wanted]


def _let_cube(topas_input: Path, kind: LetKind) -> Path:
    """``topas_field01_LETd.dcm`` for ``topas_field01.txt``: dicomexport names the LET
    scorer's output after the dose cube's."""
    return topas_input.with_name(f"{topas_input.stem}_{kind.scorer}.dcm")


def let_cubes(run_dir: str | Path) -> Dict[LetKind, List[Tuple[int, Path]]]:
    """``{LetKind: [(field_number, cube_path), ...]}`` for the LET each field asked for.

    Raises :class:`RTDoseError` when a field asked for a LET and has no cube: the export of a
    plan dLET short of a field would be as wrong as a plan dose short of one.
    """
    found: Dict[LetKind, List[Tuple[int, Path]]] = {}
    missing: Dict[LetKind, List[int]] = {}
    for number, topas_input in sorted(results.field_inputs(run_dir).items()):
        for kind in _let_requested(topas_input):
            cube = _let_cube(topas_input, kind)
            if cube.is_file():
                found.setdefault(kind, []).append((number, cube))
            else:
                missing.setdefault(kind, []).append(number)
    if missing:
        what = "; ".join(f"{kind.label} for field(s) {', '.join(map(str, numbers))}"
                         for kind, numbers in missing.items())
        raise RTDoseError(
            f"no LET cube ({what}), though the run asked for it, so the LET export would be "
            f"incomplete. Rerun the run before exporting.")
    return found


def _plan_scale(run_dir: Path, field_number: int) -> float:
    """Factor converting a field's scored dose into the dose the plan delivers per fraction."""
    topas_input = results.field_inputs(run_dir).get(field_number)
    scaling = results.parse_plan_scaling(topas_input) if topas_input else None
    if scaling is None:
        name = topas_input.name if topas_input else f"field {field_number}'s input"
        raise RTDoseError(f"no plan scaling for field {field_number} ({name})")
    return scaling.factor


def _max_stored_value(ds: Dataset) -> int:
    if int(ds.PixelRepresentation) != 0:
        raise RTDoseError("signed RTDOSE pixel data is not supported")
    return 2 ** int(ds.BitsStored) - 1


def _pixel_dtype(ds: Dataset) -> np.dtype:
    bits = int(ds.BitsAllocated)
    if bits == 16:
        return np.dtype("<u2")
    if bits == 32:
        return np.dtype("<u4")
    raise RTDoseError(f"unsupported RTDOSE pixel depth: {bits} bits")


def _format_ds(value: float) -> str:
    """Return a DICOM DS string, whose value representation is limited to 16 chars."""
    if value == 0:
        return "0"
    for precision in range(10, 1, -1):
        text = f"{value:.{precision}g}"
        if len(text) <= 16 and float(text) >= value:
            return text
    text = f"{value:.8e}"
    if float(text) < value:
        text = f"{np.nextafter(value, np.inf):.8e}"
    if len(text) > 16:
        raise RTDoseError(f"cannot encode DoseGridScaling {value} as a DICOM DS value")
    return text


def _encode(ds: Dataset, dose_gy: np.ndarray) -> None:
    """Replace the dose grid while preserving the template pixel format when possible."""
    peak = float(dose_gy.max())
    max_stored = _max_stored_value(ds)
    dtype = _pixel_dtype(ds)

    scaling = float(ds.DoseGridScaling)
    if peak > 0 and np.rint(peak / scaling) > max_stored:
        # Keep the template bit depth, but choose the smallest valid scaling that fits.
        scaling = float(_format_ds((peak / max_stored) * (1.0 + 1e-8)))
        ds.DoseGridScaling = _format_ds(scaling)

    grid = (
        np.rint(dose_gy / scaling).clip(0, max_stored).astype(dtype)
        if peak > 0
        else np.zeros(dose_gy.shape, dtype)
    )
    ds.PixelData = grid.tobytes()
    ds["PixelData"].VR = "OW" if int(ds.BitsAllocated) > 8 else "OB"


def _derive(template: Dataset, series_uid: str, summation: str, what: str,
            plan: Dataset, beam_number: Optional[int] = None, preserve_identity: bool = False,
            comment: Optional[str] = None, description: str = DOSE_SERIES_DESCRIPTION) -> Dataset:
    """Copy the clinical RTDOSE and re-identify it as *our* dose, keeping its plan reference.

    The ``ReferencedRTPlanSequence`` is inherited, so the dose points at exactly the plan the
    TPS already associates with the clinical dose.  Only its beam reference is ours: a BEAM
    dose names its own beam, whichever dose it was built from, and any other dose names none.
    A PLAN dose built from Eclipse's field-1 dose would otherwise still claim to be beam 1.

    ``what`` ("field 1", "plan") goes into the DoseComment, unless ``comment`` gives the whole
    of it, as a LET export does along with its own ``description``.  A dose that keeps
    Eclipse's identity keeps its description and comment too.
    """
    ds = copy.deepcopy(template)
    # Eclipse's DVHs describe Eclipse's dose, not this one.  Eclipse ignores DVHs on import
    # anyway ("DVH import is not supported") and computes its own from the dose and the
    # structure set (#158).
    for keyword in ("DVHSequence", "DVHNormalizationPoint", "DVHNormalizationDoseValue"):
        if keyword in ds:
            delattr(ds, keyword)
    ds.DoseUnits = "GY"
    # "PHYSICAL" is what a proton TPS writes even when the values are Gy(RBE); we follow that
    # convention so the cube lines up with the clinical plan rather than reading 10% low.
    ds.DoseType = "PHYSICAL"
    ds.DoseSummationType = summation

    if beam_number is not None:
        ref_plan = ds.ReferencedRTPlanSequence[0]
        ref_beam = Dataset()
        ref_beam.ReferencedBeamNumber = beam_number
        ref_group = Dataset()
        ref_group.ReferencedFractionGroupNumber = plan.FractionGroupSequence[0].FractionGroupNumber
        ref_group.ReferencedBeamSequence = [ref_beam]
        ref_plan.ReferencedFractionGroupSequence = [ref_group]
    else:
        for ref_plan in getattr(ds, "ReferencedRTPlanSequence", None) or []:
            for group in getattr(ref_plan, "ReferencedFractionGroupSequence", None) or []:
                if "ReferencedBeamSequence" in group:
                    del group.ReferencedBeamSequence

    if not preserve_identity:
        # Field-dose objects need their own identity.  A plan dose built from Eclipse's own
        # plan dose keeps that RD's identity, because Eclipse is strict about reconnecting
        # cloned doses; one built from a field dose must not, or it would pose as that field.
        ds.SOPInstanceUID = generate_uid()
        ds.SeriesInstanceUID = series_uid
        ds.file_meta.MediaStorageSOPInstanceUID = ds.SOPInstanceUID
    transfer_syntax = ds.file_meta.get("TransferSyntaxUID", ExplicitVRLittleEndian)
    ds.is_little_endian = True
    ds.is_implicit_VR = transfer_syntax == ImplicitVRLittleEndian
    if not preserve_identity:
        ds.SeriesDescription = description
        ds.DoseComment = comment or _dose_comment(what)
    return ds


def plan_copy(plan: Dataset, tag: str, what: str, run_id: str) -> Dataset:
    """The RTPLAN as a new plan, for one folder of the Eclipse import bundle (#125, #158).

    Eclipse refuses the clinical RTPLAN itself: "the plan already exists".  The copy gets new
    SOP Instance and Series UIDs and the Plan ID ``<Eclipse Plan ID>_<tag>`` (:func:`plan_id`),
    and its plan name says what it holds (``what``: "plan dose", "field 1 dose") and from which
    run.  It is set UNAPPROVED, so a Monte Carlo recalculation never shows up as an approved
    plan; the review attributes, which only an approved or reviewed plan carries, go with it.
    Beams, fraction groups and references to the CT and structure set are kept, so the doses
    attach to the same beams.
    """
    ds = copy.deepcopy(plan)
    ds.SOPInstanceUID = generate_uid()
    ds.file_meta.MediaStorageSOPInstanceUID = ds.SOPInstanceUID
    ds.SeriesInstanceUID = generate_uid()
    eclipse_id = str(getattr(plan, "RTPlanLabel", "") or "PLAN")
    ds.RTPlanLabel = plan_id(eclipse_id, tag)
    ds.RTPlanName = _plan_name(what, eclipse_id, run_id)
    ds.SeriesDescription = "PregDos TOPAS plan copy"
    ds.ApprovalStatus = "UNAPPROVED"
    for keyword in ("ReviewDate", "ReviewTime", "ReviewerName"):
        if keyword in ds:
            delattr(ds, keyword)
    now = datetime.now()
    ds.InstanceCreationDate = now.strftime("%Y%m%d")
    ds.InstanceCreationTime = now.strftime("%H%M%S")
    return ds


def _for_plan_copy(ds: Dataset, copy_of_plan: Dataset, series_uid: str, comment: str,
                   description: str) -> Dataset:
    """Turn an exported dose into the bundle's: a new object referencing the plan copy.

    Mutates ``ds`` -- it has been written as a loose file already -- rather than copying a
    cube of tens of MB.  The description and comment are set again, since a loose plan dose
    that kept Eclipse's identity has Eclipse's.
    """
    ds.ReferencedRTPlanSequence[0].ReferencedSOPInstanceUID = copy_of_plan.SOPInstanceUID
    ds.SOPInstanceUID = generate_uid()
    ds.file_meta.MediaStorageSOPInstanceUID = ds.SOPInstanceUID
    ds.SeriesInstanceUID = series_uid
    ds.SeriesDescription = description
    ds.DoseComment = comment
    return ds




class _Bundle:
    """The Eclipse import bundle while it is written: one folder per Eclipse plan (#158, #163).

    Everything sits in one root folder named like the zip (:func:`bundle_stem`), so the zip
    unpacks to a folder of the same name.
    """

    def __init__(self, zf: zipfile.ZipFile, stem: str, plan: Dataset, run_id: str):
        self.zf, self.stem, self.plan, self.run_id = zf, stem, plan, run_id
        #: ``(folder, Plan ID, what it holds)`` per folder, for the README.
        self.rows: List[Tuple[str, str, str]] = []
        #: The plan copy and the series of each folder written so far.
        self._folders: Dict[str, Tuple[Dataset, str]] = {}

    def add(self, folder: str, tag: str, plan_what: str, holds: str, name: str, ds: Dataset,
            what: str, let: Optional[LetKind] = None) -> None:
        """``ds`` into ``folder``, referencing the folder's copy of the plan.

        The first dose of a folder makes its plan copy, whose plan name says ``plan_what``
        ("plan dose", "field doses"), and its README row, ``holds``.  Later doses join that copy
        and its series: the fields' doses are one Eclipse plan, each dose attached to its beam.
        ``ds`` is written at once, so a folder never holds every field's cube in memory.
        ``what`` ("plan", "field 1") goes into the DoseComment; ``let`` marks a LET export.
        """
        if let is None:
            comment, description = _dose_comment(what), DOSE_SERIES_DESCRIPTION
        else:
            comment, description = _let_comment(what, let), LET_SERIES_DESCRIPTION
        if folder not in self._folders:
            copy_of_plan = plan_copy(self.plan, tag, plan_what, self.run_id)
            self._write(f"{folder}/{PLAN_COPY_NAME}", copy_of_plan)
            self._folders[folder] = (copy_of_plan, generate_uid())
            self.rows.append((folder, str(copy_of_plan.RTPlanLabel), holds))
        copy_of_plan, series_uid = self._folders[folder]
        self._write(f"{folder}/{name}", _for_plan_copy(ds, copy_of_plan, series_uid, comment, description))

    def add_readme(self, text: str) -> None:
        # CRLF: the bundle is opened on Windows workstations.
        self.zf.writestr(f"{self.stem}/{README_NAME}", text.replace("\n", "\r\n"))

    def _write(self, name: str, ds: Dataset) -> None:
        buffer = io.BytesIO()
        ds.save_as(buffer, enforce_file_format=True)
        self.zf.writestr(f"{self.stem}/{name}", buffer.getvalue())


def _readme(run_dir: Path, plan: Dataset, fields: Sequence[Tuple[int, Optional[str]]], fractions: int,
            rows: List[Tuple[str, str, str]], lets: Sequence[LetKind] = (), threshold: float = 0.0) -> str:
    """What the bundle holds and how to import it, for whoever unpacks it.

    ``fields`` is ``(BeamNumber, beam name)`` per exported field.  Within 79 columns, written
    with CRLF (:meth:`_Bundle.add_readme`), and ASCII but for the beam names, which are the
    plan's: it is read on old Windows PCs.
    """
    width = max(len(folder) for folder, _, _ in rows)
    table = "\n".join(f"  {folder:<{width}}  {label:<{PLAN_ID_MAX}}  {holds}" for folder, label, holds in rows)
    beams = "\n".join(f"  {number:>3}  {name}" if name else f"  {number:>3}" for number, name in fields)
    eclipse_id = str(getattr(plan, "RTPlanLabel", "") or "PLAN")
    return f"""\
PregDos dose export for Eclipse's DICOM Import

  Study:  {run_dir.parent.name}
  Run:    {run_dir.name}
  Plan:   {eclipse_id}, {len(fields)} field(s), {fractions} fraction(s)
  Built:  {datetime.now():%Y-%m-%d %H:%M}

Import each folder below as its own plan.  Eclipse drops field doses that come
with a plan dose for the same plan, so every folder carries its own copy of the
plan (unapproved, with new UIDs), and its doses reference that copy.  In a
folder of fields, each field's dose is attached to its beam.

  {"Folder":<{width}}  {"Plan ID":<{PLAN_ID_MAX}}  Holds
{table}

The fields, by BeamNumber:
{beams}

MC = Monte Carlo (TOPAS).  Doses are Gy(RBE) = physical dose x {PROTON_RBE}, for the
whole course.
{_readme_let(lets, threshold)}
Plan IDs are at most {PLAN_ID_MAX} characters, because Eclipse reserves the rest for a
running number.  To make room for the tag, the end of the Eclipse Plan ID is
cut; the plan name carries the full Plan ID and the run.

Before importing a new run of the same plan, delete the previous plans with
these Plan IDs in Eclipse.
"""


#: The README's width: old Windows editors do not wrap.
_README_WIDTH = 79
#: A number and the unit after it, which the README's wrapping keeps together.
_NUMBER_UNIT = re.compile(r"(\d) (um|mm|MeV|keV/um)\b")


def _readme_let(lets: Sequence[LetKind], threshold: float) -> str:
    """The README's disclaimer on the LET plans, or nothing when the run has none.

    The limitations are those of TOPAS's ProtonLET scorer as dicomexport's README lists them
    (OpenTOPAS 4.2.3; the scorer's source is unchanged in 4.3.0), plus what the export does:
    the mask and the plan dLET (#155, #163).
    """
    if not lets:
        return ""
    plan_kinds = [kind for kind in lets if kind.plan_name]
    folders = " and ".join(kind.field_folder for kind in lets)
    if plan_kinds:
        whole_plan = f"For the whole plan, use {plan_kinds[0].plan_folder}."
    else:
        whole_plan = "There is no plan tLET (below)."
    if threshold > 0:
        mask = (f"LET is set to 0 where the dose is below {threshold * 100:g}% of its maximum: "
                f"a field's LET by that field's dose, the plan dLET by the plan dose. Noise "
                f"remains near that edge.")
    else:
        mask = "LET is not masked, so expect such values wherever there is little dose."
    # Most severe first, as estimated: the stopping protons and the voxel-size bias are
    # systematic and largest where the LET is high; the noise is masked in part; the mass LET
    # is close to water's except in bone.  Geant4's option 4 EM physics (TOPAS's default)
    # limits a proton's step to 0.1 R + 45 um (2 - 50 um / R) at residual range R, and to R
    # below 50 um (G4EmStandardPhysics_option4), so the last ~100 um take one or two steps; the
    # step that reaches R deposits all of the energy left (G4VEnergyLossProcess::AlongStepDoIt).
    topas = [
        "Stopping protons: TOPAS covers a proton's last ~100 um (about 2 MeV in water) in "
        "one or two long steps, the last of which takes it to rest. Each is scored at the "
        "LET of its start energy, 15-30 keV/um, though the LET rises to about 80 keV/um as "
        "the proton stops. Where many protons stop, these steps carry "
        "most of the weight, so the dLET is too low there: at the distal edge and just "
        "behind the Bragg peak, where it matters most.",
        "Voxel size: TOPAS looks up the stopping power at the proton's energy at the start "
        "of each step, not at its mean energy over the step. Steps end at voxel boundaries, "
        "so the LET depends on the dose grid: it comes out lower in larger voxels, most of "
        "all near the end of range, where the stopping power rises steeply. The mean step "
        "energy would be robust across voxel sizes (Cortes-Giraldo and Carabe, Phys. Med. "
        "Biol. 60 (2015) 2645).",
        "Noise: where few protons arrive, out of field and beyond the end of range, a "
        "voxel's LET rests on a few steps. A step that starts at a low energy, such as the "
        "short remainder after a proton's last long step, or a slow proton set free by a "
        "nuclear interaction, is scored near the Bragg peak's maximum LET, so single voxels "
        f"reach about 90-100 keV/um. This is the opposite of the biases above, and only where "
        f"the dose is low. {mask} No statistical uncertainty is given for LET.",
        "Mass LET: the value is the stopping power divided by the density of the voxel's "
        "own material. In soft tissue and lung it is close to the LET in water; in bone it "
        "is about 10% lower. It is not the LET in the tissue itself, which is this value "
        "times the density (about 4 times lower in lung).",
        "Protons only: TOPAS scores the steps of primary and secondary protons. Heavier "
        "fragments (deuterons, alphas, ...) are left out.",
    ]
    if plan_kinds:
        topas.append("Plan dLET: the dose-weighted mean of the fields' dLET, weighted by each "
                     "field's dose to water. Within a field, TOPAS weights by the protons' "
                     "energy loss in the voxel's own material, so the combination is not "
                     "clean: it mixes dose to water with dose to medium. Treat it as an "
                     "approximation.")
    topas.append("dLET and tLET: dLET weights each proton step's LET by its energy loss (its "
                 "deposit and its electrons'), tLET by its length. dLET is normally the higher "
                 "of the two, and reacts more to the slow protons at the distal edge.")
    if any(not kind.plan_name for kind in lets):
        topas.append("There is no plan tLET: combining the fields' tLET needs the proton "
                     "fluence, which is not scored.")
    eclipse = [
        "Units: the values are LET in keV/um, although Eclipse labels them Gy. They are not "
        "doses: no RBE, no plan scaling, no fractions.",
        f"Sums: Eclipse may add up the fields in {folders} and show the sum as the plan's "
        f"total. A sum of LETs is not a LET. {whole_plan}",
    ]
    title = "LET: READ THIS BEFORE USING THE " + " OR ".join(kind.label for kind in lets) + " PLANS"
    intro = ("The LET plans come from TOPAS's built-in ProtonLET scorer, which has known "
             "limitations. They can only be regarded as estimates, and should NOT be used for "
             "modelling, RBE or otherwise. Expect them to differ from the LET of other Monte "
             "Carlo codes and planning systems, for the reasons below.")

    def listed(bullets: List[str]) -> str:
        # A number keeps its unit on its line: the space between them is held by a no-break
        # space while wrapping, which textwrap does not break at, and is ASCII again after.
        return "\n".join(
            textwrap.fill(_NUMBER_UNIT.sub("\\1\u00a0\\2", b), _README_WIDTH, initial_indent="- ",
                          subsequent_indent="  ", break_on_hyphens=False).replace("\u00a0", " ")
            for b in bullets)

    return (f"\n{title}\n{'-' * len(title)}\n{textwrap.fill(intro, _README_WIDTH)}\n\n"
            f"Known TOPAS LET scoring issues:\n{listed(topas)}\n\n"
            f"Eclipse:\n{listed(eclipse)}\n")


def import_identity(run_dir: str | Path) -> Optional[List[dict]]:
    """What the bundle's import creates in the TPS, or None if the bundle is not built.

    One ``{"folder", "plan_label", "plan_uid"}`` per folder, in folder order: the plan copy's
    Plan ID and SOP Instance UID, what someone needs to find it again after import, so the
    results page shows them next to the download.  Read back from the bundle, since the UIDs
    are minted when it is built.

    Never raises and never builds anything.  It is called at render time, where the export may
    simply not exist yet -- it is generated on first download -- and where a truncated or
    unreadable file has to read as "no identity to show" rather than as a 500.
    """
    path = Path(run_dir) / bundle_name(run_dir)
    if not _bundle_is_current(path):
        # An older layout's plans are not what the next download imports.
        return None
    try:
        plans = []
        with zipfile.ZipFile(path) as zf:
            for name in sorted(zf.namelist()):
                if not name.endswith("/" + PLAN_COPY_NAME):
                    continue
                with zf.open(name) as f:
                    plan = pydicom.dcmread(f, stop_before_pixels=True)
                folder = name.split("/", 1)[1].rsplit("/", 1)[0]
                plans.append({"folder": folder, "plan_label": str(plan.RTPlanLabel),
                              "plan_uid": str(plan.SOPInstanceUID)})
        return plans or None
    except Exception:  # noqa: BLE001 - absent, truncated or not DICOM all mean the same here
        return None


def exported_files(run_dir: str | Path) -> List[Path]:
    """The importable RTDOSE files already generated for this run, in import order."""
    run_dir = Path(run_dir)
    out = sorted(run_dir.glob(f"{FIELD_DOSE_PREFIX}*.dcm"))
    if (run_dir / PLAN_DOSE_NAME).is_file():
        out.append(run_dir / PLAN_DOSE_NAME)
    for kind in LET_KINDS:
        out += sorted(run_dir.glob(f"{kind.loose_prefix}*.dcm"))
        if kind.plan_name and (run_dir / kind.plan_name).is_file():
            out.append(run_dir / kind.plan_name)
    if (run_dir / bundle_name(run_dir)).is_file():
        out.append(run_dir / bundle_name(run_dir))
    return out


def ensure_dose_export(run_dir: str | Path) -> Tuple[List[Path], List[str]]:
    """Generate the importable RTDOSE files once, returning ``(paths, warnings)``.

    Idempotent -- the files are built on first request and reused after -- and it never raises:
    a study without a clinical RTDOSE to build from, or an unreadable cube, must degrade to a
    message on the page rather than a 500.

    **Only call this on a finished run.**  ``postprocess`` sums whichever cubes it finds, so on
    a half-finished run it would happily write a PLAN dose that silently omits the fields that
    have not run yet -- which is exactly the sort of plausible-looking wrong dose this project
    exists to avoid.
    """
    run_dir = Path(run_dir)

    # One export per run at a time.  Two first downloads at once -- two tabs, or a double
    # click; Gunicorn serves them on separate threads or workers -- would otherwise both write
    # the same files, and the bundle came out corrupt (Codex review of #132).  The check is
    # inside the lock, so the second waits and then finds the export done.
    with portable.lock_file(run_dir / EXPORT_LOCK_NAME):
        # The bundle is written last, under a temporary name, so its presence means the whole
        # export finished.  Anything less -- an interrupted export, or one by an earlier
        # PregDos under a former bundle name (_FORMER_BUNDLE_NAMES) -- is built again.
        if (run_dir / PLAN_DOSE_NAME).is_file() and _bundle_is_current(run_dir / bundle_name(run_dir)):
            return exported_files(run_dir), []
        # Whatever is there is not to be served: a bundle in an older layout, or a damaged one.
        # Gone before the rebuild, so a rebuild that fails leaves no bundle to hand out (#166).
        (run_dir / bundle_name(run_dir)).unlink(missing_ok=True)

        if not field_cubes(run_dir):
            return [], []
        try:
            return postprocess(run_dir), []
        except Exception as exc:  # noqa: BLE001 - a bad DICOM must not take down the results page
            return [], [str(exc)]


def _bundle_is_current(path: Path) -> bool:
    """Whether ``path`` is a whole bundle in the current layout (:data:`BUNDLE_LAYOUT`).

    Absent, unreadable or older all read as "build it again".
    """
    try:
        with zipfile.ZipFile(path) as zf:
            return zf.comment == BUNDLE_LAYOUT
    except Exception:  # noqa: BLE001 - absent, truncated or not a zip all mean the same here
        return False


def _overwritten_inputs(run_dir: Path, cubes: list[tuple[int, Path]]) -> list[str]:
    """The run's own files the export would write over, compared case-insensitively.

    A run converted with the output basename ``rtdose`` -- refused at setup now, but older runs
    may have it, and ``RTDOSE`` on a case-insensitive file system -- names its cubes
    ``rtdose_field<nn>.dcm``.  The export would replace them with scaled doses, and a rebuild
    would then scale those again (Codex review of #132).
    """
    bundle = bundle_name(run_dir)
    numbers = [number for number, _ in cubes]
    outputs = {f"{prefix}{number:02d}.dcm".lower()
               for prefix in (FIELD_DOSE_PREFIX, *(kind.loose_prefix for kind in LET_KINDS))
               for number in numbers}
    outputs |= {PLAN_DOSE_NAME.lower(), bundle.lower(), (bundle + ".partial").lower()}
    outputs |= {kind.plan_name.lower() for kind in LET_KINDS if kind.plan_name}
    inputs = list(results.field_inputs(run_dir).values())
    own = ([path.name for _, path in cubes] + [path.name for path in inputs]
           + [_let_cube(path, kind).name for path in inputs for kind in LET_KINDS])
    return sorted({name for name in own if name.lower() in outputs})


def postprocess(run_dir: str | Path) -> List[Path]:
    """Write importable per-field (BEAM) and summed (PLAN) RTDOSE files for a finished run.

    Returns the paths written, with the plan dose and Eclipse import bundle last.  The raw
    TOPAS cubes are left untouched.

    Two sets are written.  The loose ``rtdose_*.dcm`` files reference the clinical RTPLAN, for
    Eclipse's Import Dosegrid, which takes them as they are.  The bundle, for its DICOM
    Import, holds one folder per Eclipse plan, each with its own copy of the RTPLAN
    (:func:`plan_copy`) and a dose referencing it: the plan dose in one, each field's dose in
    one of its own (#125, #158).
    """
    run_dir = Path(run_dir)
    cubes = field_cubes(run_dir)
    if not cubes:
        return []

    # Refuse rather than sum what happens to be there.  A PLAN dose short of a field is not a
    # smaller dose, it is a wrong one that describes itself as the whole course -- and it looks
    # entirely plausible in a TPS.  Callers turn this into a message; see ensure_dose_export.
    # A field the run recorded but whose input is gone has no plan scaling to read, and its
    # cube is no longer found (#166).  Say which, rather than call it a missing cube.
    if lost := sorted(results.run_fields(run_dir) - set(results.field_inputs(run_dir))):
        raise RTDoseError(
            f"the TOPAS input of field(s) {', '.join(map(str, lost))} is missing, though the run "
            f"submitted it, so the plan dose would be the sum of the remaining fields only while "
            f"still describing itself as the whole course. Convert the study again.")
    if missing := missing_field_cubes(run_dir):
        fields = ", ".join(str(number) for number in missing)
        raise RTDoseError(
            f"field(s) {fields} produced no dose cube, so the plan dose would be the sum of the "
            f"remaining fields only while still describing itself as the whole course. Rerun the "
            f"missing field(s) before exporting."
        )

    if clash := _overwritten_inputs(run_dir, cubes):
        raise RTDoseError(
            f"this run's TOPAS files are named like the export's own ({', '.join(clash)}), so "
            f"exporting would overwrite them. Convert the study again with another output basename."
        )

    plan_path = _rtplan_path(run_dir)
    if plan_path is None:
        raise RTDoseError("study needs both an RTPLAN and a clinical RTDOSE to build from")
    plan = pydicom.dcmread(plan_path, stop_before_pixels=True)
    templates = _clinical_rtdoses(run_dir, str(getattr(plan, "SOPInstanceUID", "")) or None)
    if not templates:
        raise RTDoseError("study needs both an RTPLAN and a clinical RTDOSE to build from")

    fractions = results.planned_fractions(plan_path) or 1
    # dicomexport >= 1.5.0 names each cube after the DICOM BeamNumber.  Each field dose
    # references its beam, so a cube whose number is not a beam of the plan cannot be
    # exported.  An element that is present but empty reads
    # back as None, which `hasattr` would wave through and `int()` would then choke on -- the
    # same guard `results.beam_names` already applies.
    plan_beams = getattr(plan, "IonBeamSequence", None) or getattr(plan, "BeamSequence", None) or []
    beam_numbers = {
        int(b.BeamNumber)
        for b in plan_beams
        if getattr(b, "BeamNumber", None) is not None
    }
    if strays := [number for number, _ in cubes if number not in beam_numbers]:
        raise RTDoseError(
            f"field(s) {', '.join(map(str, strays))} have no beam of that BeamNumber in the "
            f"RTPLAN, so their doses cannot reference a beam. Convert the study again.")

    lets = let_cubes(run_dir)
    for kind, entries in lets.items():
        # A plan LET of some fields only would describe itself as the plan's, and an export
        # with the LET of some fields only would look complete.  dicomexport gives every field
        # the same scorers, so only a field input edited by hand gets here.
        if {number for number, _ in entries} != {number for number, _ in cubes}:
            raise RTDoseError(f"only some fields score {kind.label}, so its export would be "
                              f"incomplete. Convert the study again.")
    threshold = config.load().export.let_dose_threshold

    series_uid = generate_uid()
    written: List[Path] = []

    stem = bundle_stem(run_dir)
    bundle_path = run_dir / bundle_name(run_dir)
    partial_bundle = run_dir / (bundle_path.name + ".partial")
    zf = zipfile.ZipFile(partial_bundle, "w", compression=zipfile.ZIP_DEFLATED)
    try:
        bundle = _Bundle(zf, stem, pydicom.dcmread(plan_path), run_dir.name)
        written += _write_doses(run_dir, cubes, templates, plan, fractions, series_uid,
                                bundle, lets, threshold)
        names = results.beam_names(plan_path)
        bundle.add_readme(_readme(run_dir, plan, [(n, names.get(n)) for n, _ in cubes], fractions, bundle.rows,
                                  [kind for kind in LET_KINDS if kind in lets], threshold))
        zf.comment = BUNDLE_LAYOUT
        zf.close()
        partial_bundle.replace(bundle_path)
    finally:
        zf.close()
        partial_bundle.unlink(missing_ok=True)
    for former in _FORMER_BUNDLE_NAMES:
        (run_dir / former).unlink(missing_ok=True)
    written.append(bundle_path)
    return written


def _read_let(path: Path, dose_cube: Dataset, field_number: int, kind: LetKind) -> np.ndarray:
    """A TOPAS LET cube in keV/um, on the grid of the field's TOPAS dose cube.

    The whole geometry is compared, not only the shape: the LET is combined with the dose voxel
    by voxel and exported in the template's geometry, so a cube of the same size placed or
    spaced differently would be silently moved.
    """
    cube = pydicom.dcmread(path)
    if not _same_grid(cube, dose_cube):
        raise RTDoseError(f"field {field_number}'s {kind.label} grid is not its dose grid; "
                          f"the TOPAS scorer must clone the RTDOSE grid")
    return cube.pixel_array.astype(np.float64) * float(cube.DoseGridScaling)


def _mask_low_dose(let: np.ndarray, dose: np.ndarray, threshold: float) -> np.ndarray:
    """LET set to 0 where ``dose`` is below ``threshold`` of its maximum (``[export]
    let_dose_threshold``): there, the few protons scored make the LET noise."""
    if threshold <= 0:
        return let
    return np.where(dose >= threshold * float(dose.max()), let, 0.0)


def _write_doses(run_dir: Path, cubes: List[Tuple[int, Path]], templates: List[Dataset],
                 plan: Dataset, fractions: int, series_uid: str,
                 bundle: _Bundle, lets: Optional[Dict[LetKind, List[Tuple[int, Path]]]] = None,
                 threshold: float = 0.0) -> List[Path]:
    """Write each field dose and the plan dose, loose and into the bundle; the loose paths.

    The field doses go into one folder and plan, each dose attached to its beam (#163).

    ``lets`` adds the fields' LET as a plan of its own, the same way (#155), and a plan dLET:
    ``sum_f D_f dLET_f / sum_f D_f``, voxel by voxel, ``D_f`` the field's dose as exported.  The
    weights are the plan-scaled doses, because each field's scaling differs; the RBE and the
    fractions are common to all and cancel.  TOPAS weights a field's dLET by the energy its
    protons and their electrons deposit in the voxel's own material, so weighting by the dose
    to water of all particles is the approximation here.  Each field's LET is masked by its own dose, the plan's by the plan
    dose, after combining (:func:`_mask_low_dose`).
    """
    lets = lets or {}
    written: List[Path] = []
    total: Optional[np.ndarray] = None
    cube: Optional[Dataset] = None
    let_paths = {kind: dict(entries) for kind, entries in lets.items()}
    # The dose-weighted sum, for each LET with a plan export.
    let_sums: Dict[LetKind, np.ndarray] = {}
    let_series_uid = generate_uid()

    for field_number, cube_path in cubes:
        cube = pydicom.dcmread(cube_path)
        # Raw simulated dose -> the Gy(RBE) the plan delivers over the whole course, which is
        # what the TPS holds and expects to compare against.
        dose = cube.pixel_array.astype(np.float64) * float(cube.DoseGridScaling)
        dose *= _plan_scale(run_dir, field_number) * fractions * PROTON_RBE

        template = _field_template(templates, field_number, cube)
        if dose.shape != template.pixel_array.shape:
            raise RTDoseError(
                f"field {field_number} grid {dose.shape} does not match the clinical RTDOSE "
                f"grid {template.pixel_array.shape}; the TOPAS scorer must clone it"
            )

        total = dose.copy() if total is None else total + dose
        what = f"field {field_number}"
        ds = _derive(template, series_uid, "BEAM", what, plan, beam_number=field_number)
        _encode(ds, dose)
        out = run_dir / f"{FIELD_DOSE_PREFIX}{field_number:02d}.dcm"
        ds.save_as(out, enforce_file_format=True)
        written.append(out)
        bundle.add(FIELD_DOSE_FOLDER, FIELD_DOSE_TAG, "field doses", "the dose of each field",
                   out.name, ds, what)

        for kind, by_field in let_paths.items():
            let = _read_let(by_field[field_number], cube, field_number, kind)
            if kind.plan_name:
                weighted = dose * let
                let_sums[kind] = weighted if kind not in let_sums else let_sums[kind] + weighted
            ds = _derive(template, let_series_uid, "BEAM", what, plan, beam_number=field_number,
                         comment=_let_comment(what, kind), description=LET_SERIES_DESCRIPTION)
            _encode(ds, _mask_low_dose(let, dose, threshold))
            out = run_dir / f"{kind.loose_prefix}{field_number:02d}.dcm"
            ds.save_as(out, enforce_file_format=True)
            written.append(out)
            bundle.add(kind.field_folder, kind.field_tag, f"field {kind.label}",
                       f"the {kind.label} of each field, keV/um", out.name, ds, what, let=kind)

    # The summed cube: what clinical staff actually review, rather than field-by-field.
    assert total is not None and cube is not None
    template, is_plan_dose = _plan_template(templates, cube)
    ds = _derive(template, series_uid, "PLAN", "plan", plan, preserve_identity=is_plan_dose)
    _encode(ds, total)
    plan_out = run_dir / PLAN_DOSE_NAME
    ds.save_as(plan_out, enforce_file_format=True)
    written.append(plan_out)
    bundle.add(PLAN_DOSE_FOLDER, PLAN_DOSE_TAG, "plan dose", "the plan dose, the sum of the fields",
               plan_out.name, ds, "plan")

    for kind, weighted in let_sums.items():
        assert kind.plan_name and kind.plan_folder and kind.plan_tag
        plan_let = np.divide(weighted, total, out=np.zeros_like(total), where=total > 0)
        # Never Eclipse's identity, even from its plan dose: this is not that dose.
        ds = _derive(template, let_series_uid, "PLAN", "plan", plan,
                     comment=_let_comment("plan", kind), description=LET_SERIES_DESCRIPTION)
        _encode(ds, _mask_low_dose(plan_let, total, threshold))
        out = run_dir / kind.plan_name
        ds.save_as(out, enforce_file_format=True)
        written.append(out)
        bundle.add(kind.plan_folder, kind.plan_tag, f"plan {kind.label}", f"the plan {kind.label}, keV/um",
                   out.name, ds, "plan", let=kind)
    # The README lists the plan dose first, as the folders sort.
    bundle.rows.sort()
    return written
