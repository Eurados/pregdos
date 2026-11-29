import pytest
import zipfile

import numpy as np
import pydicom
import pydicom.uid  # pydicom re-exports this at runtime, but only an explicit import declares it
from pydicom.dataset import Dataset, FileMetaDataset
from pydicom.uid import ImplicitVRLittleEndian, RTDoseStorage, generate_uid

from pregdos import rtdose


def _template() -> Dataset:
    ds = Dataset()
    ds.file_meta = FileMetaDataset()
    ds.file_meta.MediaStorageSOPClassUID = RTDoseStorage
    ds.file_meta.MediaStorageSOPInstanceUID = generate_uid()
    ds.file_meta.TransferSyntaxUID = ImplicitVRLittleEndian
    ds.SOPClassUID = RTDoseStorage
    ds.SOPInstanceUID = ds.file_meta.MediaStorageSOPInstanceUID
    ds.Modality = "RTDOSE"
    ds.DoseUnits = "GY"
    ds.DoseType = "PHYSICAL"
    ds.DoseSummationType = "PLAN"
    ds.DoseGridScaling = "3e-05"
    ds.BitsAllocated = 32
    ds.BitsStored = 32
    ds.HighBit = 31
    ds.PixelRepresentation = 0
    ds.SamplesPerPixel = 1
    ds.PhotometricInterpretation = "MONOCHROME2"
    ds.Rows = 2
    ds.Columns = 2
    ds.NumberOfFrames = "1"
    ds.PixelData = np.zeros((1, 2, 2), dtype="<u4").tobytes()
    ds.is_little_endian = True
    ds.is_implicit_VR = True
    return ds


def test_encode_preserves_eclipse_pixel_contract_when_dose_fits(tmp_path):
    ds = _template()

    rtdose._encode(ds, np.array([[[0.0, 1.0], [10.0, 70.0]]], dtype=np.float64))

    assert ds.DoseGridScaling == "3e-05"
    assert ds.BitsAllocated == 32
    assert ds.BitsStored == 32
    assert ds.HighBit == 31
    assert ds.pixel_array.dtype == np.uint32
    assert ds.pixel_array.max() == round(70.0 / 3e-05)

    out = tmp_path / "dose.dcm"
    ds.save_as(out, enforce_file_format=True)
    reread = pydicom.dcmread(out)
    assert reread.file_meta.TransferSyntaxUID == ImplicitVRLittleEndian
    assert reread.is_implicit_VR


def test_encode_writes_valid_ds_scaling_when_template_scaling_would_overflow():
    ds = _template()
    ds.BitsAllocated = 16
    ds.BitsStored = 16
    ds.HighBit = 15
    ds.PixelData = np.zeros((1, 2, 2), dtype="<u2").tobytes()

    rtdose._encode(ds, np.array([[[0.0, 1.0], [10.0, 70.0]]], dtype=np.float64))

    assert len(str(ds.DoseGridScaling)) <= 16
    assert ds.BitsAllocated == 16
    assert ds.BitsStored == 16
    assert ds.HighBit == 15
    assert ds.pixel_array.dtype == np.uint16
    assert ds.pixel_array.max() <= 2**16 - 1


def test_postprocess_refuses_a_run_that_is_short_a_cube(tmp_path):
    """Summing what happens to be there would yield a plausible-looking dose that is not the
    whole course, which is worse than no export at all."""
    for n in (1, 2, 3):
        (tmp_path / f"topas_field{n:02d}.txt").write_text("input")
    (tmp_path / "topas_field02.dcm").write_bytes(b"cube")

    with pytest.raises(rtdose.RTDoseError, match=r"field\(s\) 1, 3 produced no dose cube"):
        rtdose.postprocess(tmp_path)


def test_ensure_dose_export_turns_the_refusal_into_a_warning(tmp_path):
    """The web layer must get a message, not a traceback."""
    (tmp_path / "topas_field01.txt").write_text("input")
    (tmp_path / "topas_field02.txt").write_text("input")
    (tmp_path / "topas_field01.dcm").write_bytes(b"cube")

    paths, warnings = rtdose.ensure_dose_export(tmp_path)

    assert paths == []
    assert len(warnings) == 1 and "produced no dose cube" in warnings[0]


def test_unpadded_cubes_from_dicomexport_before_2_still_match_their_fields(tmp_path):
    """dicomexport < 2.0 wrote topas_field2.dcm for topas_field02.txt, and runs made with it are
    still on disk.  The number is parsed, so both spellings key on the same field (#129)."""
    for n in (1, 2):
        (tmp_path / f"topas_field{n:02d}.txt").write_text("input")
        (tmp_path / f"topas_field{n}.dcm").write_bytes(b"cube")

    assert [n for n, _ in rtdose.field_cubes(tmp_path)] == [1, 2]
    assert rtdose.missing_field_cubes(tmp_path) == []


def test_zero_padded_cubes_are_matched_to_their_fields(tmp_path):
    """dicomexport >= 2.0 names the cube like its input: topas_field02.txt -> topas_field02.dcm."""
    for n in (1, 2, 10):
        (tmp_path / f"topas_field{n:02d}.txt").write_text("input")
        (tmp_path / f"topas_field{n:02d}.dcm").write_bytes(b"cube")

    assert [n for n, _ in rtdose.field_cubes(tmp_path)] == [1, 2, 10]
    assert rtdose.missing_field_cubes(tmp_path) == []


def test_missing_field_cubes_names_the_fields_that_did_not(tmp_path):
    """The inputs say which fields the run has; the cubes say which ones produced dose."""
    for n in (1, 2, 3):
        (tmp_path / f"topas_field{n:02d}.txt").write_text("input")
    (tmp_path / "topas_field02.dcm").write_bytes(b"cube")

    assert rtdose.missing_field_cubes(tmp_path) == [1, 3]


def test_missing_field_cubes_ignores_the_mask_prepass_input(tmp_path):
    """structure_mask_prepass.txt is a TOPAS input but not a field, and has no cube of its own."""
    (tmp_path / "topas_field01.txt").write_text("input")
    (tmp_path / "topas_field01.dcm").write_bytes(b"cube")
    (tmp_path / "structure_mask_prepass.txt").write_text("prepass")

    assert rtdose.missing_field_cubes(tmp_path) == []


def test_plan_derive_can_preserve_eclipse_identity():
    template = _template()
    template.SeriesInstanceUID = "1.2.3.4"
    original_sop = template.SOPInstanceUID
    original_media_sop = template.file_meta.MediaStorageSOPInstanceUID

    ds = rtdose._derive(
        template,
        series_uid=generate_uid(),
        summation="PLAN",
        what="plan",
        plan=Dataset(),
        preserve_identity=True,
    )

    assert ds.SOPInstanceUID == original_sop
    assert ds.file_meta.MediaStorageSOPInstanceUID == original_media_sop
    assert ds.SeriesInstanceUID == "1.2.3.4"
    assert "DoseComment" not in ds


