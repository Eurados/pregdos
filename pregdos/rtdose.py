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
go into the Eclipse import bundle, one folder per Eclipse plan (:func:`postprocess`, #158).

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
import zipfile
from datetime import datetime
from pathlib import Path
from typing import List, Optional, Tuple

import numpy as np
import pydicom
from pydicom.dataset import Dataset
from pydicom.uid import ExplicitVRLittleEndian, ImplicitVRLittleEndian, generate_uid

from . import portable, results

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
#: Bundle names of earlier PregDos versions: the flat bundle of #125, and before it the one
#: holding the original RTPLAN and the plan dose only.  Deleted when the export is rebuilt.
_FORMER_BUNDLE_NAMES = ("rtdose_eclipse_import.zip", "rtdose_plan_eclipse_import.zip")
#: Serialises the export of one run (:func:`ensure_dose_export`); ``portable.lock_file`` adds
#: ``.lock``.  A dot-file, so the run's file list does not show it.
EXPORT_LOCK_NAME = ".rtdose_export"

# The bundle's layout (#158).  Eclipse's DICOM Import drops field doses that come with a plan
# dose for the same plan, and refuses field doses for a plan that already has a plan dose.  So
# each folder is one Eclipse plan: its own copy of the RTPLAN (:func:`plan_copy`) and the doses
# referencing that copy.  The plan dose is one plan; each field's dose is a plan of its own.
#: The RTPLAN copy in every folder.
PLAN_COPY_NAME = "rtplan.dcm"
README_NAME = "README.txt"
PLAN_DOSE_FOLDER = "1_dose_plan"
#: A field's folder is this and its number, ``2_dose_F1``: one folder per plan, every one at
#: the top so each is a click away, the shared ``2_`` grouping them after the plan dose.
FIELD_DOSE_FOLDER_PREFIX = "2_dose_F"
#: Plan ID tags, appended as ``<Eclipse Plan ID>_<tag>`` (:func:`plan_id`).  ``MC`` for Monte
#: Carlo, so the copy is not taken for the Eclipse plan; ``F<n>`` is the field's BeamNumber.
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


#: The most of the study name the bundle's name carries.  Study names have no length cap of
#: their own, and the bundle's name has to fit a file system's 255 bytes -- with ``.zip.partial``
#: while it is written -- and, unpacked twice over (``<stem>/<stem>/2_dose_F1/...``), Windows'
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
    and a separator left dangling by the cut goes too: ``AB_CDEF`` with ``MCDoseF12`` leaves
    room for ``AB_``, giving ``AB_MCDoseF12``.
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
    """Field numbers whose TOPAS input exists but whose dose cube does not.

    A run reports COMPLETED once every field has *exited cleanly*, which is not the same as
    every field having written its cube: the file can be removed afterwards, or a write can
    fail without a non-zero exit.  :func:`postprocess` then sums whichever cubes it finds and
    the PLAN dose silently omits those fields -- while still describing itself as the whole
    course, which is what makes it dangerous rather than merely incomplete.

    The generated inputs are the authority for which fields the run has; :func:`_plan_scale`
    already treats them that way, so this introduces no second convention.
    """
    expected = results.run_fields(run_dir)
    return sorted(expected - {number for number, _ in field_cubes(run_dir)})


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
            plan: Dataset, beam_number: Optional[int] = None, preserve_identity: bool = False) -> Dataset:
    """Copy the clinical RTDOSE and re-identify it as *our* dose, keeping its plan reference.

    The ``ReferencedRTPlanSequence`` is inherited, so the dose points at exactly the plan the
    TPS already associates with the clinical dose.  Only its beam reference is ours: a BEAM
    dose names its own beam, whichever dose it was built from, and any other dose names none.
    A PLAN dose built from Eclipse's field-1 dose would otherwise still claim to be beam 1.

    ``what`` ("field 1", "plan") goes into the DoseComment.  A dose that keeps Eclipse's
    identity keeps its description and comment too.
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
        ds.SeriesDescription = DOSE_SERIES_DESCRIPTION
        ds.DoseComment = _dose_comment(what)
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


def _for_plan_copy(ds: Dataset, copy_of_plan: Dataset, series_uid: str, what: str) -> Dataset:
    """Turn an exported dose into the bundle's: a new object referencing the plan copy.

    Mutates ``ds`` -- it has been written as a loose file already -- rather than copying a
    cube of tens of MB.
    """
    ds.ReferencedRTPlanSequence[0].ReferencedSOPInstanceUID = copy_of_plan.SOPInstanceUID
    ds.SOPInstanceUID = generate_uid()
    ds.file_meta.MediaStorageSOPInstanceUID = ds.SOPInstanceUID
    ds.SeriesInstanceUID = series_uid
    ds.SeriesDescription = DOSE_SERIES_DESCRIPTION
    ds.DoseComment = _dose_comment(what)
    return ds




class _Bundle:
    """The Eclipse import bundle while it is written: one folder per Eclipse plan (#158).

    Everything sits in one root folder named like the zip (:func:`bundle_stem`), so the zip
    unpacks to a folder of the same name.
    """

    def __init__(self, zf: zipfile.ZipFile, stem: str, plan: Dataset, run_id: str):
        self.zf, self.stem, self.plan, self.run_id = zf, stem, plan, run_id
        #: ``(folder, Plan ID, what it holds)`` per folder, for the README.
        self.rows: List[Tuple[str, str, str]] = []

    def add_plan(self, folder: str, tag: str, what: str, holds: str, name: str, ds: Dataset) -> None:
        """One folder: a new copy of the plan, and ``ds`` referencing it.

        Each folder's dose is a series of its own: in Eclipse every folder is its own plan.
        ``what`` ("plan", "field 1") goes into the DoseComment and the plan name, ``holds``
        into the README.
        """
        copy_of_plan = plan_copy(self.plan, tag, f"{what} dose", self.run_id)
        self._write(f"{folder}/{PLAN_COPY_NAME}", copy_of_plan)
        self._write(f"{folder}/{name}", _for_plan_copy(ds, copy_of_plan, generate_uid(), what))
        self.rows.append((folder, str(copy_of_plan.RTPlanLabel), holds))

    def add_readme(self, text: str) -> None:
        # CRLF: the bundle is opened on Windows workstations.
        self.zf.writestr(f"{self.stem}/{README_NAME}", text.replace("\n", "\r\n"))

    def _write(self, name: str, ds: Dataset) -> None:
        buffer = io.BytesIO()
        ds.save_as(buffer, enforce_file_format=True)
        self.zf.writestr(f"{self.stem}/{name}", buffer.getvalue())


def _readme(run_dir: Path, plan: Dataset, fields: int, fractions: int,
            rows: List[Tuple[str, str, str]]) -> str:
    """What the bundle holds and how to import it, for whoever unpacks it."""
    width = max(len(folder) for folder, _, _ in rows)
    table = "\n".join(f"  {folder:<{width}}  {label:<{PLAN_ID_MAX}}  {holds}" for folder, label, holds in rows)
    eclipse_id = str(getattr(plan, "RTPlanLabel", "") or "PLAN")
    return f"""\
PregDos dose export for Eclipse's DICOM Import

  Study:  {run_dir.parent.name}
  Run:    {run_dir.name}
  Plan:   {eclipse_id}, {fields} field(s), {fractions} fraction(s)
  Built:  {datetime.now():%Y-%m-%d %H:%M}

Import each folder below as its own plan.  Eclipse drops field doses that come
with a plan dose for the same plan, so every folder carries its own copy of the
plan (unapproved, with new UIDs), and its dose references that copy.

  {"Folder":<{width}}  {"Plan ID":<{PLAN_ID_MAX}}  Holds
{table}

MC = Monte Carlo (TOPAS).  Doses are Gy(RBE) = physical dose x {PROTON_RBE}, for the
whole course.

Plan IDs are at most {PLAN_ID_MAX} characters, because Eclipse reserves the rest for a
running number.  To make room for the tag, the end of the Eclipse Plan ID is
cut; the plan name carries the full Plan ID and the run.

Before importing a new run of the same plan, delete the previous plans with
these Plan IDs in Eclipse.
"""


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
    for name in (PLAN_DOSE_NAME, bundle_name(run_dir)):
        if (run_dir / name).is_file():
            out.append(run_dir / name)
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
        if (run_dir / PLAN_DOSE_NAME).is_file() and (run_dir / bundle_name(run_dir)).is_file():
            return exported_files(run_dir), []

        if not field_cubes(run_dir):
            return [], []
        try:
            return postprocess(run_dir), []
        except Exception as exc:  # noqa: BLE001 - a bad DICOM must not take down the results page
            return [], [str(exc)]


def _overwritten_inputs(run_dir: Path, cubes: list[tuple[int, Path]]) -> list[str]:
    """The run's own files the export would write over, compared case-insensitively.

    A run converted with the output basename ``rtdose`` -- refused at setup now, but older runs
    may have it, and ``RTDOSE`` on a case-insensitive file system -- names its cubes
    ``rtdose_field<nn>.dcm``.  The export would replace them with scaled doses, and a rebuild
    would then scale those again (Codex review of #132).
    """
    bundle = bundle_name(run_dir)
    outputs = {f"{FIELD_DOSE_PREFIX}{number:02d}.dcm".lower() for number, _ in cubes}
    outputs |= {PLAN_DOSE_NAME.lower(), bundle.lower(), (bundle + ".partial").lower()}
    own = [path.name for _, path in cubes] + [path.name for path in results.field_inputs(run_dir).values()]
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
    # references its beam, and its plan's ID carries the number, so a cube whose number is
    # not a beam of the plan cannot be exported.  An element that is present but empty reads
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

    series_uid = generate_uid()
    written: List[Path] = []

    stem = bundle_stem(run_dir)
    bundle_path = run_dir / bundle_name(run_dir)
    partial_bundle = run_dir / (bundle_path.name + ".partial")
    zf = zipfile.ZipFile(partial_bundle, "w", compression=zipfile.ZIP_DEFLATED)
    try:
        bundle = _Bundle(zf, stem, pydicom.dcmread(plan_path), run_dir.name)
        written += _write_doses(run_dir, cubes, templates, plan, fractions, series_uid,
                                results.beam_names(plan_path), bundle)
        bundle.add_readme(_readme(run_dir, plan, len(cubes), fractions, bundle.rows))
        zf.close()
        partial_bundle.replace(bundle_path)
    finally:
        zf.close()
        partial_bundle.unlink(missing_ok=True)
    for former in _FORMER_BUNDLE_NAMES:
        (run_dir / former).unlink(missing_ok=True)
    written.append(bundle_path)
    return written


def _write_doses(run_dir: Path, cubes: List[Tuple[int, Path]], templates: List[Dataset],
                 plan: Dataset, fractions: int, series_uid: str, names: dict,
                 bundle: _Bundle) -> List[Path]:
    """Write each field dose and the plan dose, loose and into the bundle; the loose paths.

    The fields' folders and Plan IDs carry the BeamNumber, zero-padded to the widest number
    among the exported fields: ``F1``..``F9``, and ``F01``..``F12`` once a field is numbered 10
    or more.  Setup beams and unexported beams don't widen it.
    """
    written: List[Path] = []
    total: Optional[np.ndarray] = None
    cube: Optional[Dataset] = None
    width = len(str(max(number for number, _ in cubes)))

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
        n = f"{field_number:0{width}d}"
        name = names.get(field_number)
        holds = f"dose of field {field_number} (BeamNumber {field_number}" + (f', "{name}")' if name else ")")
        bundle.add_plan(f"{FIELD_DOSE_FOLDER_PREFIX}{n}", f"{FIELD_DOSE_TAG}{n}", what, holds, out.name, ds)

    # The summed cube: what clinical staff actually review, rather than field-by-field.
    assert total is not None and cube is not None
    template, is_plan_dose = _plan_template(templates, cube)
    ds = _derive(template, series_uid, "PLAN", "plan", plan, preserve_identity=is_plan_dose)
    _encode(ds, total)
    plan_out = run_dir / PLAN_DOSE_NAME
    ds.save_as(plan_out, enforce_file_format=True)
    written.append(plan_out)
    bundle.add_plan(PLAN_DOSE_FOLDER, PLAN_DOSE_TAG, "plan", "plan dose, the sum of all fields",
                    plan_out.name, ds)
    # The README lists the plan dose first, as the folders sort.
    bundle.rows.sort()
    return written
