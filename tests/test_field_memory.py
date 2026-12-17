"""The field memory estimate and the thread count it allows (#81, #175)."""

from types import SimpleNamespace

import numpy as np
import pytest

from pregdos import field_memory
from pregdos.field_memory import GIB, MIB


@pytest.mark.parametrize("reports, expected", [
    (set(), 8),                                        # TOPAS reports the sum by default
    ({"Sum"}, 8),
    ({"Sum", "Standard_Deviation"}, 24),               # first and second moment, and a count
    ({"Mean"}, 24),
    ({"Count_In_Bin"}, 8),
    ({"Sum", "Min", "Max"}, 24),
])
def test_bytes_per_bin_follow_what_tsvbinnedscorer_allocates(reports, expected):
    assert field_memory._bytes_per_bin(reports) == expected


FIELD = """\
s:Ge/Patient/CloneRTDoseGridFrom     = "../dicom/RD.dcm"
s:Sc/Dose/Quantity                   = "DoseToWater"
s:Sc/Dose/Component                  = "Patient/RTDoseGrid"
s:Sc/LETd/Quantity                   = "ProtonLET"
s:Sc/LETd/Component                  = "Patient/RTDoseGrid"
s:Sc/DoseGamma_CTV/Quantity          = "EnergyDeposit"
s:Sc/DoseGamma_CTV/Component         = "Patient"
i:Sc/DoseGamma_CTV/XBins             = 1
i:Sc/DoseGamma_CTV/YBins             = 1
i:Sc/DoseGamma_CTV/ZBins             = 1
sv:Sc/DoseGamma_CTV/Report           = 2 "Sum" "Standard_Deviation"
s:Sc/DoseNeutron_Grid/Quantity       = "DoseToMedium"
s:Sc/DoseNeutron_Grid/Component      = "ScoringGrid"
i:Ge/ScoringGrid/XBins               = 10
i:Ge/ScoringGrid/YBins               = 20
i:Ge/ScoringGrid/ZBins               = 30
sv:Sc/DoseNeutron_Grid/Report        = 2 "Sum" "Standard_Deviation"
s:Sc/Mask/Quantity                   = "StepCount"
s:Sc/Mask/Component                  = "Patient"
s:Sc/Off/Quantity                    = "DoseToWater"
s:Sc/Off/Component                   = "Patient"
b:Sc/Off/Active                      = "False"
s:Sc/Off/Component2 = "not a scorer parameter that matters"
"""


def test_each_scorer_gets_its_grid_and_its_bytes_per_bin():
    found = {s.name: (s.bins, s.bytes_per_bin) for s in field_memory.scorers(FIELD, (10, 10, 10), (5, 10, 10))}

    assert found == {
        "Dose": (500, 8),                 # the RTDOSE grid, sum only
        "LETd": (500, 16),                # and the LET's denominator sub-scorer
        "DoseGamma_CTV": (1, 24),         # one bin restricted to a structure
        "DoseNeutron_Grid": (6000, 24),   # the box's own binning, with SD
        "Mask": (1000, 8),                # the whole CT
    }


def test_an_axis_the_scorer_does_not_bin_keeps_its_component_binning():
    """TsVScorer takes each axis's bins from the scorer when given, else from the component,
    axis by axis: XBins = 1 alone leaves Y and Z as they are."""
    text = """\
s:Sc/Profile/Quantity       = "DoseToWater"
s:Sc/Profile/Component      = "Patient"
i:Sc/Profile/XBins          = 1
s:Sc/Grid/Quantity          = "DoseToWater"
s:Sc/Grid/Component         = "Patient/RTDoseGrid"
i:Sc/Grid/ZBins             = 2
s:Sc/Box/Quantity           = "DoseToWater"
s:Sc/Box/Component          = "Box"
i:Sc/Box/YBins              = 4
i:Ge/Box/XBins              = 10
i:Ge/Box/YBins              = 20
i:Ge/Box/ZBins              = 30
s:Sc/Tube/Quantity          = "DoseToWater"
s:Sc/Tube/Component         = "Tube"
i:Sc/Tube/ZBins             = 5
s:Ge/Tube/Type              = "TsCylinder"
i:Ge/Tube/RBins             = 3
i:Ge/Tube/PhiBins           = 7
"""
    found = {s.name: s.bins for s in field_memory.scorers(text, (512, 256, 100), (50, 40, 30))}

    assert found == {"Profile": 256 * 100, "Grid": 50 * 40 * 2, "Box": 10 * 4 * 30, "Tube": 3 * 7 * 5}