# --- Choosing the clinical template for each exported dose (#125) -----------------------------
#
# An Eclipse export holds either a plan dose or one dose per field.  Each output is built from
# the matching one, and a plan dose built from a field dose must neither reference that beam
# nor carry that dose's identity, or Eclipse would take it for that field.

PLAN_UID = "1.2.826.0.1.3680043.8.498.1"


def _clinical(beam=None, instance=1, plan_uid=PLAN_UID, position=(0.0, 0.0, 0.0)) -> Dataset:
    """An Eclipse RTDOSE: a field dose for ``beam``, or the plan dose if ``beam`` is None."""
    ds = _template()
    ds.SeriesInstanceUID = generate_uid()
    ds.InstanceNumber = instance
    ds.ImagePositionPatient = list(position)
    ds.ImageOrientationPatient = [1, 0, 0, 0, 1, 0]
    ds.PixelSpacing = [1, 1]
    ds.GridFrameOffsetVector = [0]
    ref_plan = Dataset()
    ref_plan.ReferencedSOPClassUID = "1.2.840.10008.5.1.4.1.1.481.8"
    ref_plan.ReferencedSOPInstanceUID = plan_uid
    group = Dataset()
    group.ReferencedFractionGroupNumber = 1
    if beam is not None:
        ds.DoseSummationType = "BEAM"
        ref_beam = Dataset()
        ref_beam.ReferencedBeamNumber = beam
        group.ReferencedBeamSequence = [ref_beam]
    ref_plan.ReferencedFractionGroupSequence = [group]
    ds.ReferencedRTPlanSequence = [ref_plan]
    return ds


def _study(tmp_path, monkeypatch, clinical, beams=(1, 2), plan_beams=None):
    """A study with an RTPLAN, the given clinical RTDOSEs, and a finished run of ``beams``.

    The plan has ``plan_beams`` (default: ``beams``), e.g. a setup beam that was not exported.
    """
    dicom, run = tmp_path / "dicom", tmp_path / "run"
    dicom.mkdir()
    run.mkdir()
    plan = Dataset()
    plan.file_meta = FileMetaDataset()
    plan.file_meta.MediaStorageSOPClassUID = pydicom.uid.RTIonPlanStorage
    plan.file_meta.MediaStorageSOPInstanceUID = pydicom.uid.UID(PLAN_UID)
    plan.file_meta.TransferSyntaxUID = ImplicitVRLittleEndian
    plan.SOPClassUID = plan.file_meta.MediaStorageSOPClassUID
    plan.SOPInstanceUID = PLAN_UID
    plan.SeriesInstanceUID = generate_uid()
    plan.RTPlanLabel = "Brain_fin2"
    plan.ApprovalStatus = "APPROVED"
    plan.ReviewDate = "20240227"
    plan.ReviewTime = "120000"
    plan.ReviewerName = "Reviewer^Clinical"
    group = Dataset()
    group.FractionGroupNumber = 1
    group.NumberOfFractionsPlanned = 1
    plan.FractionGroupSequence = [group]
    beam_items = []
    for number in plan_beams or beams:
        beam = Dataset()
        beam.BeamNumber = number
        beam.BeamName = f"F{number}"
        beam_items.append(beam)
    plan.IonBeamSequence = beam_items
    plan.save_as(dicom / "RN.plan.dcm", enforce_file_format=True)
    for i, ds in enumerate(clinical):
        ds.save_as(dicom / f"RD.{i}.dcm", enforce_file_format=True)
    for number in beams:
        (run / f"topas_field{number:02d}.txt").write_text("input")
        cube = _clinical()
        cube.PixelData = np.full((1, 2, 2), number, dtype="<u4").tobytes()
        cube.save_as(run / f"topas_field{number:02d}.dcm", enforce_file_format=True)
    monkeypatch.setattr(rtdose, "_plan_scale", lambda run_dir, field_number: 1.0)
    return run


def _exported(run):
    rtdose.postprocess(run)
    fields = {int(p.stem[-2:]): pydicom.dcmread(p) for p in sorted(run.glob("rtdose_field*.dcm"))}
    return fields, pydicom.dcmread(run / rtdose.PLAN_DOSE_NAME)


def test_field_doses_only_plan_dose_neither_references_a_beam_nor_borrows_an_identity(tmp_path, monkeypatch):
    """The bug #125 exposed: the plan dose was built from Eclipse's field-1 dose and kept both
    its beam reference and its SOP Instance UID."""
    clinical = [_clinical(beam=1, instance=11), _clinical(beam=2, instance=12)]
    fields, plan = _exported(_study(tmp_path, monkeypatch, clinical))

    assert plan.DoseSummationType == "PLAN"
    assert rtdose._beam_references(plan) == ()
    assert plan.ReferencedRTPlanSequence[0].ReferencedSOPInstanceUID == PLAN_UID
    assert plan.SOPInstanceUID not in {ds.SOPInstanceUID for ds in clinical}
    assert plan.SeriesInstanceUID not in {ds.SeriesInstanceUID for ds in clinical}
    assert plan.SeriesInstanceUID == fields[1].SeriesInstanceUID
    assert "PregDos" in plan.DoseComment
    # The sum of both fields, to within half the template's dose step.
    np.testing.assert_allclose(plan.pixel_array * float(plan.DoseGridScaling), 3 * 3e-05 * 1.1, atol=1.5e-05)


def test_each_field_dose_is_built_from_eclipses_dose_for_that_beam(tmp_path, monkeypatch):
    clinical = [_clinical(beam=2, instance=12), _clinical(beam=1, instance=11)]
    fields, _ = _exported(_study(tmp_path, monkeypatch, clinical))

    for number in (1, 2):
        assert fields[number].InstanceNumber == 10 + number
        assert rtdose._beam_references(fields[number]) == (number,)
        assert fields[number].DoseSummationType == "BEAM"


def test_plan_dose_study_keeps_eclipses_plan_dose_identity(tmp_path, monkeypatch):
    """Unchanged from before #125: built from Eclipse's own plan dose, the plan dose keeps it."""
    clinical = [_clinical(instance=10)]
    fields, plan = _exported(_study(tmp_path, monkeypatch, clinical))

    assert plan.SOPInstanceUID == clinical[0].SOPInstanceUID
    assert plan.SeriesInstanceUID == clinical[0].SeriesInstanceUID
    assert rtdose._beam_references(plan) == ()
    for number in (1, 2):
        assert rtdose._beam_references(fields[number]) == (number,)
        assert fields[number].SOPInstanceUID != clinical[0].SOPInstanceUID


