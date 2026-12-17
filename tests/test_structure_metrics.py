import pytest
import threading

from pregdos import structure_metrics


@pytest.mark.parametrize("value, expected", [
    # A Windows run generates backslash separators (os.path.relpath on nt).  Parsing these
    # with shlex would eat the separator as an escape and silently lose the table.
    (r"..\HUtoMaterialSchneider.txt", r"..\HUtoMaterialSchneider.txt"),
    (r'"..\HUtoMaterial Site.txt"', r"..\HUtoMaterial Site.txt"),
    (r'"..\HUtoMaterial Site.txt"  # selected', r"..\HUtoMaterial Site.txt"),
    # POSIX, the common case, with and without quoting and a trailing comment.
    ("../HUtoMaterialSchneider.txt", "../HUtoMaterialSchneider.txt"),
    ('"../HUtoMaterialSchneider.txt"', "../HUtoMaterialSchneider.txt"),
    ("../HUtoMaterialSchneider.txt  # selected", "../HUtoMaterialSchneider.txt"),
])
def test_quoted_or_raw_keeps_windows_separators_and_drops_comments(value, expected):
    assert structure_metrics.quoted_or_raw(value) == expected


def _prepass_text(run_dir):
    """The shared pre-pass input and every per-structure part, as one text."""
    return "\n".join(p.read_text() for p in [run_dir / structure_metrics.PREPASS_FILE,
                                               *structure_metrics.prepass_parts(run_dir)])


def test_write_mask_prepass_reuses_generated_topas_paths(tmp_path):
    topas = tmp_path / "topas_field01.txt"
    topas.write_text(
        "# generated\n"
        "includeFile                          = ../HUtoMaterialSchneider.txt\n"
        's:Ge/World/Type                      = "TsBox"\n'
        's:Ge/World/Material                  = "Air"\n'
        "d:Ge/World/HLX                       = 100 mm\n"
        "d:Ge/World/HLY                       = 100 mm\n"
        "d:Ge/World/HLZ                       = 100 mm\n"
        's:Ge/Patient/Parent                  = "World"\n'
        's:Ge/Patient/Type                    = "TsDicomPatient"\n'
        's:Ge/Patient/DicomDirectory          = "../dicom"\n'
        'sv:Ge/Patient/DicomModalityTags      = 1 "CT"\n'
        "d:Rt/Plan/IsoCenterX                 = 0 mm\n"
    )

    name = structure_metrics.write_mask_prepass(topas, ["CTV", "Brain Stem"])

    assert name == "structure_mask_prepass.txt"
    shared = (tmp_path / name).read_text()
    assert 's:Ge/Patient/DicomDirectory          = "../dicom"' in shared
    # The field's table stays out: the pre-pass has its vacuum table instead (#175).
    assert "HUtoMaterialSchneider" not in shared
    assert "Sc/" not in shared
    parts = structure_metrics.prepass_parts(tmp_path)
    assert [p.name for p in parts] == ["structure_mask_prepass_01.txt", "structure_mask_prepass_02.txt"]
    brain_stem, ctv = (p.read_text() for p in parts)
    assert "includeFile = structure_mask_prepass.txt" in brain_stem
    assert 's:Sc/PregDosMask_Brain_Stem/OutputFile = "structure_mask_Brain_Stem"' in brain_stem
    assert 'b:Sc/PregDosMask_CTV/SetBinToMinusOneIfNotInRTStructure = "True"' in ctv
    assert 'sv:Sc/PregDosMask_CTV/OnlyIncludeIfInRTStructure = 1 "CTV"' in ctv
    assert "Brain_Stem" not in ctv


def test_each_structure_gets_a_run_of_its_own_until_memory_says_otherwise(tmp_path):
    """One mask scorer per TOPAS run when converted (#175): a full-CT scorer costs 16 B a voxel
    while TOPAS runs, and in one run they were all held at once."""
    topas = tmp_path / "topas_field01.txt"
    topas.write_text(_GEOMETRY)

    structure_metrics.write_mask_prepass(topas, ["A", "B", "C"])

    for part in structure_metrics.prepass_parts(tmp_path):
        assert part.read_text().count("/Quantity = ") == 1
    assert structure_metrics._prepass_structures(tmp_path) == [("A", "A"), ("B", "B"), ("C", "C")]