def test_the_structures_topas_keeps_membership_of():
    """Filters -- active or not, TOPAS reads them all --, material overrides and colours."""
    text = """\
sv:Sc/Dose_CTV/OnlyIncludeIfInRTStructure      = 1 "CTV"
sv:Sc/Dose_Body/OnlyIncludeIfInRTStructure     = 2 "Body" "CTV"   # CTV again
b:Sc/Dose_Body/Active                          = "False"
sv:Sc/Outside/OnlyIncludeIfNotInRTStructure    = 1 "Fetus"
sv:Ge/Patient/MaterialByRTStructNames          = 2 "Hip implant" "Body"
sv:Ge/Patient/MaterialByRTStructMaterials      = 2 "Steel" "G4_WATER"
sv:Ge/Patient/ColorByRTStructNames             = 1 "Bladder"
# sv:Sc/Old/OnlyIncludeIfInRTStructure         = 1 "Commented"
"""
    assert field_memory.structure_names(text) == {"CTV", "Body", "Fetus", "Hip implant", "Bladder"}


def test_threads_are_lowered_to_the_most_that_fit_and_never_below_one():
    memory = field_memory.FieldMemory(fixed=4 * GIB, scorers=GIB)

    assert memory.at(3) > memory.at(2) > memory.at(1)
    assert memory.threads_within(memory.at(16), 16) == 16
    assert memory.threads_within(memory.at(5), 16) == 5
    assert memory.threads_within(memory.at(5) + GIB // 2, 16) == 5
    assert memory.threads_within(GIB, 16) == 1          # nothing fits: one thread, not zero
    assert memory.threads_within(100 * GIB, 4) == 4     # never more than asked for


def test_the_fixed_part_grows_with_the_ct_and_its_materials():
    small = field_memory.fixed_bytes(46_000_000, 2)
    assert field_memory.fixed_bytes(172_000_000, 2) > small
    assert field_memory.fixed_bytes(46_000_000, 2800) - small == 2798 * field_memory.BYTES_PER_MATERIAL
    # A bit a voxel for each structure TOPAS keeps membership of: 100 of them on a 172 M-voxel CT.
    assert field_memory.fixed_bytes(172_000_000, 2, 100) - field_memory.fixed_bytes(172_000_000, 2) \
        == 100 * 172_000_000 // 8


@pytest.mark.parametrize("value, expected", [
    ("16G", 16 * GIB),
    ("16000", 16000 * MIB),               # sbatch --mem: megabytes without a suffix
    ("512M", 512 * MIB),
    ("1.5T", int(1.5 * (1 << 40))),
    ("64gb", 64 * GIB),
    ("", None),
    ("lots", None),
    ("0", None),                          # all of a node's memory: unknown here
])
def test_slurm_memory_is_read_as_sbatch_reads_it(value, expected):
    assert field_memory.parse_slurm_memory(value) == expected


def test_materials_are_the_distinct_ct_numbers_clamped_to_the_table():
    """As TsImagingToMaterialSchneider makes them: one per value met, out-of-range values
    folded onto the table's ends."""
    slices = [np.array([[-1000.0, 0.2], [0.0, 40.0]]), np.array([[-3000.0, 5000.0], [40.0, 3000.0]])]
    series = SimpleNamespace(hu_slices=lambda: iter(slices))

    # Table from -1000 up to, not including, 3000: -3000 joins -1000, 5000 and 3000 join 2999.
    assert field_memory.ct_materials(series, -1000, 3000) == 4      # -1000, 0, 40, 2999


def test_free_memory_is_unknown_off_linux(monkeypatch):
    monkeypatch.setattr(field_memory.sys, "platform", "darwin")
    assert field_memory.available_memory() is None


@pytest.mark.parametrize("structures, measured_gib", [(1, 1.36), (2, 2.06), (4, 3.47), (8, 6.28)])
def test_the_prepass_estimate_matches_the_head_phantom_runs(structures, measured_gib):
    """Vacuum, one thread, BODY and other structures of the 46.4 M-voxel head phantom (#175)."""
    raw = field_memory.prepass_bytes(46_399_488, structures) / field_memory.MARGIN / GIB
    assert raw == pytest.approx(measured_gib, rel=0.02)


def test_structures_per_prepass_run_are_the_most_that_fit_and_never_below_one():
    voxels = 46_399_488
    assert field_memory.structures_per_prepass_run(field_memory.prepass_bytes(voxels, 4), voxels, 35) == 4
    assert field_memory.structures_per_prepass_run(100 * GIB, voxels, 3) == 3      # never more than there are
    assert field_memory.structures_per_prepass_run(GIB, voxels, 35) == 1