def test_with_both_the_plan_dose_comes_from_the_plan_dose_and_fields_from_field_doses(tmp_path, monkeypatch):
    clinical = [_clinical(beam=1, instance=11), _clinical(instance=10), _clinical(beam=2, instance=12)]
    fields, plan = _exported(_study(tmp_path, monkeypatch, clinical))

    assert plan.InstanceNumber == 10 and plan.SOPInstanceUID == clinical[1].SOPInstanceUID
    assert [fields[n].InstanceNumber for n in (1, 2)] == [11, 12]


def test_doses_of_another_plan_are_not_templates(tmp_path, monkeypatch):
    clinical = [_clinical(beam=1, instance=99, plan_uid="1.2.3.999"), _clinical(beam=1, instance=11)]
    fields, plan = _exported(_study(tmp_path, monkeypatch, clinical, beams=(1,)))

    assert fields[1].InstanceNumber == 11
    assert plan.InstanceNumber == 11


def test_a_dose_on_another_grid_is_not_a_template(tmp_path, monkeypatch):
    clinical = [_clinical(beam=1, instance=11, position=(5.0, 0.0, 0.0)), _clinical(beam=2, instance=12)]
    fields, plan = _exported(_study(tmp_path, monkeypatch, clinical))

    assert fields[1].InstanceNumber == 12            # borrowed, but still beam 1
    assert rtdose._beam_references(fields[1]) == (1,)
    assert plan.InstanceNumber == 12


def test_no_dose_on_the_cubes_grid_is_refused(tmp_path, monkeypatch):
    clinical = [_clinical(beam=1, position=(5.0, 0.0, 0.0))]
    run = _study(tmp_path, monkeypatch, clinical, beams=(1,))

    with pytest.raises(rtdose.RTDoseError, match="dose grid of field 1"):
        rtdose.postprocess(run)


def test_grids_match_despite_topas_shorter_positions():
    """TOPAS writes -149.707031 where Eclipse wrote -149.7070313: the same grid."""
    eclipse = _clinical(position=(-149.7070313, -261.7929688, -139.0))
    topas = _clinical(position=(-149.707031, -261.793, -139.0))

    assert rtdose._same_grid(eclipse, topas)


# --- The Eclipse import bundle: one folder per Eclipse plan (#125, #158) ---------------------
#
# Eclipse's DICOM Import refuses the clinical RTPLAN ("the plan already exists"), drops field
# doses that come with a plan dose for the same plan, and refuses field doses for a plan that
# has a plan dose.  So each folder carries its own copy of the plan and one dose referencing
# it.  The loose files keep referencing the clinical plan, for Import Dosegrid.

def _members(run) -> list[str]:
    """Every name in the bundle, below its one root folder."""
    stem = rtdose.bundle_stem(run)
    with zipfile.ZipFile(run / rtdose.bundle_name(run)) as zf:
        names = zf.namelist()
    assert names and all(name.startswith(stem + "/") for name in names)
    return [name.removeprefix(stem + "/") for name in names]


def _bundle(run) -> dict[str, Dataset]:
    """The bundle's DICOM files, by their names below its one root folder."""
    stem = rtdose.bundle_stem(run)
    with zipfile.ZipFile(run / rtdose.bundle_name(run)) as zf:
        return {name: pydicom.dcmread(zf.open(f"{stem}/{name}"))
                for name in _members(run) if name.endswith(".dcm")}


def _readme(run) -> str:
    with zipfile.ZipFile(run / rtdose.bundle_name(run)) as zf:
        return zf.read(f"{rtdose.bundle_stem(run)}/{rtdose.README_NAME}").decode()


def test_bundle_has_one_folder_per_eclipse_plan(tmp_path, monkeypatch):
    clinical = [_clinical(beam=1), _clinical(beam=2)]
    run = _study(tmp_path, monkeypatch, clinical)
    loose_fields, loose_plan = _exported(run)
    bundle = _bundle(run)

    assert sorted(_members(run)) == [
        "1_dose_plan/rtdose_plan.dcm", "1_dose_plan/rtplan.dcm",
        "2_dose_F1/rtdose_field01.dcm", "2_dose_F1/rtplan.dcm",
        "2_dose_F2/rtdose_field02.dcm", "2_dose_F2/rtplan.dcm",
        "README.txt",
    ]
    folders = {"1_dose_plan": "rtdose_plan.dcm", "2_dose_F1": "rtdose_field01.dcm",
               "2_dose_F2": "rtdose_field02.dcm"}
    copies = {folder: bundle[f"{folder}/rtplan.dcm"] for folder in folders}
    doses = {folder: bundle[f"{folder}/{name}"] for folder, name in folders.items()}

    # Every folder is a plan of its own: its own copy, and its dose references that copy.
    assert len({ds.SOPInstanceUID for ds in copies.values()}) == 3
    assert PLAN_UID not in {ds.SOPInstanceUID for ds in copies.values()}
    for folder in folders:
        assert copies[folder].file_meta.MediaStorageSOPInstanceUID == copies[folder].SOPInstanceUID
        assert [int(b.BeamNumber) for b in copies[folder].IonBeamSequence] == [1, 2]
        assert doses[folder].ReferencedRTPlanSequence[0].ReferencedSOPInstanceUID == copies[folder].SOPInstanceUID
    assert len({ds.SeriesInstanceUID for ds in doses.values()}) == 3

    assert rtdose._beam_references(doses["2_dose_F1"]) == (1,)
    assert rtdose._beam_references(doses["2_dose_F2"]) == (2,)
    assert rtdose._beam_references(doses["1_dose_plan"]) == ()
    assert doses["1_dose_plan"].DoseSummationType == "PLAN"

    # New objects, not the loose ones again: Eclipse would take them for the same doses.
    loose = [*loose_fields.values(), loose_plan]
    assert not {ds.SOPInstanceUID for ds in doses.values()} & {ds.SOPInstanceUID for ds in loose}
    assert {ds.ReferencedRTPlanSequence[0].ReferencedSOPInstanceUID for ds in loose} == {PLAN_UID}
    np.testing.assert_array_equal(doses["1_dose_plan"].pixel_array, loose_plan.pixel_array)