def test_the_prepass_regroups_to_as_many_structures_a_run_as_asked(tmp_path):
    """Grouped once the memory a run may take is known, at submission or launch."""
    topas = tmp_path / "topas_field01.txt"
    topas.write_text(_GEOMETRY)
    structure_metrics.write_mask_prepass(topas, ["C", "A", "Femoral Head", "Femoral-Head", "B"])
    one_each = structure_metrics._prepass_structures(tmp_path)

    assert structure_metrics.group_prepass(tmp_path, 2) == 3

    parts = structure_metrics.prepass_parts(tmp_path)
    assert [p.name for p in parts] == [f"structure_mask_prepass_0{i}.txt" for i in (1, 2, 3)]
    assert [p.read_text().count("/Quantity = ") for p in parts] == [2, 2, 1]
    assert parts[0].read_text().count("includeFile") == 1
    # Same structures, same order, same mask files: a regrouping renames no mask.
    assert structure_metrics._prepass_structures(tmp_path) == one_each
    header = [ln for ln in (tmp_path / "structure_mask_prepass.txt").read_text().splitlines()
              if ln.startswith("#   structure_mask_prepass_")]
    assert header == ["#   structure_mask_prepass_01.txt: A", "#   structure_mask_prepass_01.txt: B",
                      "#   structure_mask_prepass_02.txt: C", "#   structure_mask_prepass_02.txt: Femoral Head",
                      "#   structure_mask_prepass_03.txt: Femoral-Head"]

    assert structure_metrics.group_prepass(tmp_path, 10) == 1
    assert structure_metrics.group_prepass(tmp_path, 1) == 5
    assert structure_metrics._prepass_structures(tmp_path) == one_each


def test_a_prepass_made_before_the_parts_is_not_regrouped(tmp_path):
    prepass = tmp_path / "structure_mask_prepass.txt"
    prepass.write_text('sv:Sc/PregDosMask_CTV/OnlyIncludeIfInRTStructure = 1 "CTV"\n')

    assert structure_metrics.group_prepass(tmp_path, 4) is None
    assert prepass.read_text() == 'sv:Sc/PregDosMask_CTV/OnlyIncludeIfInRTStructure = 1 "CTV"\n'


def test_rewriting_the_prepass_drops_parts_no_longer_wanted(tmp_path):
    """Rewriting the shared list also cleans up the obsolete inputs on disk."""
    topas = tmp_path / "topas_field01.txt"
    topas.write_text(_GEOMETRY)
    structure_metrics.write_mask_prepass(topas, ["A", "B", "C"])

    structure_metrics.write_mask_prepass(topas, ["A"])

    assert [p.name for p in structure_metrics.prepass_parts(tmp_path)] == ["structure_mask_prepass_01.txt"]


def test_part_names_sort_in_run_order_past_99(tmp_path):
    names = [structure_metrics.prepass_part_name(i, 120) for i in (2, 10, 100)]
    assert names == sorted(names) == [
        "structure_mask_prepass_002.txt", "structure_mask_prepass_010.txt", "structure_mask_prepass_100.txt"]


def _pasted(path: str, content: str) -> str:
    """What dicomexport >= 2.0 writes for ``-S path``: the file's bytes, then one LF."""
    import hashlib
    sha = hashlib.sha256(content.encode()).hexdigest()
    return f"# BEGIN INCLUDE_INLINE: {path} sha256={sha}\n{content}\n# END INCLUDE_INLINE: {path}\n"


_GEOMETRY = (
    's:Ge/World/Type                      = "TsBox"\n'
    's:Ge/Patient/Type                    = "TsDicomPatient"\n'
    's:Ge/Patient/DicomDirectory          = "../dicom"\n'
)


def test_the_prepass_is_one_vacuum_material_and_nothing_pasted(tmp_path):
    """Masks are geometry: the run's table (2809 materials on a head CT, 3.7 GB and most of a
    minute of physics setup) is replaced by one vacuum material (#175).  The other pasted
    files (materials, free code) stay out of the mask pass too."""
    table = 'includeFile = nested.txt\ns:Ge/Patient/ImagingToMaterialConverter = "Schneider"\n'
    free_code = 's:So/Extra/Type = "Beam"\n'
    topas = tmp_path / "topas_field01.txt"
    topas.write_text(
        "# generated\n" + _pasted("../table.txt", table) + _pasted("../extra.txt", free_code) + _GEOMETRY
    )

    structure_metrics.write_mask_prepass(topas, ["CTV"])
    text = _prepass_text(tmp_path)

    assert "INCLUDE_INLINE" not in text and "nested.txt" not in text
    assert text.count("ImagingToMaterialConverter") == 1
    assert "uv:Ge/Patient/SchneiderDensityOffset = 1 1e-25" in text
    assert "extra.txt" not in text and "So/Extra" not in text
    assert 's:Ge/Patient/DicomDirectory          = "../dicom"' in text


def test_compute_metrics_takes_the_table_from_a_field_not_the_prepass(tmp_path, monkeypatch):
    """The pre-pass's own table is vacuum; densities must come from the table the run uses."""
    from pathlib import Path

    import dicomexport
    import numpy as np

    shipped = Path(dicomexport.__file__).parent / "defaults/ct_to_material/HUtoMaterialSchneider.txt"
    (tmp_path / "topas_field01.txt").write_text(_pasted("../site.txt", shipped.read_text()) + _GEOMETRY)
    structure_metrics.write_mask_prepass(tmp_path / "topas_field01.txt", ["CTV"])
    (tmp_path / "structure_mask_CTV.bin").write_bytes(
        np.array([-1.0, 0.0, 0.0, 0.0], dtype="<f8").tobytes())
    hu = np.array([[[-1000.0, 0.0], [40.0, 1000.0]]])
    _patch_ct_numbers(monkeypatch, hu)

    payload = structure_metrics.compute_metrics(tmp_path)

    expected = structure_metrics._schneider_table(shipped).density(hu)
    assert payload["structures"]["CTV"]["mass_g"] == pytest.approx(expected.ravel()[1:].sum())
    assert payload["material_table"] == "../site.txt"


