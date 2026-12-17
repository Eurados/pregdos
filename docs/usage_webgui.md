# Web GUI Usage

This page walks through a complete PregDos run in the Flask web interface.

For a local example study, use:

```text
res/test_studies/DCPT_headphantom/
```

That directory contains a DICOM CT series, RTSTRUCT, RTPLAN, and RTDOSE files for a small
head phantom. See its local `README.md` for dose-reference details.

## 1. Start PregDos

Start the webserver as described in [Installation](installation.md), then open:

```text
http://localhost:5000
```

The main navigation has:

- **New simulation**: upload and configure a study.
- **Tasks**: view converted/running/completed runs.
- **About**: runtime versions and toolchain checks.

### Signing in

Most installations have no login at all and go straight to the dashboard. Where the site has
turned authentication on, PregDos shows a sign-in form first.

**Which password?** The sign-in form says, under the password box — read that line, because
the answer differs between sites. It is commonly the **file-share (Samba) password**, and it
is usually *not* the password you use to log into the PC. Ask rather than guessing: repeated
failures are recorded and, depending on the site, can lock the account you share with the file
server.

Two messages are worth telling apart:

- *"Incorrect username or password"* — retype it. Note that usernames are case-sensitive.
- *"That password is correct, but this account is not authorised to use PregDos"* — the
  password was right and nothing is wrong with your typing. The account has not been granted
  access; where sign-in goes through the file server, that usually means the account is
  missing the group membership the shares require. Ask the administrator to add it.
- *"Sign-in is temporarily unavailable"* — nothing to do with your account. The server PregDos
  checks passwords against is not answering. Tell the administrator; the reason is in the log.

Your name and a **Sign out** button appear at the right-hand end of the navigation bar once
you are signed in.

A sign-in lasts 12 hours, and ends after 60 minutes with no activity. Watching a task page
does **not** count as activity — the page refreshes itself every few seconds, but that is the
browser, not you. So a run left open overnight will show the sign-in form in the morning; sign
in again and the task page comes straight back, with the run unaffected. Nothing you have
submitted is lost by signing out or by timing out: runs continue on the server regardless.

Everyone who can sign in sees every study on the server. There is no per-user separation of
studies, so treat what you upload as visible to all PregDos users at your site.

## 2. Upload A Study

Open **New simulation**.

Provide:

- A DICOM study, either as a ZIP or as a folder upload.
- A beam model CSV, chosen from the site's dicomexport configuration directory or uploaded.
  The page preselects the directory's default; with several beam models and no default it
  asks you to choose. For the head phantom example, use one of the DCPT beam models.
- A CT-number-to-material table in TOPAS Schneider format, indexed by Hounsfield units and
  prepared for your site's CT calibration, chosen the same way. Producing it is an external
  step. It is pasted into every generated TOPAS file, so it must be UTF-8 text.

The chosen files are copied into the study, so later changes to the site's directory do not
change a study that was already uploaded.

**The table is checked when you upload**, whether it comes from the site's directory or from
your computer. TOPAS reads its `DensityCorrection` vector without a bounds check, so a faulty
table does not stop a run: it runs on with undefined densities. PregDos therefore refuses a
table, naming the numbers and the fix, when:

- it is not UTF-8 text, or `ImagingToMaterialConverter` is not `"Schneider"`;
- a vector's declared count differs from its values, or a parameter is defined twice;
- `DensityCorrection` does not have exactly `sections[-1] - sections[0]` values, where `sections`
  is `SchneiderHounsfieldUnitSections` (TOPAS aborts otherwise);
- `MinImagingValue` (-1000 if the table does not set it) differs from `sections[0]`. That is the
  only setting that keeps TOPAS's lookup inside the vector. A table whose sections start at
  -1024 needs `i:Ge/Patient/MinImagingValue = -1024`.

What cannot be checked is whether the table expects the quantity your images hold: Hounsfield
units or stopping-power ratio. DICOM's `RescaleType` can read `HU` even on a derived
stopping-power map. Choosing the right table stays your responsibility; the `HUtoMaterial*` and
`SPRtoMaterial*` filename convention helps.