def test_bundle_is_named_after_the_study_and_run_and_unpacks_to_that_name(tmp_path, monkeypatch):
    study = tmp_path / "PT2_PCSV3_2"
    study.mkdir()
    run = _study(study, monkeypatch, [_clinical(beam=1), _clinical(beam=2)])
    run = run.rename(study / "run_20261127_234016")

    paths = rtdose.postprocess(run)

    assert paths[-1] == run / "PT2_PCSV3_2__run_20261127_234016_rtdose.zip"
    with zipfile.ZipFile(paths[-1]) as zf:
        assert {name.split("/")[0] for name in zf.namelist()} == {"PT2_PCSV3_2__run_20261127_234016_rtdose"}


def test_a_long_study_name_is_cut_so_the_bundle_can_still_be_written(tmp_path, monkeypatch):
    """Study names have no length cap; 220 characters gave a .zip.partial name past the file
    system's 255 bytes, and the export failed with ENAMETOOLONG (Codex review of #158)."""
    study = tmp_path / ("S" * 219 + "_x")
    study.mkdir()
    run = _study(study, monkeypatch, [_clinical(beam=1), _clinical(beam=2)])
    run = run.rename(study / "run_20261127_234016")

    paths = rtdose.postprocess(run)

    assert paths[-1].name == "S" * rtdose.BUNDLE_STUDY_MAX + "__run_20261127_234016_rtdose.zip"
    assert len(paths[-1].name + ".partial") < 255
    assert "1_dose_plan/rtplan.dcm" in _members(run)


def test_plan_copies_are_new_unapproved_plans_with_tagged_ids(tmp_path, monkeypatch):
    run = _study(tmp_path, monkeypatch, [_clinical(beam=1), _clinical(beam=2)])
    rtdose.postprocess(run)
    clinical_plan = pydicom.dcmread(tmp_path / "dicom" / "RN.plan.dcm")
    bundle = _bundle(run)

    # Brain_fin2 is cut to make room for the tag within 13 characters; the dangling _ goes too.
    assert [bundle[f"{f}/rtplan.dcm"].RTPlanLabel for f in ("1_dose_plan", "2_dose_F1", "2_dose_F2")] \
        == ["Brain_MCDose", "Brai_MCDoseF1", "Brai_MCDoseF2"]
    assert bundle["1_dose_plan/rtplan.dcm"].RTPlanName == "PregDos plan dose, Brain_fin2, run"
    assert bundle["2_dose_F2/rtplan.dcm"].RTPlanName == "PregDos field 2 dose, Brain_fin2, run"
    for folder in ("1_dose_plan", "2_dose_F1"):
        copy_of_plan = bundle[f"{folder}/rtplan.dcm"]
        assert copy_of_plan.SeriesInstanceUID != clinical_plan.SeriesInstanceUID
        assert copy_of_plan.ApprovalStatus == "UNAPPROVED"
        for keyword in ("ReviewDate", "ReviewTime", "ReviewerName"):
            assert keyword not in copy_of_plan


@pytest.mark.parametrize("eclipse_id, tag, expected", [
    ("SW_PcsV3", "MCDose", "SW_Pcs_MCDose"),
    ("SW_PcsV3", "MCDoseF1", "SW_P_MCDoseF1"),
    ("Wendi", "MCDose", "Wendi_MCDose"),
    ("AB_CDEF", "MCDoseF12", "AB_MCDoseF12"),        # the cut leaves "AB_"; the _ goes
    ("", "MCDose", "PLAN_MCDose"),
])
def test_plan_id_keeps_the_tag_whole_within_eclipses_thirteen_characters(eclipse_id, tag, expected):
    assert rtdose.plan_id(eclipse_id, tag) == expected
    assert len(expected) <= rtdose.PLAN_ID_MAX == 13


def test_a_tag_that_leaves_no_room_is_refused():
    with pytest.raises(rtdose.RTDoseError, match="no room"):
        rtdose.plan_id("Brain", "MCDoseF12345")


def test_the_longest_plan_name_fits_dicom_lo():
    name = rtdose._plan_name("field 12 dose", "SixteenCharsLong", "run_20261127_234016_2")
    assert len(name) <= 64 and name.endswith("run_20261127_234016_2")


def test_field_numbers_are_padded_only_when_a_field_number_has_two_digits(tmp_path, monkeypatch):
    run = _study(tmp_path, monkeypatch, [_clinical(beam=1), _clinical(beam=12)], beams=(1, 12))
    rtdose.postprocess(run)
    bundle = _bundle(run)

    assert bundle["2_dose_F01/rtplan.dcm"].RTPlanLabel == "Bra_MCDoseF01"
    assert bundle["2_dose_F12/rtplan.dcm"].RTPlanLabel == "Bra_MCDoseF12"


def test_a_beam_that_was_not_exported_does_not_widen_the_field_numbers(tmp_path, monkeypatch):
    """A setup beam numbered 10 must not turn three treatment fields into F01..F03."""
    run = _study(tmp_path, monkeypatch, [_clinical(beam=1), _clinical(beam=2)], plan_beams=(1, 2, 10))
    rtdose.postprocess(run)

    assert {name.split("/")[0] for name in _bundle(run) if name.startswith("2_dose_F")} == {"2_dose_F1", "2_dose_F2"}


def test_a_cube_numbered_like_no_beam_of_the_plan_is_refused(tmp_path, monkeypatch):
    """Its dose could reference no beam, and its plan's ID would name a field the plan lacks."""
    run = _study(tmp_path, monkeypatch, [_clinical(beam=1), _clinical(beam=2)], plan_beams=(1,))

    with pytest.raises(rtdose.RTDoseError, match=r"field\(s\) 2 have no beam"):
        rtdose.postprocess(run)


def test_readme_names_every_folder_and_its_plan_id(tmp_path, monkeypatch):
    run = _study(tmp_path, monkeypatch, [_clinical(beam=1), _clinical(beam=2)])
    rtdose.postprocess(run)
    readme = _readme(run)

    assert "\r\n" in readme
    for folder, label in (("1_dose_plan", "Brain_MCDose"), ("2_dose_F1", "Brai_MCDoseF1"),
                          ("2_dose_F2", "Brai_MCDoseF2")):
        assert any(folder in line and label in line for line in readme.splitlines())
    assert "13 characters" in readme
    assert "delete the previous plans" in readme


def test_no_exported_dose_carries_eclipses_dvhs(tmp_path, monkeypatch):
    """Eclipse's DVHs describe Eclipse's dose; Eclipse ignores DVHs on import anyway."""
    clinical = [_clinical(beam=1), _clinical(beam=2), _clinical()]
    for ds in clinical:
        dvh = Dataset()
        dvh.DVHType = "CUMULATIVE"
        ds.DVHSequence = [dvh]
        ds.DVHNormalizationDoseValue = "1.0"
    run = _study(tmp_path, monkeypatch, clinical)
    fields, plan = _exported(run)

    doses = [*fields.values(), plan, *(ds for name, ds in _bundle(run).items() if "rtdose_" in name)]
    assert len(doses) == 6
    for ds in doses:
        assert "DVHSequence" not in ds and "DVHNormalizationDoseValue" not in ds