def test_compute_metrics_reads_densities_from_the_pasted_table(tmp_path, monkeypatch):
    """The study's copy of the table is not needed: a run made before #175 has it pasted
    into its single pre-pass input, and that still serves when no field input is left."""
    from pathlib import Path

    import dicomexport
    import numpy as np

    shipped = Path(dicomexport.__file__).parent / "defaults/ct_to_material/HUtoMaterialSchneider.txt"
    _prepass_with_masks(tmp_path, structures=("CTV",))
    prepass = tmp_path / "structure_mask_prepass.txt"
    prepass.write_text(
        _pasted("../gone.txt", shipped.read_text()) + _GEOMETRY + prepass.read_text()
    )
    (tmp_path / "structure_mask_CTV.bin").write_bytes(
        np.array([-1.0, 0.0, 0.0, 0.0], dtype="<f8").tobytes())
    hu = np.array([[[-1000.0, 0.0], [40.0, 1000.0]]])
    _patch_ct_numbers(monkeypatch, hu)

    payload = structure_metrics.compute_metrics(tmp_path)

    expected = structure_metrics._schneider_table(shipped).density(hu)
    assert payload["structures"]["CTV"]["mass_g"] == pytest.approx(expected.ravel()[1:].sum())
    assert payload["material_table"] == "../gone.txt"
    assert len(payload["material_table_sha256"]) == 64


def test_prepass_structures_keeps_mask_file_with_its_scorer(tmp_path):
    (tmp_path / "structure_mask_prepass.txt").write_text(
        's:Sc/PregDosMask_BrainStem/Quantity = "StepCount"\n'
        'sv:Sc/PregDosMask_BrainStem/OnlyIncludeIfInRTStructure = 1 "BrainStem"\n'
        's:Sc/PregDosMask_BrainStem/OutputFile = "structure_mask_BrainStem"\n'
        's:Sc/PregDosMask_CTV/Quantity = "StepCount"\n'
        'sv:Sc/PregDosMask_CTV/OnlyIncludeIfInRTStructure = 1 "CTV"\n'
        's:Sc/PregDosMask_CTV/OutputFile = "structure_mask_CTV"\n'
    )

    assert structure_metrics._prepass_structures(tmp_path) == [
        ("BrainStem", "BrainStem"),
        ("CTV", "CTV"),
    ]


def _prepass_with_masks(tmp_path, structures=("CTV", "fetus")):
    """A run directory as it looks the moment the pre-pass exits: inputs plus masks."""
    lines = []
    for name in structures:
        lines += [
            f's:Sc/PregDosMask_{name}/Quantity = "StepCount"',
            f'sv:Sc/PregDosMask_{name}/OnlyIncludeIfInRTStructure = 1 "{name}"',
            f's:Sc/PregDosMask_{name}/OutputFile = "structure_mask_{name}"',
        ]
    (tmp_path / "structure_mask_prepass.txt").write_text("\n".join(lines) + "\n")
    for name in structures:
        (tmp_path / f"structure_mask_{name}.bin").write_bytes(b"\x00" * 64)
        (tmp_path / f"structure_mask_{name}.binheader").write_text("header\n")


def test_compute_metrics_writes_the_json_and_keeps_the_masks_compact(tmp_path, monkeypatch):
    """The masks stay, one bit a voxel; only TOPAS's float64 copy goes (#175).

    Deleting them outright once looked like a cheap win and instead lost a structure's
    metrics for good when two page renders computed at the same time."""
    import numpy as np

    _prepass_with_masks(tmp_path, structures=("CTV",))
    prepass = tmp_path / "structure_mask_prepass.txt"
    prepass.write_text(
        "includeFile = ../material.txt\n"
        's:Ge/Patient/DicomDirectory = "../dicom"\n' + prepass.read_text()
    )
    # One CT voxel outside the structure (-1) and three inside.
    (tmp_path / "structure_mask_CTV.bin").write_bytes(
        np.array([-1.0, 0.0, 0.0, 0.0], dtype="<f8").tobytes())

    _patch_ct(monkeypatch, tmp_path)

    payload = structure_metrics.compute_metrics(tmp_path)

    assert payload["structures"]["CTV"]["voxel_count"] == 3
    reloaded = structure_metrics.load_metrics(tmp_path)
    assert reloaded is not None
    assert reloaded["structures"]["CTV"]["voxel_count"] == 3
    assert payload["structures"]["CTV"]["mask_file"] == "structure_mask_CTV.npz"
    assert (tmp_path / "structure_mask_CTV.npz").exists()
    assert not (tmp_path / "structure_mask_CTV.bin").exists()
    assert not (tmp_path / "structure_mask_CTV.binheader").exists()

    # The compact mask alone gives the same metrics.
    (tmp_path / structure_metrics.METRICS_FILE).unlink()
    assert structure_metrics.compute_metrics(tmp_path)["structures"] == payload["structures"]


