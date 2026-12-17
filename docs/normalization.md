# Scorer Normalization

Why some structure results are divided by a **mass** and others are rescaled by a **volume**
ratio, and why the two are not interchangeable.

Relevant issue: [#50](https://github.com/Eurados/pregdos/issues/50).

---

## Design choice: score structures on the CT grid

PregDos reports a mean dose per RT structure **on the native CT voxel grid**. It does not build
or overlay a separate RTDOSE dose grid for structure scoring.

That is deliberate:

- **Memory.** The CT voxel grid is loaded anyway, so structure scoring reuses it. Adding a
  clinical RTDOSE grid means allocating and tracking a second full voxel grid, which is exactly
  the pattern that can exhaust memory on large cases.
- **Coverage.** The CT covers the whole patient. Out-of-field structures such as the fetus can
  be scored even when they lie outside the clinical RTDOSE grid.
- **Runtime and geometry.** Scoring happens only in the CT geometry, not in a dose grid layered
  on top of it, which keeps the setup simpler and modestly faster.

The structure workflow is:

1. **Mask pre-pass.** A cheap TOPAS run per structure writes its binary mask on the native
   CT grid (`SetBinToMinusOneIfNotInRTStructure`).
2. **Metrics.** From that mask plus the CT Hounsfield units and the Schneider HU-to-density
   table already embedded in the TOPAS input, PregDos computes each structure's volume and
   mass.
3. **Renormalization.** The production single-bin scorer result is converted or rescaled using
   those structure metrics, as described below.

All PregDos doses are physical absorbed dose (Gy) or equivalent dose (Sv). PregDos does not
apply proton RBE. A clinical Eclipse proton RTDOSE is commonly stored as
`Gy(RBE) = physical dose-to-water x 1.1`, so compare those separately from physical
`DoseToWater`.

The method has been checked against a full in-field RTDOSE cube on the Eclipse grid: the
cube's CTV mask mean reproduces the mask/metrics route to about 1.4%, and lands within about
8% of the Eclipse RTDOSE CTV mask mean. This is a mean-to-mean comparison, not a comparison
against the hotter single-point centroid.

---

## How the mask pre-pass works

Written by `write_prepass_input()` in `pregdos/structure_metrics.py`, run before the fields,
and read back by `compute_metrics()`.

### Structures per TOPAS run

`structure_mask_prepass.txt` holds what every run shares: the geometry, a one-material table
(below), the dummy source and `Ts/NumberOfThreads = 1`. It is not run on its own. Each
`structure_mask_prepass_NN.txt` includes it and adds the mask scorers of some structures. The
shared file lists every structure against the input that masks it. The pre-pass job runs those
inputs in order, each once. A missing or empty input fails the job. When PregDos reads the
metrics, it checks that each listed input still holds the scorers of exactly its structures.
Older runs (#175) with mask scorers in the shared file itself still run as a single input.

The job writes one log, `structure_mask_prepass.log`, where each run's output follows a
`=== PregDos pre-pass: <file> ===` line. The first TOPAS failure ends the job and sets its
exit code.

How many structures go into one run is a trade between memory and time. A mask scorer covers
the whole CT, and TOPAS holds its sum array twice: the master and the worker thread each keep
one, even with one thread. With TOPAS's bit of RTSTRUCT membership, a structure costs
**16.1 bytes a CT voxel** while TOPAS runs, 2.6 GiB for a 512×512×658 CT. With every structure
in one run, 35 structures needed about 90 GiB. But every run reads the CT and rasterises
anew, so fewer runs are quicker.

A conversion writes one structure a run. When the run is submitted (SLURM) or starts
(local), `executor._group_prepass` regroups them into as many structures a run as fit the
memory a run may take, the same budget the fields' thread counts are fitted to: on SLURM
`[scheduler] memory`, locally what is free less 2 GiB. The estimate is
`field_memory.prepass_bytes`: 15 B a CT voxel, plus 16.1 B a voxel a structure, plus 10 %,
within 1 % of the head phantom's runs with 1, 2, 4 and 8 structures (1.36, 2.06, 3.47 and
6.28 GiB). Without a budget, a run masks one structure, and the peak is that of one structure
however many are selected. A regrouping keeps each mask's file name.

### The scorer

One scorer per requested structure:

```
s:Sc/PregDosMask_Fetus/Quantity                        = "StepCount"
s:Sc/PregDosMask_Fetus/Component                       = "Patient"
b:Sc/PregDosMask_Fetus/SetBinToMinusOneIfNotInRTStructure = "True"
sv:Sc/PregDosMask_Fetus/OnlyIncludeIfInRTStructure     = 1 "Fetus"
s:Sc/PregDosMask_Fetus/OutputType                      = "binary"
s:Sc/PregDosMask_Fetus/OutputFile                      = "structure_mask_Fetus"
```

`SetBinToMinusOneIfNotInRTStructure` is the parameter that makes this work. It stamps **−1**
into every voxel outside the ROI, so the *sign* of a bin is its membership flag. Without it,
"outside the structure" and "inside but scored zero" are indistinguishable and no mask can be
recovered.

Two details are load-bearing:

- **`Component = "Patient"` with no `XBins`/`YBins`/`ZBins`.** The scorer inherits the full CT
  grid, so the mask has exactly one bin per CT voxel. This is what lets the mask index the CT
  HU array directly.
- **`Quantity = "StepCount"`** is simply the cheapest quantity available. The values are never
  used; only their sign is.

### The source

A throwaway beam that fires a single history:

```
s:So/PregDosMaskDummy/BeamParticle            = "gamma"
d:So/PregDosMaskDummy/BeamEnergy              = 1 MeV
i:So/PregDosMaskDummy/NumberOfHistoriesInRun  = 1
d:Ge/PregDosMaskSourcePosition/TransZ         = -900 mm
```

The RTSTRUCT rasterization happens when TOPAS builds the geometry, not during transport. The
single gamma exists only to make TOPAS reach the point where it writes scorer output.

### One material: vacuum

The pre-pass does not use the run's CT-number-to-material table. It uses a Schneider table
with a single HU value, hydrogen at 1e-25 g/cm³, which is the composition and density of
`G4_Galactic`. TOPAS clamps every HU value outside a table to its ends, so the whole CT becomes
one material. Structure membership is geometry, the RTSTRUCT contours against the CT voxels,
and does not depend on materials: the masks are identical voxel for voxel to those made with
the run's own table. What the table did cost is one material per distinct HU value, 2809 on a
head CT, each with its physics tables. On a 46 M-voxel head CT that was 3.7 GiB and about
50 s per run before any mask was written; with vacuum it is 0.7 GiB and a few seconds. What
remains is reading the CT and rasterising the structure, which for a large structure such as
the body outline takes about 20 s.

The masses therefore take the table from a field input, not from the pre-pass
(`_run_material_table`).

### Reading the mask

PregDos selects CT slices by the DICOM `Modality` header, including files with uppercase
extensions or no extension. The memory estimate and the metrics use the same slice list.

TOPAS writes one little-endian `float64` per CT voxel to `structure_mask_<structure>.bin`.
A value of `>= 0` means the voxel is inside the structure. PregDos checks the bin count
against the CT voxel count and verifies that it read every bin before replacing the file.
If any expected mask is missing, empty or incomplete, PregDos withholds the structure
metrics and reports the problem. This includes masks for material overrides, since losing
one could hide an overlap warning. A complete set of cached metrics can still be used
after the masks have been archived.

The raw mask holds one bit of information in 64, 1.4 GB for a 512×512×658 CT. The first time
`compute_metrics()` reads it, it reads it in chunks, writes the membership bit-packed to
`structure_mask_<structure>.npz`, and then deletes the `.bin` and its `.binheader`. The
`.npz` holds `bits`, which is `np.packbits` of the C-ordered (slice, row, column) mask, and
`shape`; it is compressed, and a few kB for a typical structure. To read one:

```python
with np.load("structure_mask_Fetus.npz") as stored:
    shape = tuple(stored["shape"])
    mask = np.unpackbits(stored["bits"], count=np.prod(shape)).view(bool).reshape(shape)
```

The compact file is written under a temporary name and renamed into place before the `.bin`
is deleted, so a computation stopped at any point leaves one of the two to read. The masks
are **not** deleted after `structure_metrics.json` is written. They cost only disk, and the
run directory is reaped on the retention schedule. Keeping them means an incomplete metrics
computation can be retried instead of becoming permanent. During compaction, **Download All**
can include some masks as raw files with their headers and others as compact files. Each
mask is included once.

`compute_metrics()` runs in the web request that first needs the metrics, so it keeps its own
memory down as well. It converts the CT to densities one slice at a time and keeps only the
densities, as `float32`, and it holds one boolean mask at a time plus one per override. That
is about 6 bytes a CT voxel, where loading the whole CT and its density lookup at once took
about 50: on a 46 M-voxel head CT the peak went from 2.3 GiB to 0.4 GiB. The masses are
summed in `float64`; they agree with the earlier `float64` densities to within 1e-8.

### Why the pre-pass grid cannot drift from the run's

`write_prepass_input()` does not synthesize a geometry. It copies the relevant parameters
verbatim out of one of the run's own generated field inputs:

the whole `Ge/Patient/*` block (`DicomDirectory`, `DicomOriginX/Y/Z`,
`DicomModalityTags`, `CloneRTDoseGridFrom`, `TransX/Y/Z`, `RotX/Y/Z`, `Parent`, `Type`,
`IgnoreInconsistentFrameOfReferenceUID`), `Rt/Plan/IsoCenterX/Y/Z`, and the `Ge/World/*`
block. The authoritative list is `parameters` at the top of `write_prepass_input()`.

So the pre-pass rasterizes the structure through the same DICOM and the same geometry the
production fields use. Only the materials differ, and they do not enter the rasterization
(see [One material: vacuum](#one-material-vacuum)). That is what turns the invariant at the
end of this document from an assumption into something the code enforces: the mask defining
the denominator and the `OnlyIncludeIfInRTStructure` filter defining the numerator are
produced by the same voxelization, so they cannot disagree at the boundary voxels.

---

## The root cause: TOPAS's denominator is the whole patient

Every structure scorer PregDos writes is attached to the full CT volume with a single bin
(`pregdos/topas_scorer.py`):

```
s:Sc/<name>/Component = "Patient"
i:Sc/<name>/XBins     = 1
i:Sc/<name>/YBins     = 1
i:Sc/<name>/ZBins     = 1
sv:Sc/<name>/OnlyIncludeIfInRTStructure = 1 "Fetus"
```

`OnlyIncludeIfInRTStructure` suppresses *scoring* outside the ROI, but it does **not** shrink
the bin. The single bin remains the entire patient box. Whatever TOPAS divides by, it divides
by the whole CT grid — never by the contour.

That one fact drives everything below. What the correction has to be depends entirely on
whether the scored quantity is **extensive** (a sum, no denominator) or **intensive** (TOPAS
already divided).

---

## Extensive quantities → normalize by structure **mass**

`EnergyDeposit` — used by the gamma, proton and other absorbed-dose structure scorers — is a
plain sum in MeV. TOPAS applies no denominator at all, so **nothing is diluted**; you simply do
not have a dose yet.

Converting to Gy means dividing by a mass, because absorbed dose *is* energy per unit mass:

$$D_\text{ROI} = \frac{E_\text{ROI}}{m_\text{ROI}}$$

This is `structure_metrics.energy_deposit_to_gy()`:

```python
factor = MEV_PER_G_TO_GY / mass_g
```

The mass is the ROI's real mass — HU → density via the CT-number-to-material table, summed over the RTSTRUCT
mask from the pre-pass. This is not a correction. It is the physically correct denominator,
being supplied for the first time.

Reported in the CSV as `mass_normalized = yes`.

### Why not score `DoseToMedium` directly and skip this?

Because for a single-bin scorer on `Patient`, TOPAS's `DoseToMedium` denominator is the
patient-box mass, not the ROI mass — the same dilution problem described below. Scoring the
raw energy and supplying the denominator ourselves sidesteps it entirely and is exact. Hence
`absorbed_quantity = "EnergyDeposit" if is_structure else "DoseToMedium"`.

---

## Intensive quantities → rescale by the **volume** ratio

`DoseToWater` and `AmbientDoseEquivalent` (H\*(10)) are intensive: TOPAS *has* already divided
— but over the whole patient box instead of the ROI. The reported value is the ROI's energy
smeared across the entire patient, and is too small by exactly the geometric dilution factor:

$$f = \frac{V_\text{patient}}{V_\text{structure}}$$

This is `structure_metrics.fluence_volume_correction_factor()`. Reported in the CSV as
`volume_normalized = yes`.

The correction is **exact**, not an approximation. No uniformity assumption enters, because the
numerator only ever received ROI contributions:

$$D_\text{TOPAS} = \frac{E_\text{ROI}}{\rho_w V_\text{patient}}
\quad\Longrightarrow\quad
D_\text{TOPAS} \cdot \frac{V_\text{patient}}{V_\text{ROI}} = \frac{E_\text{ROI}}{\rho_w V_\text{ROI}} = D_\text{ROI}$$

### Why volume and not mass — the part that is easy to get wrong

`DoseToWater`'s denominator is the mass of **water** filling the bin, $\rho_w V_\text{bin}$,
and $\rho_w$ is constant. The density therefore *cancels in the ratio* and only the volume
survives. `AmbientDoseEquivalent` is fluence-based (track length per unit volume), so its
denominator is likewise purely geometric.

Applying a mass ratio $M_\text{patient}/M_\text{structure}$ to either would smuggle real tissue
density variation back into a quantity that by construction assumes water. **The mass ratio is
never the right correction for a dose quantity**, which is why no `mass_correction_factor` is
offered — see the note at the bottom of `structure_metrics.py`.

### Why not score `EnergyDeposit` for `DoseToWater` too, for one uniform scheme?

Because dose-to-water is not dose-to-medium, and it cannot be recovered from deposited energy
plus a mass. It requires the water-to-medium mass stopping-power ratio applied step by step,
which is exactly what TOPAS's native `DoseToWater` does internally. That scorer exists so
results can be compared against Eclipse (which reports dose to water), so it must stay native
and take the geometric correction as the only fix available.

---

## Summary

| Scored quantity | Kind | TOPAS denominator | PregDos applies | CSV flag |
|---|---|---|---|---|
| `EnergyDeposit` (gamma, proton, …) | extensive (MeV) | none | ÷ $m_\text{ROI}$ → Gy | `mass_normalized` |
| `DoseToWater` | intensive (Gy) | $\rho_w V_\text{patient}$ | × $V_\text{patient}/V_\text{ROI}$ | `volume_normalized` |
| `AmbientDoseEquivalent` | intensive (Sv) | $V_\text{patient}$ | × $V_\text{patient}/V_\text{ROI}$ | `volume_normalized` |

In one line: **mass** means *"TOPAS gave me raw energy and I am supplying the physically correct
denominator."* **Volume** means *"TOPAS already divided, by a volume-like denominator that was
too big, and I am rescaling it."*

Grid scorers (`Component = "ScoringGrid"`) are unaffected by all of this — they are binned
normally, TOPAS's denominator is the voxel, and neither correction is applied.

---

## The load-bearing invariant

The volume correction is only exact if $V_\text{patient}$ is **the same volume TOPAS used as its
bin denominator** — the full voxelized CT grid, not a body contour and not a nonzero-HU mask.

`compute_metrics()` satisfies this by construction:

```python
patient_voxels = int(ct.hu.size)              # every voxel of the CT array
patient_volume = patient_voxels * ct.voxel_volume_cm3
```

and it loads that CT from the `Ge/Patient/DicomDirectory` read out of the run's own TOPAS input,
so the grid is necessarily the one TOPAS voxelized.

**If anything ever crops or resamples the `Patient` component** — a CT sub-volume selection, a
cropped export, a different grid for the pre-pass than for the run — then $V_\text{patient}$ no
longer matches TOPAS's denominator and *every volume-normalized number is silently wrong* by the
ratio of the two definitions. Nothing in the current pipeline does this, but it is the
assumption to check first if `DoseToWater` or H\*(10) structure results ever look off by a
constant factor. See [How the mask pre-pass works](#how-the-mask-pre-pass-works) for the
parameter inheritance that currently keeps the pre-pass grid and the run grid identical.