def test_bundle_plan_dose_is_new_even_where_the_loose_one_keeps_eclipses_identity(tmp_path, monkeypatch):
    clinical = [_clinical()]
    run = _study(tmp_path, monkeypatch, clinical)
    _, loose_plan = _exported(run)
    bundled_plan = _bundle(run)["1_dose_plan/rtdose_plan.dcm"]

    assert loose_plan.SOPInstanceUID == clinical[0].SOPInstanceUID
    assert bundled_plan.SOPInstanceUID != clinical[0].SOPInstanceUID
    assert "PregDos" in bundled_plan.DoseComment


@pytest.mark.parametrize("former", ["rtdose_eclipse_import.zip", "rtdose_plan_eclipse_import.zip"])
def test_an_export_by_an_earlier_pregdos_is_built_again(tmp_path, monkeypatch, former):
    """A run exported with the flat bundle of #125, or the two-file one before it, has the plan
    dose and the old bundle; asking for the export again must give it the folder layout, and
    not leave the old bundle behind."""
    run = _study(tmp_path, monkeypatch, [_clinical(beam=1), _clinical(beam=2)])
    (run / rtdose.PLAN_DOSE_NAME).write_bytes(b"old plan dose")
    (run / former).write_bytes(b"PK old bundle")

    paths, warnings = rtdose.ensure_dose_export(run)

    assert warnings == []
    assert run / rtdose.bundle_name(run) in paths
    assert not (run / former).exists()
    assert "1_dose_plan/rtplan.dcm" in _bundle(run)


def test_a_failed_export_leaves_no_bundle(tmp_path, monkeypatch):
    """The bundle's presence is what says the export finished, so a half-written one must not
    remain under its name."""
    run = _study(tmp_path, monkeypatch, [_clinical(beam=1), _clinical(beam=2)])

    def broken(*args, **kwargs):
        raise rtdose.RTDoseError("cube unreadable")
    monkeypatch.setattr(rtdose, "_write_doses", broken)

    with pytest.raises(rtdose.RTDoseError):
        rtdose.postprocess(run)
    assert not (run / rtdose.bundle_name(run)).exists()
    assert not list(run.glob("*.partial"))


def test_import_identity_names_every_plan_the_import_creates(tmp_path, monkeypatch):
    run = _study(tmp_path, monkeypatch, [_clinical(beam=1), _clinical(beam=2)])
    assert rtdose.import_identity(run) is None          # built on first download only

    rtdose.postprocess(run)
    bundle = _bundle(run)

    assert rtdose.import_identity(run) == [
        {"folder": folder, "plan_label": label, "plan_uid": str(bundle[f"{folder}/rtplan.dcm"].SOPInstanceUID)}
        for folder, label in (("1_dose_plan", "Brain_MCDose"), ("2_dose_F1", "Brai_MCDoseF1"),
                              ("2_dose_F2", "Brai_MCDoseF2"))
    ]


def test_import_identity_survives_a_bundle_it_cannot_read(tmp_path):
    """Called on every render of a finished run, so a truncated export has to degrade to
    "nothing to show" rather than take the results page down."""
    (tmp_path / rtdose.bundle_name(tmp_path)).write_bytes(b"not a zip at all")

    assert rtdose.import_identity(tmp_path) is None


def test_every_dose_is_named_for_all_and_says_which_it_is(tmp_path, monkeypatch):
    """A TPS shows a series by one description; it named the series after field 1 (#125)."""
    run = _study(tmp_path, monkeypatch, [_clinical(beam=1), _clinical(beam=2)])
    fields, plan = _exported(run)
    bundle = _bundle(run)

    assert len({ds.SeriesInstanceUID for ds in (fields[1], fields[2], plan)}) == 1
    for doses in ([fields[1], fields[2], plan],
                  [bundle["2_dose_F1/rtdose_field01.dcm"], bundle["2_dose_F2/rtdose_field02.dcm"],
                   bundle["1_dose_plan/rtdose_plan.dcm"]]):
        assert {ds.SeriesDescription for ds in doses} == {rtdose.DOSE_SERIES_DESCRIPTION}
        assert [ds.DoseComment.split(":")[0] for ds in doses] == [
            "PregDos/TOPAS field 1", "PregDos/TOPAS field 2", "PregDos/TOPAS plan"]


def test_dose_comment_fits_dicom_lo():
    assert len(rtdose._dose_comment("field 99")) <= 64