def _patch_ct(monkeypatch, tmp_path, shape=(1, 2, 2)):
    """A CT of unit densities; the run's table is not read."""
    import numpy as np
    ct = structure_metrics.CTData(
        densities=np.ones(shape, dtype=np.float32), voxel_volume_cm3=1.0, dicom_directory=tmp_path)
    monkeypatch.setattr(structure_metrics, "_schneider_table", lambda _t: None)
    monkeypatch.setattr(structure_metrics, "_load_ct", lambda _d, _t: ct)


def _patch_ct_numbers(monkeypatch, hu):
    """A CT holding these CT numbers; the densities come from the run's own table."""
    from types import SimpleNamespace
    monkeypatch.setattr(structure_metrics, "_ct_series", lambda _d: SimpleNamespace(
        shape=hu.shape, voxel_volume_cm3=1.0, hu_slices=lambda: iter(hu)))


def test_ensure_metrics_recomputes_an_incomplete_cache_while_masks_remain(tmp_path, monkeypatch):
    import numpy as np

    _prepass_with_masks(tmp_path, structures=("CTV",))
    prepass = tmp_path / "structure_mask_prepass.txt"
    prepass.write_text(
        "includeFile = ../material.txt\n"
        's:Ge/Patient/DicomDirectory = "../dicom"\n' + prepass.read_text()
    )
    (tmp_path / "structure_mask_CTV.bin").write_bytes(
        np.array([-1.0, 0.0, 0.0, 0.0], dtype="<f8").tobytes())
    (tmp_path / "structure_mask_prepass.exit_code").write_text("0\n")
    (tmp_path / structure_metrics.METRICS_FILE).write_text('{"structures": {}}')
    _patch_ct(monkeypatch, tmp_path)

    metrics, warnings = structure_metrics.ensure_metrics(tmp_path)

    assert warnings == []
    assert metrics is not None
    assert metrics["structures"]["CTV"]["voxel_count"] == 3


def test_ensure_metrics_says_what_is_missing_once_the_masks_are_gone(tmp_path):
    _prepass_with_masks(tmp_path, structures=("CTV", "Ovary"))
    for name in ("CTV", "Ovary"):
        (tmp_path / f"structure_mask_{name}.bin").unlink()
    (tmp_path / structure_metrics.METRICS_FILE).write_text('{"structures": {}}')

    metrics, warnings = structure_metrics.ensure_metrics(tmp_path)

    assert metrics is None
    assert len(warnings) == 1
    assert "CTV" in warnings[0] and "Ovary" in warnings[0] and "pre-pass" in warnings[0]


def test_compute_metrics_rejects_a_mask_that_does_not_match_the_ct(tmp_path, monkeypatch):
    """A mask with the wrong bin count is a bug, not something to score around."""
    import numpy as np

    _prepass_with_masks(tmp_path, structures=("CTV",))
    prepass = tmp_path / "structure_mask_prepass.txt"
    prepass.write_text(
        "includeFile = ../material.txt\n"
        's:Ge/Patient/DicomDirectory = "../dicom"\n' + prepass.read_text()
    )
    (tmp_path / "structure_mask_CTV.bin").write_bytes(
        np.array([0.0, 0.0], dtype="<f8").tobytes())      # 2 bins, CT has 4

    _patch_ct(monkeypatch, tmp_path)

    with pytest.raises(structure_metrics.StructureMetricsError):
        structure_metrics.compute_metrics(tmp_path)

    assert (tmp_path / "structure_mask_CTV.bin").exists()


def _metrics_run_dir(root, monkeypatch, structures=("A_PTV1", "Ovary160")):
    """A finished pre-pass: input, exit code, and one readable mask per structure."""
    import numpy as np

    root.mkdir(parents=True, exist_ok=True)
    _prepass_with_masks(root, structures=structures)
    prepass = root / "structure_mask_prepass.txt"
    prepass.write_text(
        "includeFile = ../material.txt\n"
        's:Ge/Patient/DicomDirectory = "../dicom"\n' + prepass.read_text()
    )
    for name in structures:
        (root / f"structure_mask_{name}.bin").write_bytes(
            np.array([-1.0, 0.0, 0.0, 0.0], dtype="<f8").tobytes())
    (root / "structure_mask_prepass.exit_code").write_text("0\n")
    _patch_ct(monkeypatch, root)
    return root