When no site directory is configured, the page offers **the examples shipped with
dicomexport** and says so in a warning: DCPT's beam models, and the OpenTOPAS example
`HUtoMaterialSchneider.txt`, whose density corrections are XiO-specific. They are not a
calibration for your scanner; see dicomexport's notes on
[the table's input contract and numerical assumptions](https://github.com/nbassler/dicomexport/blob/v2.0.0/dicomexport/defaults/ct_to_material/README.md)
and [the beam models](https://github.com/nbassler/dicomexport/blob/v2.0.0/dicomexport/defaults/beam_models/README.md).
To set up the site's own directory, see [the installation guide](installation.md#the-sites-dicomexport-data).
`patient.mass_g` in the structure metrics sums the whole CT grid, so with the example table
the air around the patient counts at about 9.4 times its real density.

PregDos flattens nested uploads into a study directory while keeping the original DICOM files
under that study's `dicom/` subdirectory.

> **Name the upload after the case, not the patient.** The study name is taken from the ZIP
> filename or the dropped folder's name — nothing is read out of the DICOM — and it then
> appears in the URL, in browser history, in the server's directory names and in the audit
> log. `PAT_0012.zip` keeps identifiers out of all four; `Jensen_Hanne_1954.zip` puts them in
> all four. The DICOM inside is untouched either way.

The DICOM study must contain the required RT modalities:

- CT series
- RTSTRUCT
- RTPLAN / RT Ion Plan
- RTDOSE

## 3. Configure Scorers

After upload, the setup page lets you choose scorer options and structures.

For a minimal completed run with the head phantom:

1. Select the target structure, such as `CTV`.
2. Keep the built-in in-field `DoseToWater` scorer if you want an RTDOSE comparison.
3. Add the structure scorers you want to report, such as neutron dose equivalent or gamma dose.
4. Choose the number of histories per field. For a quick smoke test, use a small value and tick
   **Single batch (no error bars)**: each field then runs as one batch instead of ten, and its results have no
   statistical uncertainty. For meaningful results, use a production history count appropriate
   to the study, and leave Single batch unticked. If a field has too few histories for its ten
   batches, the conversion page says so and how many it needs.
5. Optionally tick **Dose-averaged LET** and/or **Track-averaged LET** under **In-field LET**,
   to add LET to the RTDOSE export (see [LET in the RTDOSE export](#let-in-the-rtdose-export)).
   Both need the in-field dose scorer, and each adds to the run time.

### Material overrides

For a patient with a metal implant, or a structure drawn over an artefact, give the structure a
material in place of the CT conversion under **Material overrides**: choose a structure from the
RTSTRUCT and a material for it, one row each.

- The materials offered are those the site defines in `materials.txt` of its dicomexport
  configuration directory (see [the installation guide](installation.md#the-sites-dicomexport-data)),
  then a few TOPAS already knows: `Vacuum`, `Steel` (8.027 g/cm³), `G4_AIR`, `G4_WATER` and `G4_Ti`.
  dicomexport's shipped `materials.txt` defines `ImplantSteel`, DCPT's steel at 7.8 g/cm³. A site
  that needs another material adds its TOPAS `Ma/` lines to `materials.txt`.
- **Order matters.** Where structures overlap, TOPAS uses the first row, so list implants before the
  body.
- An overridden structure does not need to be scored.
- dicomexport refuses a structure TOPAS would build differently from the RTSTRUCT: one with a hole,
  an open contour, no closed contour, a contour off the CT slices, or a name TOPAS cannot match.
  The setup page then shows why, with your choices kept.
- A structure that is both scored and overridden is warned about: TOPAS uses the chosen material,
  but the structure's mass, which some scorers are normalised by, is still computed from the CT
  numbers.

Each generated TOPAS file records its overrides (`# MATERIAL_OVERRIDE:` in its header) and carries
the pasted `materials.txt` with its SHA-256.

After conversion, the page also shows dicomexport's warnings, for example spots that round away at
low statistics.

A dose-only recalculation is a valid setup: tick no structures at all and keep the in-field
`DoseToWater` scorer. The run then produces its dose cube and nothing else, and the result page
offers the RTDOSE export on its own.

The setup page refuses only the empty combination — no structures **and** the in-field scorer
unticked. That generates TOPAS inputs with no scorer in them, so the run would consume its full
compute time and produce nothing downloadable. PregDos sends the form back instead of queueing
it, keeping what you entered.

PregDos structure scoring is TOPAS-native: it uses RTSTRUCT filtering in TOPAS and a mask
pre-pass on the CT grid. The input data therefore needs valid CT geometry and RTSTRUCT contours
that TOPAS can rasterize. For the normalization details, see [Scorer Normalization](normalization.md).

## 4. Convert To TOPAS

Submit the setup form to generate TOPAS input files.

PregDos creates a new run directory under the uploaded study and runs `dicomexport` with that
run directory as the current working directory. The generated TOPAS inputs contain relative
paths and are meant to be executed from the same directory where they were generated.

After conversion, review the generated field files and submit the run.

## 5. Run TOPAS

When you submit the run, PregDos selects an executor:

- `slurm` when `PREGDOS_EXECUTOR=slurm`, or when `PREGDOS_EXECUTOR=auto` and `sbatch` is
  available.
- `local` when `PREGDOS_EXECUTOR=local`, or when `auto` does not find SLURM.

On SLURM, a **Partition** dropdown sits next to the submit button. It lists the partitions
`sinfo` shows, by name, each with its CPUs and memory per node and its time limit. Partitions
that are down are greyed out. The preselected partition is the one the run last went to (for a
rerun), else the site's `[scheduler] partition`, else SLURM's own default partition, so the run
always names the partition it goes to. `[scheduler] partitions` can narrow the list. If `sinfo`
cannot be read, the page says where the run goes instead. On the local backend there is no
dropdown.

The run detail page shows the status and progress for each field. Local runs are processed by
a FIFO scheduler. SLURM runs record the submitted job IDs and the partition. The run page
shows the partition next to the backend, and the CSV and PDF reports show it under
**Executed on**, in the same words.

### Fewer threads when memory is short

TOPAS keeps a copy of every scored grid for each thread, plus one more. A field on many
threads can therefore need several times the memory of the same field on one. Before a field
starts, PregDos estimates its memory from the CT, the materials TOPAS will make from it, the
structures it scores or overrides, and the scored grids, and lowers the thread count until the estimate fits:

- on the local backend, what the machine has free when the run starts, less 2 GiB for the web
  process;
- on SLURM, `[scheduler] memory`. When `memory` is empty, or `0` (all of a node's memory),
  PregDos does not know the job's limit and leaves the thread count alone.

Each lowering is shown on the run page, with the estimate. For the head phantom with dose and
LETd scored, on a machine with 6.5 GiB free: "topas_field01.txt runs on 5 threads instead of
12, to fit the memory: it needs about 9.0 GiB on 12 and 6.2 GiB on 5, and 6.5 GiB is free on
this machine". On SLURM the job then also asks for that many CPUs. The
thread count is never raised, and a run is never refused: a field that does not fit even on
one thread runs on one, with a warning that it may run out of memory. Fewer threads make a
field slower, not less accurate.

The structure-mask pre-pass is fitted to the same memory the other way round: it always runs
on one thread, and masks as many structures in one TOPAS run as fit, one when the memory is
not known. Fewer runs are quicker, since each reads the CT again.

The estimate is calibrated on OpenTOPAS 4.3.0 with PregDos's default physics, and adds 10 %.
The details are in `pregdos/field_memory.py`.

Every field writes:

- `<field>.log`
- `<field>.exit_code`
- scorer CSV files
- optional DICOM dose files

The run state is read from files on disk, so it survives webserver restarts.

## 6. Review Results

When the run completes, open **Tasks** and choose **View** for the run.

The scorer result table shows:

- scorer name
- structure
- quantity
- field
- dose
- statistical uncertainty (empty for a single-batch run; see
  [Spot mode](installation.md#spot-mode) for how it is computed)
- unit

Displayed values are human-readable. The downloadable CSV keeps raw numeric values and
provenance.

## 7. Download Outputs

The result page groups downloads under **Downloads**:

- **CSV**: raw numeric results, provenance, histories, and normalization audit fields.
- **PDF**: formatted dose report for review and archiving.
- **RTDOSE**: DICOM dose export for TPS import, when TOPAS DICOM dose files are available.

A run with no structures selected has no scorer results to report, so it offers **RTDOSE**
alone: the CSV and PDF summarise structure scorers and would be empty reports.

The RTDOSE download is `<study>__<run id>_rtdose.zip` and unpacks to a folder of the same name.
It holds one folder per plan for Eclipse's DICOM Import, because Eclipse drops field doses that
come with a plan dose for the same plan. The plan dose is one plan, and the fields' doses are
another:

```text
<study>__<run id>_rtdose/
  README.txt
  1_dose_plan/    rtplan.dcm, rtdose_plan.dcm                      <Plan ID>_MCDose
  2_dose_fields/  rtplan.dcm, rtdose_field01.dcm, ...              <Plan ID>_MCDoseF
  3_dLET_plan/    rtplan.dcm, rtdose_dlet_plan.dcm                 <Plan ID>_MCdLET   with dLET
  4_dLET_fields/  rtplan.dcm, rtdose_dlet_field01.dcm, ...         <Plan ID>_MCdLETF  with dLET
  5_tLET_fields/  rtplan.dcm, rtdose_tlet_field01.dcm, ...         <Plan ID>_MCtLETF  with tLET
```

Each folder's `rtplan.dcm` is an unapproved copy of the plan with new UIDs, and its doses
reference that copy. In a `*_fields/` folder, each field's dose is attached to its beam. The
README lists the fields by BeamNumber and beam name. The Plan IDs stay within 13 characters: Eclipse reserves the rest of DICOM's 16 for a
running number and cuts the ID on the first edit. So the end of the Eclipse Plan ID is cut to
make room for the tag, and the plan name carries the full ID and the run. Before importing a new
run of the same plan, delete the previous plans in Eclipse, since their Plan IDs are the same.
The created Plan IDs and UIDs are shown next to the download once the export exists, which is
the first time it is downloaded.

### LET in the RTDOSE export

With **Dose-averaged LET** (dLET) or **Track-averaged LET** (tLET) ticked on the setup page,
dicomexport adds TOPAS's `ProtonLET` scorer next to the in-field dose (`--dlet`, `--tlet`), and
the export adds the LET as plans of their own, in the folders shown above. They are estimates,
not for RBE or other modelling, and the bundle's `README.txt` lists their limitations for
whoever imports them. Read them with care:

- **keV/µm, shown as Gy.** Eclipse loads only dose, so the LET is stored in an RTDOSE that says
  Gy. The values are LET in keV/µm, with no RBE, plan scaling or fractions applied. The series is
  named `PregDos TOPAS LET in keV/um - not dose`, and each object's DoseComment says the same.
- **Protons only, mass LET in the voxel's own material.** TOPAS scores the LET of protons,
  primary and secondary, as the stopping power divided by the density of the voxel's material:
  close to the LET in water in soft tissue and lung, about 10 % lower in bone, and not the LET
  in the tissue itself (that is the value times the density). TOPAS looks up the stopping power at each step's starting
  energy, not its mean energy (Cortés-Giraldo and Carabe 2015), and steps end at voxel
  boundaries, so the LET depends on the dose grid's voxel size. It is worst for stopping
  protons: TOPAS covers a proton's last ~100 µm in one or two long steps, each scored at the LET
  of its start energy (15–30 keV/µm), so dLET is too low at the distal edge. dicomexport's README has the details.
- **Masked where the dose is low.** Where few protons reach a voxel, the LET is noise, with
  single steps up to ~100 keV/µm. The export sets LET to 0 where the dose is below 2 % of its
  maximum: each field's LET by that field's dose, the plan dLET by the plan dose. The fraction is
  `[export] let_dose_threshold` in config.toml.
- **Plan dLET** is the dose-weighted mean of the fields' dLET, voxel by voxel:
  `Σ D_f · dLET_f / Σ D_f`, with `D_f` each field's dose to water as exported. Within a field,
  TOPAS weights by the energy its protons and their electrons lose in the voxel's own material,
  so the combination mixes dose to water with dose to medium: an approximation.
- **No plan tLET.** Combining the fields' tLET would need the proton fluence of each field,
  which is not scored, so tLET is exported for the fields only.
- **No sums.** Eclipse may add up the fields of `4_dLET_fields` or `5_tLET_fields` and show the
  sum as the plan's total. A sum of LETs is not a LET; for the plan, use `3_dLET_plan`.

The loose `rtdose_dlet_*.dcm` and `rtdose_tlet_*.dcm` files, like the dose ones, reference the
clinical plan, for Import Dosegrid.

The **Files** table lists generated TOPAS inputs, logs, scorer CSV files, DICOM dose files, and
metadata files from the run directory.

## 8. Rerun Or Queue Another Run

Use **Rerun** to submit the same generated TOPAS field files again. PregDos clears stale run
outputs before resubmitting so a previous result cannot be mistaken for a new result.
On SLURM, Rerun offers the partition dropdown too, preselected with the partition the run last
went to. To move a run to another partition, cancel it, choose another and rerun.

Use **New simulation** to upload another study or create another conversion of the same study.
Each conversion gets a new `run_<timestamp>` directory.