def test_two_simultaneous_exports_build_once_and_leave_a_sound_bundle(tmp_path, monkeypatch):
    """Two first downloads at once used to write the same files and corrupt the bundle (Codex
    review of #132).  The second now waits for the first and finds the export done."""
    import threading
    import time

    run = _study(tmp_path, monkeypatch, [_clinical(beam=1), _clinical(beam=2)])
    calls = []
    real = rtdose.postprocess

    def slow_postprocess(run_dir):
        calls.append(threading.get_ident())
        time.sleep(0.2)                      # long enough for the other request to arrive
        return real(run_dir)
    monkeypatch.setattr(rtdose, "postprocess", slow_postprocess)

    outcomes = []
    threads = [threading.Thread(target=lambda: outcomes.append(rtdose.ensure_dose_export(run)))
               for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(calls) == 1
    assert [warnings for _, warnings in outcomes] == [[], []]
    with zipfile.ZipFile(run / rtdose.bundle_name(run)) as zf:
        assert zf.testzip() is None
    assert not list(run.glob("*.partial"))


def test_a_custom_basename_is_exported_too(tmp_path, monkeypatch):
    """Cubes and inputs named by the setup page's output basename, not topas_."""
    run = _study(tmp_path, monkeypatch, [_clinical(beam=1), _clinical(beam=2)])
    for path in list(run.glob("topas_field*")):
        path.rename(path.with_name("check" + path.name.removeprefix("topas")))

    fields, plan = _exported(run)

    assert sorted(fields) == [1, 2]
    assert [n for n, _ in rtdose.field_cubes(run)] == [1, 2]
    assert rtdose.missing_field_cubes(run) == []


def test_the_exports_own_files_are_never_taken_for_cubes(tmp_path):
    """`*_field01.dcm` would match rtdose_field01.dcm; cubes are found from the inputs."""
    (tmp_path / "topas_field01.txt").write_text("input")
    (tmp_path / "rtdose_field01.dcm").write_bytes(b"export")
    assert rtdose.field_cubes(tmp_path) == []
    assert rtdose.missing_field_cubes(tmp_path) == [1]


@pytest.mark.parametrize("basename", ["rtdose", "RTDOSE"])
def test_a_run_named_like_the_export_is_refused_before_anything_is_written(tmp_path, monkeypatch, basename):
    """The regression: a run converted with the basename rtdose (allowed before it was
    reserved) had its raw cubes overwritten by the export's scaled doses."""
    run = _study(tmp_path, monkeypatch, [_clinical(beam=1), _clinical(beam=2)])
    for path in list(run.glob("topas_field*")):
        path.rename(path.with_name(basename + path.name.removeprefix("topas")))
    before = {p.name: p.read_bytes() for p in run.iterdir()}

    paths, warnings = rtdose.ensure_dose_export(run)

    assert paths == []
    assert len(warnings) == 1 and "would overwrite them" in warnings[0]
    assert {p.name: p.read_bytes() for p in run.iterdir() if not p.name.startswith(".")} == before


# --- LET (#155) ------------------------------------------------------------------------------
#
# dicomexport >= 2.1 scores LET next to the dose (``--dlet``, ``--tlet``): ``Sc/LETd`` and
# ``Sc/LETt`` in the field's input, written by TOPAS as ``<input stem>_LETd.dcm``.  The export
# adds each as plans of their own, in keV/um stored as "Gy": no RBE, no plan scaling.

#: The scorer lines dicomexport 2.1.0rc1 writes with --dlet --tlet, as far as the export reads them.
_LET_SCORERS = {
    "LETd": 's:Sc/LETd/Quantity                   = "ProtonLET"\ns:Sc/LETd/WeightBy                   = "Dose"\n',
    "LETt": 's:Sc/LETt/Quantity                   = "ProtonLET"\ns:Sc/LETt/WeightBy                   = "Track"\n',
}


def _cube(path, values, scaling="3e-05"):
    """A TOPAS cube on the 2x2 test grid, ``values`` as stored pixel values."""
    cube = _clinical()
    cube.DoseGridScaling = scaling
    cube.PixelData = np.asarray(values, dtype="<u4").reshape(1, 2, 2).tobytes()
    cube.save_as(path, enforce_file_format=True)


def _with_let(run, let, scorers=("LETd", "LETt"), fields=None):
    """Ask ``fields`` (default: all) for ``scorers`` in their inputs, and write the LET cubes.

    ``let`` maps a field number to its LET in keV/um, a number or four values, stored at
    1e-3 keV/um per unit.  A field missing from ``let`` asks for the LET but gets no cube.
    """
    for topas_input in sorted(run.glob("topas_field*.txt")):
        number = int(topas_input.stem[-2:])
        if fields is not None and number not in fields:
            continue
        topas_input.write_text("input\n" + "".join(_LET_SCORERS[s] for s in scorers))
        if number in let:
            values = np.broadcast_to(np.asarray(let[number], dtype=float), (4,))
            for scorer in scorers:
                _cube(run / f"{topas_input.stem}_{scorer}.dcm", np.rint(values * 1000), scaling="0.001")
    return run


def _let_of(ds) -> np.ndarray:
    return ds.pixel_array.astype(float).ravel() * float(ds.DoseGridScaling)


def test_a_field_let_is_exported_as_it_was_scored_with_no_rbe_and_no_plan_scaling(tmp_path, monkeypatch):
    run = _with_let(_study(tmp_path, monkeypatch, [_clinical(beam=1), _clinical(beam=2)]), {1: 2.5, 2: 4.0})
    monkeypatch.setattr(rtdose, "_plan_scale", lambda run_dir, field_number: 7.0)

    rtdose.postprocess(run)

    for kind, prefix in (("dLET", "rtdose_dlet_field"), ("tLET", "rtdose_tlet_field")):
        for number, value in ((1, 2.5), (2, 4.0)):
            ds = pydicom.dcmread(run / f"{prefix}{number:02d}.dcm")
            np.testing.assert_allclose(_let_of(ds), value, atol=1e-4)
            assert ds.DoseSummationType == "BEAM"
            assert rtdose._beam_references(ds) == (number,)
            assert ds.DoseUnits == "GY" and ds.DoseType == "PHYSICAL"
            assert ds.SeriesDescription == rtdose.LET_SERIES_DESCRIPTION
            assert ds.DoseComment == f"PregDos/TOPAS field {number} {kind}: keV/um shown as Gy, not dose"
            assert "RBE" not in ds.DoseComment
            assert ds.ReferencedRTPlanSequence[0].ReferencedSOPInstanceUID == PLAN_UID
    # The dose is scaled as before, and the LET cubes are not doses.
    assert [n for n, _ in rtdose.field_cubes(run)] == [1, 2]
    dose = pydicom.dcmread(run / "rtdose_field01.dcm")
    np.testing.assert_allclose(_let_of(dose), 3e-05 * 7.0 * 1.1, atol=1.5e-05)   # half a dose step


@pytest.mark.parametrize("pixels, lets, expected", [
    ((1, 1), (1.0, 3.0), 2.0),       # equal doses: the plain mean
    ((3, 1), (1.0, 3.0), 1.5),       # 3:1, weighted to the first field
])
def test_plan_dlet_is_the_dose_weighted_mean_of_the_fields(tmp_path, monkeypatch, pixels, lets, expected):
    run = _study(tmp_path, monkeypatch, [_clinical(beam=1), _clinical(beam=2)])
    for number, pixel in zip((1, 2), pixels):
        _cube(run / f"topas_field{number:02d}.dcm", [pixel] * 4)
    _with_let(run, dict(zip((1, 2), lets)), scorers=("LETd",))

    rtdose.postprocess(run)

    plan = pydicom.dcmread(run / "rtdose_dlet_plan.dcm")
    np.testing.assert_allclose(_let_of(plan), expected, atol=1e-4)
    assert plan.DoseSummationType == "PLAN"
    assert rtdose._beam_references(plan) == ()
    assert plan.DoseComment == "PregDos/TOPAS plan dLET: keV/um shown as Gy, not dose"


def test_plan_dlet_weights_by_each_fields_own_plan_scaling(tmp_path, monkeypatch):
    """The fields' scalings differ, so they weight the mean; the RBE and fractions cancel."""
    run = _with_let(_study(tmp_path, monkeypatch, [_clinical(beam=1), _clinical(beam=2)]),
                    {1: 1.0, 2: 3.0}, scorers=("LETd",))
    for number in (1, 2):
        _cube(run / f"topas_field{number:02d}.dcm", [1] * 4)
    monkeypatch.setattr(rtdose, "_plan_scale", lambda run_dir, field_number: 3.0 if field_number == 1 else 1.0)

    rtdose.postprocess(run)

    np.testing.assert_allclose(_let_of(pydicom.dcmread(run / "rtdose_dlet_plan.dcm")), 1.5, atol=1e-4)


def test_the_plan_dlet_never_takes_eclipses_plan_dose_identity(tmp_path, monkeypatch):
    clinical = [_clinical()]                     # Eclipse's plan dose: the loose plan dose keeps its UID
    run = _with_let(_study(tmp_path, monkeypatch, clinical), {1: 2.0, 2: 2.0}, scorers=("LETd",))

    rtdose.postprocess(run)

    plan_dlet = pydicom.dcmread(run / "rtdose_dlet_plan.dcm")
    assert pydicom.dcmread(run / rtdose.PLAN_DOSE_NAME).SOPInstanceUID == clinical[0].SOPInstanceUID
    assert plan_dlet.SOPInstanceUID != clinical[0].SOPInstanceUID
    assert plan_dlet.SeriesDescription == rtdose.LET_SERIES_DESCRIPTION


def test_let_is_masked_where_the_dose_is_low(tmp_path, monkeypatch):
    """Below 2 % of the maximum dose, the few protons scored make the LET noise."""
    run = _study(tmp_path, monkeypatch, [_clinical(beam=1), _clinical(beam=2)])
    _cube(run / "topas_field01.dcm", [1000, 10, 1000, 1000])     # 1 % of its maximum in voxel 2
    _cube(run / "topas_field02.dcm", [1000, 1000, 1000, 15])     # 1.5 %, in voxel 4
    _with_let(run, {1: 5.0, 2: 5.0})

    rtdose.postprocess(run)

    np.testing.assert_allclose(_let_of(pydicom.dcmread(run / "rtdose_dlet_field01.dcm")), [5, 0, 5, 5], atol=1e-4)
    np.testing.assert_allclose(_let_of(pydicom.dcmread(run / "rtdose_tlet_field02.dcm")), [5, 5, 5, 0], atol=1e-4)
    # The plan dLET by the plan dose, in which every voxel has more than 2 %.
    np.testing.assert_allclose(_let_of(pydicom.dcmread(run / "rtdose_dlet_plan.dcm")), 5, atol=1e-4)


def test_a_threshold_of_zero_masks_nothing(tmp_path, monkeypatch, write_config):
    write_config("[export]\nlet_dose_threshold = 0.0\n")
    run = _study(tmp_path, monkeypatch, [_clinical(beam=1), _clinical(beam=2)])
    _cube(run / "topas_field01.dcm", [1000, 1, 1000, 1000])
    _with_let(run, {1: 5.0, 2: 5.0}, scorers=("LETd",))

    rtdose.postprocess(run)

    np.testing.assert_allclose(_let_of(pydicom.dcmread(run / "rtdose_dlet_field01.dcm")), 5, atol=1e-4)


def test_let_gets_folders_of_its_own_after_the_dose(tmp_path, monkeypatch):
    run = _with_let(_study(tmp_path, monkeypatch, [_clinical(beam=1), _clinical(beam=2)]), {1: 2.0, 2: 3.0})

    rtdose.postprocess(run)
    bundle = _bundle(run)

    assert sorted(_members(run)) == [
        "1_dose_plan/rtdose_plan.dcm", "1_dose_plan/rtplan.dcm",
        "2_dose_F1/rtdose_field01.dcm", "2_dose_F1/rtplan.dcm",
        "2_dose_F2/rtdose_field02.dcm", "2_dose_F2/rtplan.dcm",
        "3_dLET_plan/rtdose_dlet_plan.dcm", "3_dLET_plan/rtplan.dcm",
        "4_dLET_F1/rtdose_dlet_field01.dcm", "4_dLET_F1/rtplan.dcm",
        "4_dLET_F2/rtdose_dlet_field02.dcm", "4_dLET_F2/rtplan.dcm",
        "5_tLET_F1/rtdose_tlet_field01.dcm", "5_tLET_F1/rtplan.dcm",
        "5_tLET_F2/rtdose_tlet_field02.dcm", "5_tLET_F2/rtplan.dcm",
        "README.txt",
    ]
    labels = {name.split("/")[0]: str(ds.RTPlanLabel) for name, ds in bundle.items() if name.endswith("/rtplan.dcm")}
    assert labels["3_dLET_plan"] == "Brain_MCdLET"
    assert labels["4_dLET_F1"] == "Brai_MCdLETF1"
    assert labels["5_tLET_F2"] == "Brai_MCtLETF2"
    assert all(len(label) <= rtdose.PLAN_ID_MAX for label in labels.values())
    assert len(set(labels.values())) == len(labels)
    names = {name.split("/")[0]: str(ds.RTPlanName) for name, ds in bundle.items() if name.endswith("/rtplan.dcm")}
    assert names["4_dLET_F1"].startswith("PregDos field 1 dLET, Brain_fin2, ")
    assert names["3_dLET_plan"].startswith("PregDos plan dLET, Brain_fin2, ")

    dlet = bundle["4_dLET_F1/rtdose_dlet_field01.dcm"]
    assert dlet.ReferencedRTPlanSequence[0].ReferencedSOPInstanceUID == bundle["4_dLET_F1/rtplan.dcm"].SOPInstanceUID
    assert dlet.SeriesDescription == rtdose.LET_SERIES_DESCRIPTION
    assert "keV/um" in dlet.DoseComment
    assert bundle["2_dose_F1/rtdose_field01.dcm"].SeriesDescription == rtdose.DOSE_SERIES_DESCRIPTION
    np.testing.assert_allclose(_let_of(dlet), 2.0, atol=1e-4)


def test_let_folders_are_padded_like_the_dose_folders(tmp_path, monkeypatch):
    run = _with_let(_study(tmp_path, monkeypatch, [_clinical(beam=1), _clinical(beam=12)], beams=(1, 12)),
                    {1: 2.0, 12: 2.0})

    rtdose.postprocess(run)

    folders = sorted({name.split("/")[0] for name in _members(run) if "/" in name})
    assert folders == ["1_dose_plan", "2_dose_F01", "2_dose_F12", "3_dLET_plan",
                       "4_dLET_F01", "4_dLET_F12", "5_tLET_F01", "5_tLET_F12"]
    labels = {str(ds.RTPlanLabel) for name, ds in _bundle(run).items() if name.endswith("/rtplan.dcm")}
    assert {"Bra_MCdLETF12", "Bra_MCtLETF01"} <= labels


def test_the_readme_says_the_let_plans_are_kev_per_um(tmp_path, monkeypatch):
    run = _with_let(_study(tmp_path, monkeypatch, [_clinical(beam=1), _clinical(beam=2)]), {1: 2.0, 2: 3.0})

    rtdose.postprocess(run)
    readme = _readme(run)

    assert "The dLET and tLET plans hold LET in keV/um, although Eclipse shows the\r\nvalues as Gy." in readme
    assert "below 2% of its maximum" in readme
    assert "There is no plan tLET" in readme
    for folder, label in (("3_dLET_plan", "Brain_MCdLET"), ("5_tLET_F1", "Brai_MCtLETF1")):
        assert f"  {folder:<11}  {label:<13}  " in readme


def test_a_run_without_let_has_no_let_in_its_readme(tmp_path, monkeypatch):
    run = _study(tmp_path, monkeypatch, [_clinical(beam=1), _clinical(beam=2)])

    rtdose.postprocess(run)

    assert "LET" not in _readme(run)
    assert rtdose.let_requested(run) == []
    assert not list(run.glob("rtdose_*let*"))


def test_a_missing_let_cube_refuses_the_export(tmp_path, monkeypatch):
    """A plan dLET short of a field would describe itself as the plan's, as a plan dose would."""
    run = _with_let(_study(tmp_path, monkeypatch, [_clinical(beam=1), _clinical(beam=2)]),
                    {1: 2.0}, scorers=("LETd",))

    paths, warnings = rtdose.ensure_dose_export(run)

    assert paths == []
    assert len(warnings) == 1 and "dLET for field(s) 2" in warnings[0]
    assert not list(run.glob("rtdose_*")) and not list(run.glob("*.zip"))


@pytest.mark.parametrize("scorer, label", [("LETd", "dLET"), ("LETt", "tLET")])
def test_let_of_only_some_fields_is_refused(tmp_path, monkeypatch, scorer, label):
    run = _with_let(_study(tmp_path, monkeypatch, [_clinical(beam=1), _clinical(beam=2)]),
                    {1: 2.0}, scorers=(scorer,), fields={1})

    paths, warnings = rtdose.ensure_dose_export(run)

    assert paths == []
    assert warnings == [f"only some fields score {label}, so its export would be incomplete. "
                        f"Convert the study again."]


def test_a_let_cube_on_another_grid_is_refused(tmp_path, monkeypatch):
    run = _with_let(_study(tmp_path, monkeypatch, [_clinical(beam=1), _clinical(beam=2)]),
                    {1: 2.0, 2: 2.0}, scorers=("LETt",))
    cube = _clinical()
    cube.Rows = 1
    cube.PixelData = np.zeros((1, 1, 2), dtype="<u4").tobytes()
    cube.save_as(run / "topas_field02_LETt.dcm", enforce_file_format=True)

    with pytest.raises(rtdose.RTDoseError, match="field 2's tLET grid"):
        rtdose.postprocess(run)


@pytest.mark.parametrize("keyword, value", [
    ("ImagePositionPatient", [-100.0, -100.0, 5.0]),
    ("PixelSpacing", [3.0, 3.0]),
    ("ImageOrientationPatient", [0, 1, 0, 1, 0, 0]),
])
def test_a_let_cube_of_the_same_shape_placed_elsewhere_is_refused(tmp_path, monkeypatch, keyword, value):
    # Same rows, columns and frames, so only the geometry tells it apart from the dose grid.
    run = _with_let(_study(tmp_path, monkeypatch, [_clinical(beam=1), _clinical(beam=2)]),
                    {1: 2.0, 2: 2.0}, scorers=("LETd",))
    path = run / "topas_field01_LETd.dcm"
    cube = pydicom.dcmread(path)
    setattr(cube, keyword, value)
    cube.save_as(path, enforce_file_format=True)

    with pytest.raises(rtdose.RTDoseError, match="field 1's dLET grid is not its dose grid"):
        rtdose.postprocess(run)


@pytest.mark.parametrize("threshold, shown", [(0.02, "2%"), (0.025, "2.5%"), (0.005, "0.5%")])
def test_the_readme_gives_the_threshold_as_configured(tmp_path, monkeypatch, write_config, threshold, shown):
    write_config(f"[export]\nlet_dose_threshold = {threshold}\n")
    run = _with_let(_study(tmp_path, monkeypatch, [_clinical(beam=1), _clinical(beam=2)]),
                    {1: 2.0, 2: 2.0}, scorers=("LETd",))

    rtdose.postprocess(run)

    assert f"dose is below {shown} of its maximum" in _readme(run)


def test_exported_files_lists_the_let_exports(tmp_path, monkeypatch):
    run = _with_let(_study(tmp_path, monkeypatch, [_clinical(beam=1), _clinical(beam=2)]), {1: 2.0, 2: 3.0})

    written = rtdose.postprocess(run)

    names = [p.name for p in rtdose.exported_files(run)]
    assert names == ["rtdose_field01.dcm", "rtdose_field02.dcm", "rtdose_plan.dcm",
                     "rtdose_dlet_field01.dcm", "rtdose_dlet_field02.dcm", "rtdose_dlet_plan.dcm",
                     "rtdose_tlet_field01.dcm", "rtdose_tlet_field02.dcm", rtdose.bundle_name(run)]
    assert sorted(p.name for p in written) == sorted(names)
    assert [kind.label for kind in rtdose.let_requested(run)] == ["dLET", "tLET"]


@pytest.mark.parametrize("basename", ["rtdose_dlet", "RTDOSE_TLET"])
def test_a_run_named_like_a_let_export_is_refused_before_anything_is_written(tmp_path, monkeypatch, basename):
    run = _study(tmp_path, monkeypatch, [_clinical(beam=1), _clinical(beam=2)])
    for path in list(run.glob("topas_field*")):
        path.rename(path.with_name(basename + path.name.removeprefix("topas")))
    before = {p.name: p.read_bytes() for p in run.iterdir()}

    paths, warnings = rtdose.ensure_dose_export(run)

    assert paths == []
    assert len(warnings) == 1 and "would overwrite them" in warnings[0]
    assert {p.name: p.read_bytes() for p in run.iterdir() if not p.name.startswith(".")} == before


def test_let_comments_fit_dicom_lo():
    for kind in rtdose.LET_KINDS:
        assert len(rtdose._let_comment("field 99", kind)) <= 64
        assert len(rtdose._plan_name(f"field 99 {kind.label}", "X" * 16, "run_20261127_234016_99")) < 64