@pytest.mark.parametrize("lost", ["CTV", "Implant"])
@pytest.mark.parametrize("empty", [False, True])
def test_missing_or_empty_mask_blocks_metrics_until_restored(tmp_path, monkeypatch, lost, empty):
    run = _metrics_run_dir(tmp_path, monkeypatch, structures=("CTV", "Implant"))
    (run / "topas_field01.txt").write_text("# CONFIG_DIR: /cfg\n# MATERIAL_OVERRIDE: Implant=Steel\n")
    path = run / f"structure_mask_{lost}.bin"
    original = path.read_bytes()
    if empty:
        path.write_bytes(b"")
    else:
        path.unlink()

    metrics, warnings = structure_metrics.ensure_metrics(run)

    assert metrics is None and path.name in warnings[0]
    assert not (run / structure_metrics.METRICS_FILE).exists()
    path.write_bytes(original)
    metrics, warnings = structure_metrics.ensure_metrics(run)
    assert metrics is not None and warnings == []
    assert metrics["structures"]["CTV"]["override_overlaps"][0]["override"] == "Implant"


def test_partial_cache_cannot_hide_a_lost_override_mask(tmp_path, monkeypatch):
    run = _metrics_run_dir(tmp_path, monkeypatch, structures=("CTV", "Implant"))
    (run / "structure_mask_Implant.bin").unlink()
    (run / structure_metrics.METRICS_FILE).write_text('{"structures":{"CTV":{"mass_g":1}}}')

    metrics, warnings = structure_metrics.ensure_metrics(run)

    assert metrics is None and "Implant" in warnings[0]


def test_complete_cache_survives_archival_of_masks(tmp_path, monkeypatch):
    run = _metrics_run_dir(tmp_path, monkeypatch)
    metrics, warnings = structure_metrics.ensure_metrics(run)
    assert metrics and not warnings
    for path in run.glob("structure_mask_*.npz"):
        path.unlink()

    assert structure_metrics.ensure_metrics(run) == (metrics, [])


def test_ensure_metrics_serialises_computation(monkeypatch, tmp_path):
    """Deterministic: while one caller is inside compute_metrics, the other must wait.

    Without mutual exclusion both callers do the whole job, and the slower one rebuilds a
    partial result from masks the faster one has already discarded -- silently dropping a
    structure for the life of the run.
    """
    run_dir = _metrics_run_dir(tmp_path / "run", monkeypatch)

    inside = threading.Event()
    release = threading.Event()
    real_compute = structure_metrics.compute_metrics
    first_call = threading.Lock()
    blocked = []

    def blocking_compute(rd):
        # Only the *first* caller blocks.  If both did, an unlocked second caller would stall
        # here too and the test would pass without any mutual exclusion at all.
        with first_call:
            mine = not blocked
            blocked.append(True)
        if mine:
            inside.set()
            assert release.wait(timeout=5), "second caller never released the first"
        return real_compute(rd)

    monkeypatch.setattr(structure_metrics, "compute_metrics", blocking_compute)

    first = threading.Thread(target=lambda: structure_metrics.ensure_metrics(run_dir))
    first.start()
    assert inside.wait(timeout=5), "first caller never reached compute_metrics"

    second_done = threading.Event()
    threading.Thread(
        target=lambda: (structure_metrics.ensure_metrics(run_dir), second_done.set()),
    ).start()

    # The first caller still holds the lock, so the second cannot have finished.
    assert not second_done.wait(timeout=0.5), "second caller was not serialised"

    release.set()
    first.join(timeout=5)
    assert second_done.wait(timeout=5)
    written = structure_metrics.load_metrics(run_dir)
    assert written is not None
    assert sorted(written["structures"]) == ["A_PTV1", "Ovary160"]


def test_concurrent_ensure_metrics_does_not_lose_a_structure(tmp_path, monkeypatch):
    """The observed regression, exercised over several rounds because it is a race.

    The winner wrote complete metrics and discarded the masks; the loser, already past its
    own file checks, rebuilt a partial result from masks that no longer existed and
    overwrote the good one.
    """
    for round_no in range(8):
        run_dir = _metrics_run_dir(tmp_path / f"run{round_no}", monkeypatch)
        results = []
        barrier = threading.Barrier(2)

        def render():
            barrier.wait()                   # start both inside the window
            results.append(structure_metrics.ensure_metrics(run_dir))

        threads = [threading.Thread(target=render) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        for metrics, warnings in results:
            assert warnings == [], f"round {round_no}: {warnings}"
            assert metrics is not None
            assert sorted(metrics["structures"]) == ["A_PTV1", "Ovary160"]
        on_disk = structure_metrics.load_metrics(run_dir)
        assert on_disk is not None
        assert sorted(on_disk["structures"]) == ["A_PTV1", "Ovary160"], f"round {round_no}"


def test_energy_deposit_to_gy_uses_structure_mass():
    metrics = {"structures": {"CTV": {"mass_g": 2.0}}}

    dose, sd = structure_metrics.energy_deposit_to_gy(metrics, "CTV", "MeV", 10.0, 1.0)

    assert dose == pytest.approx(10.0 * structure_metrics.MEV_PER_G_TO_GY / 2.0)
    assert sd == pytest.approx(1.0 * structure_metrics.MEV_PER_G_TO_GY / 2.0)


def test_energy_deposit_to_gy_requires_mev_and_mass():
    metrics = {"structures": {"CTV": {"mass_g": 2.0}}}

    assert structure_metrics.energy_deposit_to_gy(metrics, "CTV", "Gy", 10.0, None) is None
    assert structure_metrics.energy_deposit_to_gy(metrics, "Missing", "MeV", 10.0, None) is None


def test_fluence_volume_correction_factor_is_patient_over_structure_volume():
    metrics = {
        "patient": {"volume_cm3": 1000.0},
        "structures": {"BrainStem": {"volume_cm3": 25.0}},
    }

    assert structure_metrics.fluence_volume_correction_factor(metrics, "BrainStem") == pytest.approx(40.0)


def test_ensure_metrics_reports_failed_prepass(tmp_path):
    (tmp_path / "structure_mask_prepass.exit_code").write_text("1\n")

    metrics, warnings = structure_metrics.ensure_metrics(tmp_path)

    assert metrics is None
    assert warnings and "pre-pass failed" in warnings[0]


def test_a_table_topas_would_read_out_of_bounds_gives_no_mass(tmp_path):
    """#131: rather than a mass that disagrees with the run.  The old parser guessed where the
    correction vector starts; this table's sections start at -1024 without MinImagingValue."""
    table = tmp_path / "SPRtoMaterial.txt"
    table.write_text(
        's:Ge/Patient/ImagingToMaterialConverter = "Schneider"\n'
        "iv:Ge/Patient/SchneiderHounsfieldUnitSections = 2 -1024 -1022\n"
        "uv:Ge/Patient/SchneiderDensityOffset = 1 1.0\n"
        "uv:Ge/Patient/SchneiderDensityFactor = 1 0.0\n"
        "uv:Ge/Patient/SchneiderDensityFactorOffset = 1 0.0\n"
        "uv:Ge/Patient/DensityCorrection = 2 1.0 1.0\n")

    with pytest.raises(structure_metrics.StructureMetricsError, match="MinImagingValue = -1024"):
        structure_metrics._schneider_table(table)


# --- Overrides inside scored structures (Codex review of #132) ---------------------------------

def test_overridden_structures_are_masked_alongside_scored_ones(tmp_path):
    topas = tmp_path / "topas_field01.txt"
    topas.write_text('s:Ge/Patient/DicomDirectory = "../dicom"\n')

    structure_metrics.write_mask_prepass(topas, ["CTV"], overridden=["Hip implant", "CTV"])

    text = _prepass_text(tmp_path)
    assert 'OnlyIncludeIfInRTStructure = 1 "CTV"' in text
    assert 'OnlyIncludeIfInRTStructure = 1 "Hip implant"' in text
    assert text.count('OnlyIncludeIfInRTStructure = 1 "CTV"') == 1


def test_overrides_alone_make_no_prepass(tmp_path):
    """The masks only serve to compare with scored structures."""
    topas = tmp_path / "topas_field01.txt"
    topas.write_text('s:Ge/Patient/DicomDirectory = "../dicom"\n')
    assert structure_metrics.write_mask_prepass(topas, [], overridden=["Hip implant"]) is None


@pytest.mark.parametrize("cached", [False, True])
@pytest.mark.parametrize("damage", ["missing", "wrong scorer", "truncated"])
def test_a_lost_override_part_cannot_silently_hide_overlap_warnings(tmp_path, cached, damage):
    field = tmp_path / "topas_field01.txt"
    field.write_text("# CONFIG_DIR: /cfg\n# MATERIAL_OVERRIDE: Hip implant=G4_Ti\n" + _GEOMETRY)
    structure_metrics.write_mask_prepass(field, ["CTV"], overridden=["Hip implant"])
    (tmp_path / "structure_mask_prepass.exit_code").write_text("0\n")
    if cached:
        (tmp_path / structure_metrics.METRICS_FILE).write_text('{"structures": {"CTV": {}}}')

    ctv, implant = structure_metrics.prepass_parts(tmp_path)
    if damage == "missing":
        implant.unlink()
    elif damage == "truncated":
        implant.write_text(implant.read_text().split("/OutputFile")[0])
    else:
        implant.write_text(ctv.read_text())

    metrics, warnings = structure_metrics.ensure_metrics(tmp_path)

    assert metrics is None
    assert len(warnings) == 1
    assert implant.name in warnings[0] and "Hip implant" in warnings[0]


def test_metrics_record_how_much_of_a_structure_an_override_covers(tmp_path, monkeypatch):
    import numpy as np

    _prepass_with_masks(tmp_path, structures=("Uterus", "Implant", "Marker"))
    prepass = tmp_path / "structure_mask_prepass.txt"
    prepass.write_text('s:Ge/Patient/DicomDirectory = "../dicom"\nincludeFile = ../t.txt\n' + prepass.read_text())
    (tmp_path / "topas_field01.txt").write_text(
        "# CONFIG_DIR: /cfg\n# MATERIAL_OVERRIDE: Implant=G4_Ti\n# MATERIAL_OVERRIDE: Marker=G4_AIR\n")
    masks = {"Uterus": [0, 0, 0, -1], "Implant": [-1, 0, -1, -1], "Marker": [-1, -1, -1, 0]}
    for name, values in masks.items():
        (tmp_path / f"structure_mask_{name}.bin").write_bytes(np.array(values, dtype="<f8").tobytes())
    _patch_ct(monkeypatch, tmp_path)

    payload = structure_metrics.compute_metrics(tmp_path)

    assert payload["structures"]["Uterus"]["override_overlaps"] == [
        {"override": "Implant", "material": "G4_Ti", "voxel_count": 1, "volume_cm3": 1.0}]
    # An override covers itself entirely; one outside a structure is not listed.
    assert [o["override"] for o in payload["structures"]["Implant"]["override_overlaps"]] == ["Implant"]
    assert [o["override"] for o in payload["structures"]["Marker"]["override_overlaps"]] == ["Marker"]


def test_structures_whose_names_sanitise_alike_get_distinct_masks(tmp_path):
    """Scoring "Femoral Head" and overriding "Femoral-Head" defined PregDosMask_Femoral_Head
    twice, and TOPAS stops on that."""
    topas = tmp_path / "topas_field01.txt"
    topas.write_text('s:Ge/Patient/DicomDirectory = "../dicom"\n')

    structure_metrics.write_mask_prepass(topas, ["Femoral Head"], overridden=["Femoral-Head"])

    text = _prepass_text(tmp_path)
    assert text.count('s:Sc/PregDosMask_Femoral_Head/Quantity') == 1
    assert text.count('s:Sc/PregDosMask_Femoral_Head_2/Quantity') == 1
    assert dict(structure_metrics._prepass_structures(tmp_path)) == {
        "Femoral Head": "Femoral_Head", "Femoral-Head": "Femoral_Head_2"}


def test_an_override_claims_only_the_voxels_no_earlier_override_decides(tmp_path, monkeypatch):
    """A steel implant listed before an enclosing water override: TOPAS uses steel in the
    implant, so the implant's voxels must not also count as water."""
    import numpy as np

    _prepass_with_masks(tmp_path, structures=("Uterus", "Implant", "Body"))
    prepass = tmp_path / "structure_mask_prepass.txt"
    prepass.write_text('s:Ge/Patient/DicomDirectory = "../dicom"\nincludeFile = ../t.txt\n' + prepass.read_text())
    (tmp_path / "check_field01.txt").write_text(              # a custom basename, too
        "# CONFIG_DIR: /cfg\n# MATERIAL_OVERRIDE: Implant=Steel\n# MATERIAL_OVERRIDE: Body=G4_WATER\n")
    masks = {"Uterus": [0, 0, -1, -1], "Implant": [0, -1, -1, -1], "Body": [0, 0, 0, 0]}
    for name, values in masks.items():
        (tmp_path / f"structure_mask_{name}.bin").write_bytes(np.array(values, dtype="<f8").tobytes())
    _patch_ct(monkeypatch, tmp_path)

    payload = structure_metrics.compute_metrics(tmp_path)

    assert [(o["override"], o["voxel_count"]) for o in payload["structures"]["Uterus"]["override_overlaps"]] == [
        ("Implant", 1), ("Body", 1)]
    assert [(o["override"], o["voxel_count"]) for o in payload["structures"]["Body"]["override_overlaps"]] == [
        ("Implant", 1), ("Body", 3)]


# --- Memory and disk of the metrics (#175) ------------------------------------------------------

def test_a_topas_mask_is_read_in_chunks_and_kept_as_bits(tmp_path, monkeypatch):
    import numpy as np

    values = np.array([-1.0, 0.0, 3.0, -1.0, -1.0, 0.0, -1.0, 7.0, 0.0], dtype="<f8")
    (tmp_path / "structure_mask_CTV.bin").write_bytes(values.tobytes())
    monkeypatch.setattr(structure_metrics, "_TOPAS_MASK_CHUNK", 2)   # chunks end mid-row

    mask = structure_metrics._read_mask(tmp_path, "CTV", (1, 3, 3))

    expected = values.reshape(1, 3, 3) >= 0
    assert mask.dtype == bool and (mask == expected).all()
    assert not (tmp_path / "structure_mask_CTV.bin").exists()
    # 9 voxels pack into 2 bytes; reading the compact file gives the mask back.
    with np.load(tmp_path / "structure_mask_CTV.npz") as stored:
        assert stored["bits"].size == 2 and list(stored["shape"]) == [1, 3, 3]
    assert (structure_metrics._read_mask(tmp_path, "CTV", (1, 3, 3)) == expected).all()


def test_short_nonempty_read_keeps_the_raw_mask_for_retry(tmp_path, monkeypatch):
    import numpy as np

    raw = tmp_path / "structure_mask_CTV.bin"
    raw.write_bytes(np.ones(6, dtype="<f8").tobytes())
    header = raw.with_suffix(".binheader")
    header.write_text("header\n")
    monkeypatch.setattr(structure_metrics, "_TOPAS_MASK_CHUNK", 4)
    fromfile = np.fromfile

    def short_final_chunk(stream, dtype, count):
        return fromfile(stream, dtype=dtype, count=1 if count == 2 else count)

    monkeypatch.setattr(np, "fromfile", short_final_chunk)
    with pytest.raises(structure_metrics.StructureMetricsError, match="ended early at bin 5, expected 6"):
        structure_metrics._read_mask(tmp_path, "CTV", (1, 2, 3))

    assert raw.exists() and header.exists()
    assert not raw.with_suffix(".npz").exists()


def test_a_compaction_cut_short_still_leaves_a_mask(tmp_path):
    """Stopped after the compact file was in place but before TOPAS's went: the compact one
    is read and the other is tidied away.  A half-written compact file never takes its name."""
    import numpy as np

    structure_metrics._save_compact_mask(
        tmp_path / "structure_mask_CTV.npz", np.array([[[True, False], [False, True]]]))
    (tmp_path / "structure_mask_CTV.bin").write_bytes(np.zeros(4, dtype="<f8").tobytes())
    (tmp_path / "structure_mask_CTV.binheader").write_text("header\n")

    mask = structure_metrics._read_mask(tmp_path, "CTV", (1, 2, 2))

    assert mask.ravel().tolist() == [True, False, False, True]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["structure_mask_CTV.npz"]


def test_a_compact_mask_for_another_grid_is_refused(tmp_path):
    import numpy as np

    structure_metrics._save_compact_mask(tmp_path / "structure_mask_CTV.npz", np.ones((1, 2, 2), bool))

    with pytest.raises(structure_metrics.StructureMetricsError, match="the CT is"):
        structure_metrics._read_mask(tmp_path, "CTV", (2, 2, 2))


def _write_ct_slice(path, z, pixels, slope=1.0, intercept=0.0):
    import numpy as np
    from pydicom.dataset import Dataset, FileMetaDataset
    from pydicom.uid import CTImageStorage, ExplicitVRLittleEndian, generate_uid

    meta = FileMetaDataset()
    meta.MediaStorageSOPClassUID = CTImageStorage
    meta.MediaStorageSOPInstanceUID = generate_uid()
    meta.TransferSyntaxUID = ExplicitVRLittleEndian
    ds = Dataset()
    ds.file_meta = meta
    ds.SOPClassUID, ds.SOPInstanceUID = CTImageStorage, meta.MediaStorageSOPInstanceUID
    ds.Modality = "CT"
    ds.ImageOrientationPatient = [1, 0, 0, 0, 1, 0]
    ds.ImagePositionPatient = [0, 0, z]
    ds.PixelSpacing = [2.0, 0.5]
    ds.RescaleSlope, ds.RescaleIntercept = slope, intercept
    ds.Rows, ds.Columns = pixels.shape
    ds.SamplesPerPixel, ds.PhotometricInterpretation = 1, "MONOCHROME2"
    ds.BitsAllocated, ds.BitsStored, ds.HighBit, ds.PixelRepresentation = 16, 16, 15, 1
    ds.PixelData = np.asarray(pixels, dtype="<i2").tobytes()
    ds.save_as(path, enforce_file_format=True)


def test_the_ct_is_converted_to_densities_a_slice_at_a_time_in_patient_order(tmp_path):
    """Files named against the slice order, a rescale, and a stray non-CT file."""
    from pathlib import Path

    import dicomexport
    import numpy as np

    table = structure_metrics._schneider_table(
        Path(dicomexport.__file__).parent / "defaults/ct_to_material/HUtoMaterialSchneider.txt")
    stored = {3.0: [[0, 500], [1000, 1500]], 0.0: [[100, 200], [300, 400]], 6.0: [[2000, 0], [0, 2000]]}
    for name, z in zip(("a.dcm", "b.DCM", "c"), (6.0, 3.0, 0.0)):
        _write_ct_slice(tmp_path / name, z, np.array(stored[z]), slope=2.0, intercept=-1000.0)
    (tmp_path / "zz_rtstruct.dcm").write_bytes(b"not a CT")

    ct = structure_metrics._load_ct(tmp_path, table)

    hu = np.array([stored[z] for z in (0.0, 3.0, 6.0)], dtype=float) * 2.0 - 1000.0
    assert ct.densities.dtype == np.float32
    assert ct.densities == pytest.approx(table.density(hu), rel=1e-6)
    assert ct.voxel_volume_cm3 == pytest.approx(2.0 * 0.5 * 3.0 / 1000.0)
