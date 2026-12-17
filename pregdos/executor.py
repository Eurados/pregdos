"""Run generated TOPAS input files, on SLURM or directly on this machine.

PregDos is used both inside the Docker image (which ships a SLURM controller) and on a
plain workstation that has nothing but a TOPAS installation.  This module hides that
difference behind :func:`submit_run`, choosing a backend automatically.

Completion state is a **file on disk**, never an in-process handle
--------------------------------------------------------------------
Both backends execute the *same* wrapped shell command for each field::

    topas <field>.txt > <field>.log 2>&1; echo $? > <field>.exit_code

so the rules for reading job state are identical either way:

* ``<field>.exit_code`` exists  -> the field finished; ``0`` is success, anything else is a
  failure whose diagnostics are in ``<field>.log``
* otherwise                     -> the field is still queued or running

Nothing is remembered in the Flask process, so status survives a webserver restart, and
there are no pids to poll and no zombies to reap.  The recorded SLURM job id / pid is used
only to cancel a run, never to decide whether it finished.

Working directory
-----------------
Every command runs with ``cwd`` set to the run directory.  The generated TOPAS input
references its DICOM and CT-number-to-material table by paths relative to that directory (see
:mod:`pregdos.studies`), so running it from anywhere else would not resolve.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import math
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path, PureWindowsPath
from textwrap import dedent
from typing import List, Optional

from . import config, field_memory, portable, provenance, results, structure_metrics, topas_include
from .textio import read_text_exact, read_text_lenient, write_text_exact

# Backend identifiers, also written into run.json.
SLURM = "slurm"
LOCAL = "local"

# Per-field status values.
QUEUED = "queued"
RUNNING = "running"
COMPLETED = "completed"
FAILED = "failed"
CANCELED = "canceled"

RUN_METADATA = "run.json"
CANCEL_MARKER = "run.cancelled"
LOCAL_SCHEDULER_LOCK = ".pregdos_local_scheduler.lock"


def topas_bin() -> str:
    """Path or name of the TOPAS executable.

    ``TOPAS_BIN`` wins over ``[paths] topas_bin``.  Read lazily -- never cached -- so tests
    can patch the environment and a site can override the config file.  (versions.topas_bin
    is the same resolver; the duplication predates the config file.)
    """
    return config.env_or("TOPAS_BIN", config.load().paths.topas_bin)


def _requested_backend() -> str:
    """``PREGDOS_EXECUTOR`` = ``auto`` (default) | ``slurm`` | ``local``."""
    return (os.environ.get("PREGDOS_EXECUTOR") or "auto").strip().lower()


def slurm_available() -> bool:
    """True when jobs can plausibly be handed to SLURM.

    We only check that ``sbatch`` is on PATH.  If the controller happens to be down,
    ``sbatch`` fails and its stderr is surfaced to the user -- which is more informative
    than a health probe on every submit.
    """
    return shutil.which("sbatch") is not None


def select_backend() -> str:
    """Resolve the configured backend, falling back to local execution."""
    requested = _requested_backend()
    if requested in (SLURM, LOCAL):
        return requested
    return SLURM if slurm_available() else LOCAL


# ---------------------------------------------------------------------------
# The wrapped command -- identical for both backends
# ---------------------------------------------------------------------------

def log_name(topas_file: str) -> str:
    return f"{Path(topas_file).stem}.log"


def exit_code_name(topas_file: str) -> str:
    return f"{Path(topas_file).stem}.exit_code"


def _cpus_per_task(topas_file: str) -> int:
    """Scheduler CPUs requested for one TOPAS input.

    The structure-mask pre-pass is intentionally single-threaded: it rasterises RTSTRUCT
    masks and writes large binary arrays, but does not need the full clinical transport
    thread count.
    """
    if Path(topas_file).name == "structure_mask_prepass.txt":
        return 1
    # Above the config lookup deliberately: a site setting cpus_per_task=32 must not inflate
    # a job that rasterises masks on one thread and would hold 31 cores idle.
    configured = config.load().scheduler.cpus_per_task
    if configured > 0:
        return configured
    return os.cpu_count() or 1


# `i:Ts/NumberOfThreads = N` as dicomexport writes it, with its own spacing.
_THREADS_RE = re.compile(r"^([ \t]*i:Ts/NumberOfThreads[ \t]*=[ \t]*)(-?\d+)", re.MULTILINE)
# `i:Ts/ShowHistoryCountAtInterval = N`: TOPAS logs the start of every N-th event.
_INTERVAL_RE = re.compile(r"^([ \t]*i:Ts/ShowHistoryCountAtInterval[ \t]*=[ \t]*)(-?\d+)", re.MULTILINE)
#: At most about this many event lines per batch, whatever the statistics.
MAX_EVENT_LINES_PER_BATCH = 1000


def geant4_block(events: int, threads: int) -> int:
    """Events each thread claims at a time: Geant4's default event modulo,
    ``int(sqrt(events // threads))``, at least 1."""
    return max(1, int(math.sqrt(events // max(1, threads))))


def history_interval(events: int, threads: int) -> int:
    """How often TOPAS should log an event start in a sources-mode batch of ``events`` (#95).

    A few times per Geant4 block, so progress can move while a round of blocks runs -- which
    matters at low statistics, where the first round holds most of a batch's protons -- and
    never more than about :data:`MAX_EVENT_LINES_PER_BATCH` lines, where the statistics are
    high and blocks are a small part of the batch anyway.
    """
    return max(1, geant4_block(events, threads) // 4, events // MAX_EVENT_LINES_PER_BATCH)


def set_history_interval(path: str | os.PathLike, threads: int) -> None:
    """Set ``Ts/ShowHistoryCountAtInterval`` for a sources-mode field, for ``threads`` threads.

    Done at submission with :func:`set_thread_count`, since the block size depends on the
    threads.  A time-feature field keeps dicomexport's interval: its progress comes from
    run starts, one per spot.
    """
    path = Path(path)
    content = read_text_exact(path)
    layout = results.parse_plan_scaling(path)
    if layout is None or layout.spot_mode != "sources" or layout.events_per_run <= 0:
        return
    interval = history_interval(layout.events_per_run, threads)
    replacement, count = _INTERVAL_RE.subn(rf"\g<1>{interval}", content, count=1)
    if count == 0:
        replacement = content + f"\ni:Ts/ShowHistoryCountAtInterval = {interval}\n"
    if replacement != content:
        write_text_exact(path, replacement)


def set_thread_count(path: str | os.PathLike, threads: int) -> None:
    """Pin one TOPAS input to ``threads`` worker threads.

    dicomexport writes ``NumberOfThreads = 0``, and 0 means *every core the machine has* --
    which is not the same as the cores the scheduler gave this job.  Under SLURM the job is
    confined to its `--cpus-per-task` by cgroup, but `hardware_concurrency` still reports the
    whole machine, so TOPAS starts one worker per core and they timeshare the allocation.
    Two fields on one node then run at double subscription, and because Geant4 allocates
    scoring arrays *per thread*, each also needs twice the memory it should -- which on a
    large out-of-field grid is how a field dies at its first history rather than slowly.

    Rewritten in place, never appended twice: TOPAS rejects a parameter defined more than
    once, so a file that already carries the key has it replaced.
    """
    path = Path(path)
    content = read_text_exact(path)
    replacement, count = _THREADS_RE.subn(rf"\g<1>{threads}", content, count=1)
    if count == 0:
        # dicomexport always writes the key, but a hand-made input may not.  Order does not
        # matter to TOPAS, so appending is safe -- and still only ever one definition.
        replacement = content + f"\ni:Ts/NumberOfThreads = {threads}\n"
    if replacement != content:
        write_text_exact(path, replacement)


#: Kept free on the web host while a local field runs: the web process, and the structure
#: metrics it computes when the run page is opened (about 1 GiB for a 172 M-voxel CT).
LOCAL_MEMORY_RESERVE = 2 * field_memory.GIB


def _fit_to_memory(run_dir: Path, topas_files: List[str], budget: Optional[int],
                 budget_is: str) -> tuple[dict[str, int], List[str], List[str]]:
    """Fit each input to ``budget`` bytes of memory; ``(threads, notes, errors)``.

    A field gets :func:`_cpus_per_task` threads, or fewer when its estimated memory
    (:mod:`pregdos.field_memory`) would not fit.  Each lowering is a note for the user, saying
    what was estimated and what ``budget_is``.  The mask pre-pass stays on one thread, and masks
    as many structures a TOPAS run as fit (:func:`_group_prepass`).  No budget, or an estimate
    that cannot be made, leaves the CPU count and one structure a run: the estimate only ever
    helps a run, never stops one.
    """
    threads: dict[str, int] = {}
    notes: List[str] = []
    errors: List[str] = []
    ct_cache: dict = {}
    for topas_file in topas_files:
        wanted = chosen = _cpus_per_task(topas_file)
        if Path(topas_file).name == structure_metrics.MASK_PREPASS_FILE:
            notes += _group_prepass(run_dir, budget, budget_is)
        elif budget is not None:
            try:
                memory = _field_memory(run_dir, topas_file, ct_cache)
            except Exception as exc:  # an estimate, never a reason to fail a submission
                notes.append(f"{topas_file}: its memory could not be estimated ({exc}), so it "
                             f"runs on {wanted} threads.")
            else:
                chosen = memory.threads_within(budget, wanted)
                if memory.at(chosen) > budget:
                    notes.append(f"{topas_file} may run out of memory: it needs about "
                                 f"{_gib(memory.at(chosen))} even on {chosen} thread(s), and "
                                 f"{_gib(budget)} {budget_is}.")
                elif chosen < wanted:
                    notes.append(f"{topas_file} runs on {chosen} threads instead of {wanted}, to fit "
                                 f"the memory: it needs about {_gib(memory.at(wanted))} on {wanted} and "
                                 f"{_gib(memory.at(chosen))} on {chosen}, and {_gib(budget)} {budget_is}.")
        try:
            set_thread_count(run_dir / topas_file, chosen)
            set_history_interval(run_dir / topas_file, chosen)
        except OSError as exc:
            errors.append(f"could not set the thread count in {topas_file}: {exc}")
        threads[topas_file] = chosen
    return threads, notes, errors


def _group_prepass(run_dir: Path, budget: Optional[int], budget_is: str) -> List[str]:
    """Group the pre-pass's structures into as few TOPAS runs as ``budget`` allows (#175).

    Every run reads the CT again, so fewer runs are quicker; every structure in a run holds a
    full-CT mask, so more of them need more memory.  Without a budget, one structure a run.
    Notes for the user, as :func:`_fit_to_memory`'s.
    """
    per_run, notes = 1, []
    if budget is not None:
        try:
            text = read_text_lenient(run_dir / structure_metrics.MASK_PREPASS_FILE)
            dicom_dir = structure_metrics._resolve_topas_path(
                run_dir, structure_metrics.parameter_value(text, "Ge/Patient/DicomDirectory"))
            voxels = math.prod(structure_metrics._ct_series(dicom_dir).shape)
            structures = len(structure_metrics._prepass_structures(run_dir))
        except Exception as exc:  # an estimate, never a reason to fail a submission
            notes.append(f"The structure mask pre-pass: its memory could not be estimated ({exc}), "
                         f"so it masks one structure a run.")
        else:
            per_run = field_memory.structures_per_prepass_run(budget, voxels, structures)
            if (need := field_memory.prepass_bytes(voxels, 1)) > budget:
                notes.append(f"The structure mask pre-pass may run out of memory: it needs about "
                             f"{_gib(need)} for one structure, and {_gib(budget)} {budget_is}.")
    try:
        structure_metrics.group_prepass(run_dir, per_run)
    except OSError as exc:
        notes.append(f"The structure mask pre-pass could not be regrouped ({exc}).")
    return notes


def _gib(n: int) -> str:
    return f"{n / field_memory.GIB:.1f} GiB"


def _field_memory(run_dir: Path, topas_file: str, ct_cache: dict) -> field_memory.FieldMemory:
    """Estimate one field's memory from its input, its CT and its RTDOSE grid.

    The CT is read once per run (``ct_cache``): every field shares it and its table.
    """
    text = read_text_lenient(run_dir / topas_file)
    value = structure_metrics.parameter_value
    dicom_dir = structure_metrics._resolve_topas_path(run_dir, value(text, "Ge/Patient/DicomDirectory"))
    pasted = topas_include.material_table(text)
    if pasted is None:
        include = value(text, "includeFile")
        if not include:
            raise ValueError("no CT-number-to-material table")
        table_source = structure_metrics._resolve_topas_path(run_dir, include)
    else:
        table_source = pasted
    table = structure_metrics._schneider_table(table_source)
    low, high = int(table.sections[0]), int(table.sections[-1])
    key = (str(dicom_dir), low, high)
    if key not in ct_cache:
        series = structure_metrics._ct_series(dicom_dir)
        ct_cache[key] = (series.shape[::-1], field_memory.ct_materials(series, low, high))
    ct_shape, materials = ct_cache[key]
    voxels = math.prod(ct_shape)
    dose_grid = value(text, "Ge/Patient/CloneRTDoseGridFrom")
    dose_shape = field_memory.dose_grid_shape(structure_metrics._resolve_topas_path(run_dir, dose_grid)) \
        if dose_grid else (0, 0, 0)
    scorer_bytes = sum(s.bytes for s in field_memory.scorers(text, ct_shape, dose_shape))
    fixed = field_memory.fixed_bytes(voxels, materials, len(field_memory.structure_names(text)))
    return field_memory.FieldMemory(fixed=fixed, scorers=scorer_bytes)


def field_command(topas_file: str) -> str:
    """Shell command running one field and recording its exit code next to its log.

    ``echo $?`` captures the exit status of TOPAS itself (the redirections do not change
    it), so the sentinel distinguishes a clean finish from a crash.

    The mask pre-pass is one TOPAS run per structure (#175), see :func:`_prepass_command`.
    """
    q = shlex.quote
    if Path(topas_file).name == structure_metrics.MASK_PREPASS_FILE:
        return _prepass_command(topas_file)
    return (
        f"{q(topas_bin())} {q(topas_file)} > {q(log_name(topas_file))} 2>&1; "
        f"echo $? > {q(exit_code_name(topas_file))}"
    )


def _prepass_command(topas_file: str) -> str:
    """Run the pre-pass's per-structure inputs one after another, as one job.

    One log and one exit code for the whole pre-pass, as before: each part's output is
    appended under a header line, and the first part that fails ends the job with its exit
    code. Read the shared input's list at job start. A glob could silently skip a missing
    override or pick up a field with a similar basename. Only a legacy input with its own
    mask scorers can run without parts.
    """
    q = shlex.quote
    topas, log = q(topas_bin()), q(log_name(topas_file))
    shared = q(topas_file)
    extract = q(rf"s/{structure_metrics.PREPASS_PART_ENTRY}.*/\1/p")
    scorer = q(r"^[[:space:]]*sv:Sc/[^/]+/OnlyIncludeIfInRTStructure[[:space:]]*=")
    # rc starts as a failure and is reset inside the group: when the log cannot be opened, the
    # shell skips the group, and the job must not then record a pre-pass that never ran as 0.
    return dedent(f"""\
        rc=1
        {{
            rc=0
            if ! parts=$(LC_ALL=C sed -nE {extract} {shared}); then
                rc=1
            elif [ -n "$parts" ]; then
                previous=
                for part in $parts; do
                    # One line a structure: an input holding several is listed once for each.
                    [ "$part" = "$previous" ] && continue
                    previous=$part
                    if [ ! -f "$part" ] || [ ! -s "$part" ]; then
                        echo "Missing or empty pre-pass input: $part"
                        rc=1
                        break
                    fi
                    echo "=== PregDos pre-pass: $part ==="
                    {topas} "$part" || {{ rc=$?; break; }}
                done
            elif grep -Eq {scorer} {shared}; then
                {topas} {shared} || rc=$?
            else
                echo "No mask scorers or parts in" {shared}
                rc=1
            fi
        }} > {log} 2>&1
        echo $rc > {q(exit_code_name(topas_file))}""")


def _with_prologue(script: str) -> str:
    """Prefix a whole shell script with the site's TOPAS environment setup.

    Applied to the *composed* script, not to :func:`field_command`, and that distinction is
    the point: the local backend chains one ``field_command`` per field into a single ``sh
    -c``, so folding the prologue in there would re-run the site's ``module load`` once per
    field in the same shell -- wasteful for modules, and wrong for anything that is not
    idempotent.

    Applies to both backends.  ``select_backend`` falls back to local execution whenever
    ``sbatch`` is off PATH, and a prologue that silently stopped applying exactly then would
    be a trap.  Not quoted: ``prologue`` is shell *source* by design, which is why the config
    file has to be root-owned.
    """
    prologue = config.load().scheduler.prologue.strip()
    return f"{prologue}\n{script}" if prologue else script


# ---------------------------------------------------------------------------
# Run metadata
# ---------------------------------------------------------------------------

@dataclass
class FieldJob:
    """One TOPAS input file handed to a backend."""

    topas_file: str
    ident: str
    """SLURM job id, or the pid of the local shell.  Used only for cancellation."""


@dataclass
class RunInfo:
    backend: str
    submitted: str
    fields: List[FieldJob] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)
    material_table: str = ""
    material_table_sha256: str = ""
    conversion: Optional[provenance.ConversionRecord] = None
    """What dicomexport converted the run with, from the first field's header at submission.
    None for a run converted by dicomexport < 2.0, or submitted before this was recorded."""
    partition: Optional[str] = None
    """The SLURM partition the fields went to, ``""`` for SLURM's default (#146).  None on the
    local backend, and for a run submitted before this was recorded."""
    notes: List[str] = field(default_factory=list)
    """What the user should know about how the fields were started: fewer threads than asked
    for, to fit the memory (#175).  Shown on the run page."""


def _write_run_metadata(run_dir: Path, info: RunInfo) -> None:
    """Publish ``run.json`` so a reader can never catch it half-written.

    ``write_text`` was not safe here, and the consequence was worse than a stale read.
    :func:`read_run_metadata` deliberately tolerates a torn file by returning None -- and
    :func:`start_next_local_run` reads None as "not submitted" and ``continue``s, which skips
    the ``_worker_alive`` check along with everything else.  So a torn read of a *running*
    run makes it invisible, the scheduler concludes the local slot is free, and launches a
    second worker: two TOPAS runs on a machine sized for one, which is the oversubscription
    :func:`_launch_local_worker` exists to avoid.

    Both the web process and the detached worker write this file -- the worker calls
    ``start_next_local_run`` when it finishes -- so the temporary name is unique rather than
    fixed: a shared one would let two writers interleave into it and publish the mixture.
    """
    payload = {
        "backend": info.backend,
        "submitted": info.submitted,
        "fields": [{"topas_file": f.topas_file, "ident": f.ident} for f in info.fields],
        "material_table": info.material_table,
        "material_table_sha256": info.material_table_sha256,
        "conversion": info.conversion.to_json() if info.conversion else None,
        "partition": info.partition,
        "notes": info.notes,
    }
    fd, tmp_name = tempfile.mkstemp(dir=str(run_dir), prefix=RUN_METADATA + ".", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        # mkstemp gives 0600; this file is not secret (backend, timestamp, TOPAS filenames,
        # job ids) and a SLURM job running as another account may read it, so keep the 0644
        # that write_text used to produce.  The studies root is 0700, so the directory is what
        # gates access either way.  os.chmod rather than os.fchmod: the latter is Unix-only.
        os.chmod(tmp, 0o644)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, indent=2) + "\n")
        os.replace(tmp, run_dir / RUN_METADATA)
    finally:
        # On success os.replace consumed it; this is the failure path only.
        if tmp.exists():
            tmp.unlink()


def _cancel_marker(run_dir: str | os.PathLike) -> Path:
    return Path(run_dir) / CANCEL_MARKER


def read_run_metadata(run_dir: str | os.PathLike) -> Optional[RunInfo]:
    """Load ``run.json``, or None when the run was never submitted.

    Every caller is a page render or a status poll, so this must never raise on a file that
    is corrupt, truncated by a crash, or half-written while we read it.  Anything we cannot
    make sense of is skipped; a metadata file with no usable fields reads as "not submitted"
    rather than taking the jobs page down with a 500.
    """
    path = Path(run_dir) / RUN_METADATA
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict):
        return None

    fields: List[FieldJob] = []
    entries = raw.get("fields")
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict):
            continue
        topas_file = entry.get("topas_file")
        if not isinstance(topas_file, str) or not topas_file:
            continue
        fields.append(FieldJob(topas_file, str(entry.get("ident", ""))))

    backend = raw.get("backend")
    submitted = raw.get("submitted")
    material_table = raw.get("material_table")
    material_table_sha256 = raw.get("material_table_sha256")
    return RunInfo(
        backend=backend if backend in (SLURM, LOCAL) else LOCAL,
        submitted=submitted if isinstance(submitted, str) else "",
        fields=fields,
        material_table=material_table if isinstance(material_table, str) else "",
        material_table_sha256=material_table_sha256 if isinstance(material_table_sha256, str) else "",
        conversion=provenance.ConversionRecord.from_json(raw.get("conversion")),
        partition=partition if isinstance(partition := raw.get("partition"), str) else None,
        notes=[n for n in notes if isinstance(n, str)] if isinstance(notes := raw.get("notes"), list) else [],
    )


# ---------------------------------------------------------------------------
# Submission
# ---------------------------------------------------------------------------

def _submit_as_user(configured: str) -> str:
    """Which account to submit as, or "" to submit as whoever is running.

    ``"auto"`` reproduces the shipped container: SLURM executes jobs as the ``slurm`` user, so
    when PregDos runs as root we drop privileges to it.  A site SLURM wants ``""`` instead --
    PregDos has its own service account there and must submit as itself.
    """
    configured = configured.strip()
    return "slurm" if configured == "auto" else configured


def submit_user() -> str:
    """The account ``sbatch`` will run as, or ``""`` when PregDos submits as itself.

    Public because the caller has to prepare the run directory for that account: the web
    process creates it, and whoever submits must be able to write TOPAS output into it.
    """
    return _submit_as_user(config.load().scheduler.submit_as_user)


def _job_name(run_dir: Path, topas_file: str) -> str:
    """``<study>:<field>``, which is what ``squeue`` shows instead of sbatch's default.

    ``--wrap`` names every job ``wrap``, so a queue holding three fields of two studies is
    six identical rows -- unreadable exactly when it matters, deciding what to cancel.  The
    submitting user is already a column, so the name carries only what is not.
    """
    study = run_dir.parent.name if run_dir.name.startswith("run_") else run_dir.name
    stem = Path(topas_file).stem
    # `structure_mask_prepass` is longer than the rest of the name put together, and squeue
    # truncates from the right by default.
    field = "prepass" if topas_file == "structure_mask_prepass.txt" else stem.removeprefix("topas_")
    return f"{study}:{field}"


def as_submit_user(argv: List[str]) -> List[str]:
    """``argv`` run as the account that submits, as ``sbatch`` is: ``runuser`` when root.

    ``sinfo`` goes through this too (#146), since a partition's ``AllowGroups`` can hide it
    from one account and show it to another.
    """
    submit_user = _submit_as_user(config.load().scheduler.submit_as_user)
    if submit_user and portable.running_as_root():
        runuser = shutil.which("runuser") or "/usr/sbin/runuser"
        if os.path.exists(runuser):
            return [runuser, "-u", submit_user, "--", *argv]
    return list(argv)


def _effective_partition(partition: Optional[str]) -> str:
    """The partition to ask for: the one chosen, else ``[scheduler] partition``; ``""`` asks for
    none, so SLURM's default applies."""
    return (config.load().scheduler.partition if partition is None else partition).strip()


def _sbatch_argv(run_dir: Path, topas_file: str, partition: Optional[str] = None,
                 cpus: Optional[int] = None) -> List[str]:
    """Build the sbatch invocation for one field.

    Every ``[scheduler]`` string is optional: an unset partition, account, QoS, time limit or
    memory means the flag is left off entirely, so SLURM applies its own site default.  The
    optional flags go in the middle because both ends are load-bearing -- ``sbatch`` (or the
    ``runuser`` prefix) must come first, and ``--wrap`` must come last.

    ``partition`` is the one chosen at submission (#146), ``""`` for SLURM's default; None
    leaves it to ``[scheduler] partition``.  ``cpus`` is the thread count the field was pinned
    to, when memory lowered it (#175); None asks for :func:`_cpus_per_task`.
    """
    sched = config.load().scheduler
    argv: List[str] = []
    argv += [
        "sbatch",
        "--export=ALL",
        f"--cpus-per-task={cpus or _cpus_per_task(topas_file)}",
        f"--chdir={run_dir}",
        f"--output={run_dir}/slurm-%j.out",
        f"--job-name={_job_name(run_dir, topas_file)}",
    ]
    for flag, value in (
        ("partition", _effective_partition(partition)),
        ("account", sched.account),
        ("qos", sched.qos),
        ("time", sched.walltime),
        ("mem", sched.memory),
    ):
        if value.strip():
            argv.append(f"--{flag}={value.strip()}")
    argv += ["--wrap", _with_prologue(field_command(topas_file))]
    return as_submit_user(argv)


def _submit_slurm(run_dir: Path, topas_files: List[str], info: RunInfo, partition: Optional[str] = None,
                  threads: Optional[dict[str, int]] = None) -> None:
    """One sbatch per field; the scheduler decides how many run concurrently."""
    info.partition = _effective_partition(partition)
    for topas_file in topas_files:
        argv = _sbatch_argv(run_dir, topas_file, partition, (threads or {}).get(topas_file))
        result = subprocess.run(argv, capture_output=True, text=True)
        if result.returncode == 0:
            info.fields.append(FieldJob(topas_file, result.stdout.strip().split()[-1]))
        else:
            info.errors.append(f"sbatch failed for {topas_file}: {result.stderr.strip()}")


def _studies_root_for(run_dir: Path) -> Path:
    """Root containing all studies for this run directory."""
    if run_dir.name.startswith("run_"):
        return run_dir.parent.parent
    return run_dir


def _scheduler_argv(studies_root: Path) -> str:
    q = shlex.quote
    return f"{q(sys.executable)} -m pregdos.executor --start-next {q(str(studies_root))}"


def _local_run_dirs(studies_root: str | os.PathLike) -> List[Path]:
    root = Path(studies_root)
    if not root.is_dir():
        return []
    if (root / RUN_METADATA).exists():
        return [root]
    direct = [p for p in root.iterdir() if p.is_dir() and (p / RUN_METADATA).exists()]
    nested = [
        p
        for study in root.iterdir()
        if study.is_dir()
        for p in study.iterdir()
        if p.is_dir() and p.name.startswith("run_")
    ]
    return sorted({*direct, *nested})


def _local_run_is_queued(run_dir: Path, info: RunInfo) -> bool:
    """A local run has been submitted but its worker process has not started yet."""
    return (
        info.backend == LOCAL
        and bool(info.fields)
        and not _cancel_marker(run_dir).exists()
        and all(not f.ident for f in info.fields)
        and not any((run_dir / exit_code_name(f.topas_file)).exists() for f in info.fields)
    )


def _launch_local_worker(run_dir: Path, studies_root: Path, info: RunInfo) -> None:
    """Run this run's fields **sequentially** in one detached background shell.

    TOPAS is itself multi-threaded, so launching every field at once would oversubscribe a
    workstation badly.  Chaining them with ``;`` also means a field that crashes does not
    prevent the remaining ones from running -- and each still writes its own log and
    exit-code sentinel, so per-field status is unaffected by the sharing of one shell.
    """
    # Fitted now, not at submission: a queued run starts when the one before it has finished,
    # and only then is it known what the machine has free (#175).
    budget = field_memory.available_memory()
    if budget is not None:
        budget = max(0, budget - LOCAL_MEMORY_RESERVE)
    _, info.notes, errors = _fit_to_memory(run_dir, [f.topas_file for f in info.fields], budget,
                                         "is free on this machine")
    info.notes += errors
    script = "; ".join(field_command(f.topas_file) for f in info.fields)
    script = f"{script}; {_scheduler_argv(studies_root)}"
    # Once for the whole chained script, not once per field -- see _with_prologue.
    script = _with_prologue(script)
    proc = subprocess.Popen(
        ["sh", "-c", script],
        cwd=str(run_dir),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        # Detach from the webserver's lifetime: the run must outlive a Ctrl-C or a reload of
        # the web server (a new session on POSIX, a new process group on Windows).
        **portable.detach_kwargs(),
    )
    for job in info.fields:
        job.ident = str(proc.pid)
    _write_run_metadata(run_dir, info)


def _worker_alive(run_dir: Path, info: RunInfo) -> bool:
    """Whether this run's detached worker shell is still on the CPU.

    Asked of the *process*, never of the sentinel files: a field that crashed writes its
    exit code and the shell moves on to the next field, so a run can be "failed" by status
    and still be running (issue #80).
    """
    idents = {f.ident for f in info.fields if f.ident}
    return any(portable.worker_alive(ident, run_dir) for ident in idents)


def worker_alive(run_dir: str | os.PathLike) -> bool:
    """Whether a local worker is still executing ``run_dir``.  False for any other backend."""
    run_dir = Path(run_dir)
    info = read_run_metadata(run_dir)
    if info is None or info.backend != LOCAL:
        return False
    return _worker_alive(run_dir, info)


def start_next_local_run(studies_root: str | os.PathLike) -> Optional[Path]:
    """Start the oldest queued local run if no local run is currently active.

    This is intentionally filesystem-driven.  It can be called by the web process when a
    page is rendered, and by the detached local worker after it finishes a run.  The lock
    prevents two near-simultaneous submissions from starting two local workers.
    """
    root = Path(studies_root)
    root.mkdir(parents=True, exist_ok=True)
    lock_path = root / LOCAL_SCHEDULER_LOCK
    with lock_path.open("a+") as lock, portable.exclusive_lock(lock):
        queued: list[tuple[str, Path, RunInfo]] = []
        for run_dir in _local_run_dirs(root):
            info = read_run_metadata(run_dir)
            if info is None or info.backend != LOCAL:
                continue
            if _local_run_is_queued(run_dir, info):
                queued.append((info.submitted, run_dir, info))
                continue
            # Whatever the sentinels say, a run whose worker is still on the CPU holds the
            # slot -- including a canceled one that has not finished dying, and one whose
            # first field failed while the shell carries on with the rest.
            if _worker_alive(run_dir, info):
                return None

        if not queued:
            return None
        _, run_dir, info = min(queued, key=lambda item: (item[0], item[1].name))
        _launch_local_worker(run_dir, root, info)
        return run_dir


def move_local_run_up(studies_root: str | os.PathLike, target_run_dir: str | os.PathLike) -> bool:
    """Move one queued local run one slot earlier in FIFO order."""
    root = Path(studies_root)
    target = Path(target_run_dir).resolve()
    lock_path = root / LOCAL_SCHEDULER_LOCK
    with lock_path.open("a+") as lock, portable.exclusive_lock(lock):
        queued: list[tuple[str, Path, RunInfo]] = []
        for run_dir in _local_run_dirs(root):
            info = read_run_metadata(run_dir)
            if info is not None and _local_run_is_queued(run_dir, info):
                queued.append((info.submitted, run_dir, info))
        queued.sort(key=lambda item: (item[0], item[1].name))
        for index, (_, run_dir, info) in enumerate(queued):
            if run_dir.resolve() != target:
                continue
            if index == 0:
                return False
            previous_info = queued[index - 1][2]
            previous_dir = queued[index - 1][1]
            info.submitted, previous_info.submitted = previous_info.submitted, info.submitted
            _write_run_metadata(run_dir, info)
            _write_run_metadata(previous_dir, previous_info)
            return True
        return False


def _submit_local(run_dir: Path, topas_files: List[str], info: RunInfo) -> None:
    """Queue a local run and kick the FIFO scheduler."""
    info.fields = [FieldJob(topas_file, "") for topas_file in topas_files]
    _write_run_metadata(run_dir, info)
    start_next_local_run(_studies_root_for(run_dir))
    refreshed = read_run_metadata(run_dir)
    if refreshed is not None:
        info.fields = refreshed.fields
        info.notes = refreshed.notes      # from the launch, if it started now (#175)


def _material_table_identity(run_dir: Path, topas_files: List[str]) -> tuple[str, str]:
    """Snapshot the CT-number-to-material table included by PregDos's generated fields.

    dicomexport >= 2.0 pastes the table into the field (``-S``) and records its SHA-256, so
    the identity comes from the field itself: it is what TOPAS reads, whatever has happened
    to the file since.  A field converted by dicomexport 1.x names the table with
    ``includeFile`` instead; hash those bytes at submission, not when a report is
    downloaded, since the study's table could have been changed or removed by then.
    Missing inputs leave provenance unknown.
    """
    if not topas_files:
        return "", ""
    try:
        text = read_text_lenient(run_dir / topas_files[0])
        pasted = topas_include.material_table(text)
        if pasted is not None:
            return PureWindowsPath(pasted.path).name, pasted.sha256
        value = structure_metrics.parameter_value(text, "includeFile")
        if not value:
            return "", ""
        table = run_dir / structure_metrics.quoted_or_raw(value)
        return table.name, hashlib.sha256(table.read_bytes()).hexdigest()
    except (OSError, ValueError):
        return "", ""


def _first_field(topas_files: List[str]) -> Optional[str]:
    """The first field input among the files to submit, never the mask pre-pass.

    The pre-pass is submitted first when structures are scored. It lacks dicomexport's
    header (#161) and uses a separate vacuum table (#175).
    """
    return next((f for f in topas_files if Path(f).name != structure_metrics.MASK_PREPASS_FILE), None)


def submit_run(run_dir: str | os.PathLike, topas_files: List[str], partition: Optional[str] = None) -> RunInfo:
    """Execute every field of a conversion, in the directory it was generated in.

    Returns a :class:`RunInfo` describing what was launched; any per-field submission
    failure is collected in ``info.errors`` rather than raised, so a partially submitted
    run still records what did start.  ``partition`` is the SLURM partition chosen for the
    run (#146), ``""`` for SLURM's default, None for ``[scheduler] partition``; the local
    backend ignores it.
    """
    run_dir = Path(run_dir)
    backend = select_backend()
    info = RunInfo(backend=backend, submitted=datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    first = _first_field(topas_files)
    info.material_table, info.material_table_sha256 = _material_table_identity(run_dir, [first] if first else [])
    info.conversion = provenance.of_field(run_dir / first) if first else None

    # Do this here rather than at conversion time: the thread count has to match the CPUs
    # this run is about to be given, and `cpus_per_task` can change between converting a
    # study and submitting it.  On SLURM it is also lowered to fit `[scheduler] memory` (#175);
    # a local run is fitted to the machine when it starts, see _launch_local_worker.
    budget = field_memory.parse_slurm_memory(config.load().scheduler.memory) if backend == SLURM else None
    threads, notes, errors = _fit_to_memory(run_dir, topas_files, budget, "is the job's memory limit "
                                          "([scheduler] memory)")
    info.notes += notes
    info.errors += errors

    if backend == SLURM:
        _submit_slurm(run_dir, topas_files, info, partition, threads)
    else:
        _submit_local(run_dir, topas_files, info)

    if info.fields:
        _write_run_metadata(run_dir, info)
    return info


# ---------------------------------------------------------------------------
# Status -- derived from files on disk
# ---------------------------------------------------------------------------

def field_status(run_dir: str | os.PathLike, topas_file: str) -> str:
    """Status of one field, read from its exit-code sentinel."""
    sentinel = Path(run_dir) / exit_code_name(topas_file)
    if _cancel_marker(run_dir).exists() and not sentinel.is_file():
        return CANCELED
    if not sentinel.is_file():
        return RUNNING
    try:
        code = int(sentinel.read_text().strip())
    except (OSError, ValueError):
        # A sentinel we cannot parse means the wrapper died mid-write; treat as failure
        # rather than pretending the run is still going.
        return FAILED
    return COMPLETED if code == 0 else FAILED


# Killed-by-signal exit codes that a shell reports as 128 + N.  Only the two we actually see
# get an explanation; the rest are named but left to speak for themselves.  Windows lacks
# SIGKILL (and prints no 128+N codes anyway), so look the signals up defensively -- a missing
# one just drops out of the map rather than crashing the import (issue #82).
_SIGNAL_HINTS = {
    sig: hint
    for name, hint in (
        ("SIGKILL", "out of memory, most likely: the machine's, or the job's own limit "
                    "(on SLURM, [scheduler] memory)"),
        # Not asserted to be memory: a corrupted TOPAS/Geant4 build segfaults the same way, and
        # a user told "out of memory" goes looking in the wrong place (#175).
        ("SIGSEGV", "a crash inside TOPAS/Geant4: running out of memory is one cause, a broken "
                    "TOPAS or Geant4 installation another; the end of the log and the kernel "
                    "log (dmesg) tell them apart"),
    )
    if (sig := getattr(signal, name, None)) is not None
}


def field_failure(run_dir: str | os.PathLike, topas_file: str) -> Optional[str]:
    """Why a field failed, decoded from its exit code, or None if it did not.

    A bare "failed" cannot distinguish TOPAS rejecting the input (exit 1) from the kernel
    killing it (137/139), yet those need opposite responses from the user -- fix the plan
    versus run something smaller.  A shell reports a signal death as 128 + N, so anything
    above 128 names a signal rather than a decision TOPAS made (issue #82).
    """
    sentinel = Path(run_dir) / exit_code_name(topas_file)
    try:
        code = int(sentinel.read_text().strip())
    except (OSError, ValueError):
        return None
    if code == 0:
        return None
    if code > 128:
        try:
            sig = signal.Signals(code - 128)
        except ValueError:
            return f"killed by signal {code - 128}"
        hint = _SIGNAL_HINTS.get(sig)
        return f"killed by {sig.name}" + (f" — {hint}" if hint else "")
    return f"TOPAS exited with code {code}"


def run_status(run_dir: str | os.PathLike) -> str:
    """Aggregate status of a whole run.

    A run is still running while any field is unfinished -- even if an earlier field already
    failed.  It has failed once everything has finished and any field failed, and is completed
    only when every field exited cleanly.
    """
    info = read_run_metadata(run_dir)
    if info is None or not info.fields:
        return QUEUED
    run_dir = Path(run_dir)
    if _cancel_marker(run_dir).exists():
        return CANCELED
    if _local_run_is_queued(run_dir, info):
        return QUEUED
    statuses = [field_status(run_dir, f.topas_file) for f in info.fields]
    if CANCELED in statuses:
        return CANCELED
    # RUNNING outranks FAILED: the fields share one shell chained with ``;``, so a field that
    # crashes does not stop the rest.  Reporting the whole run as failed while it is still on
    # the CPU made it uncancellable in the UI and told the scheduler the machine was free,
    # which then started a second run alongside it (issue #80).
    if RUNNING in statuses:
        return RUNNING
    if FAILED in statuses:
        return FAILED
    return COMPLETED


# ---------------------------------------------------------------------------
# Progress -- how far a running field has got, from its log
# ---------------------------------------------------------------------------

# TOPAS prints a line per run start -- per spot in time-feature mode, per batch in sources
# mode, where it reads `Begin processing for Run: R, History: H` once per event.
_RUN_LINE_RE = re.compile(r"Begin processing for Run:\s*(\d+)")
# The per-spot history counts: `uv:Tf/spotWeight/Values = <count> w0 w1 ...`.  Spot k is run k.
_SPOT_WEIGHTS_RE = re.compile(r"uv:Tf/spotWeight/Values\s*=\s*\d+((?:\s+\d+)+)")
# Sources mode: one source per spot, each firing this many protons in every batch.
_SOURCE_WEIGHT_RE = re.compile(r"^\s*i:So/[^/\s]+/NumberOfHistoriesInRun\s*=\s*(\d+)", re.MULTILINE)
# `Begin processing for Run: 3, History: 12` -- batch 3, event 12 (ShowHistoryCountAtInterval = 1).
_EVENT_LINE_RE = re.compile(r"Begin processing for Run:\s*(\d+),\s*History:\s*(\d+)")


@dataclass
class FieldProgress:
    """How far one field has run, for a progress bar.

    Progress is measured in **histories**, not runs.  In time-feature mode each Geant4 run is
    one spot, and spot weights are very uneven (early spots can carry thousands of particles,
    late spots a handful), so "spot 600 of 659" can be anywhere from a fifth to nearly all of
    the work.  Weighting each started spot by its weight makes the bar track the compute
    done.  In sources mode each run is one of ``RUNS`` identical batches, each worth an equal
    share (#130).

    The counters keep the name ``runs_*`` because that is what they count.  The UI says
    :attr:`unit` -- "spot" or "batch" -- because "run" already means a PregDos run on the
    same page.
    """

    topas_file: str
    status: str
    histories_done: int
    histories_total: int
    runs_started: int
    total_runs: int
    failure: Optional[str] = None
    """Decoded reason a failed field failed; None while running or on success."""
    unit: str = "spot"
    """What one Geant4 run is: "spot" in time-feature mode, "batch" in sources mode."""
    started: bool = True
    """Whether TOPAS has started on this field: its log exists.  A field of a running run
    that has not is waiting -- behind the fields before it, or in the SLURM queue."""

    @property
    def initialising(self) -> bool:
        """Running, with nothing done yet: TOPAS is still setting up -- loading the CT, building
        the geometry -- or, in sources mode, the threads are in their first events, which carry
        minutes of one-off setup each (#144).  Shown as such rather than as a bar stuck at 0."""
        return self.status == RUNNING and self.started and self.histories_done == 0

    @property
    def fraction(self) -> float:
        """Completed fraction in [0, 1].  A cleanly finished field is 1.0 regardless of log."""
        if self.status == COMPLETED:
            return 1.0
        if self.histories_total <= 0:
            return 0.0
        return min(1.0, self.histories_done / self.histories_total)


def _run_weights(run_dir: Path, topas_file: str) -> tuple[str, List[int]]:
    """``(unit, weights)``: what one Geant4 run is, and the protons in each run.

    Time-feature mode: ``("spot", per-spot weights)`` from ``uv:Tf/spotWeight/Values``.
    Sources mode: ``("batch", equal shares)``, ``RUNS`` of them adding up to
    ``SIMULATED_HISTORIES`` -- each batch has 1/RUNS of every spot's protons.
    """
    unit, weights, _ = _layout(run_dir, topas_file)
    return unit, weights


def _threads(text: str) -> int:
    """TOPAS worker threads for this input: ``Ts/NumberOfThreads``, pinned at submission
    (:func:`set_thread_count`).  0 means every core and -1 all but one, of this machine."""
    m = _THREADS_RE.search(text)
    value = int(m.group(2)) if m else 0
    cores = os.cpu_count() or 1
    return value if value > 0 else max(1, cores + value) if value < 0 else cores


def _layout(run_dir: Path, topas_file: str) -> tuple[str, List[int], List[int]]:
    """:func:`_run_weights`, plus each spot's protons per batch in sources mode ([] otherwise).

    In sources mode every batch fires each spot ``NumberOfHistoriesInRun`` times, so a batch
    holds ``sum`` of them and the field ``RUNS`` times that -- exactly ``SIMULATED_HISTORIES``.
    """
    scaling = results.parse_plan_scaling(run_dir / topas_file)
    try:
        text = read_text_lenient(run_dir / topas_file)
    except OSError:
        return ("batch" if scaling is not None and scaling.spot_mode == "sources" else "spot"), [], []
    if scaling is not None and scaling.spot_mode == "sources":
        runs = scaling.runs
        if runs <= 0:
            return "batch", [], []
        spot_weights = [int(v) for v in _SOURCE_WEIGHT_RE.findall(text)]
        if spot_weights:
            return "batch", [sum(spot_weights)] * runs, spot_weights
        # No sources to read (a truncated input): equal shares of SIMULATED_HISTORIES, by batch.
        share, extra = divmod(scaling.simulated_histories, runs)
        return "batch", [share + (1 if k < extra else 0) for k in range(runs)], []
    m = _SPOT_WEIGHTS_RE.search(text)
    return "spot", [int(v) for v in m.group(1).split()] if m else [], []


def _events_seen(run_dir: Path, topas_file: str) -> dict:
    """``{batch: set of events whose start was logged}`` from the log of a sources-mode field.

    Threads log out of order, so it is a set, not a sequence.
    """
    try:
        text = read_text_lenient(run_dir / log_name(topas_file))
    except OSError:
        return {}
    seen: dict = {}
    for m in _EVENT_LINE_RE.finditer(text):
        seen.setdefault(int(m.group(1)), set()).add(int(m.group(2)))
    return seen


def _batch_progress(run_dir: Path, topas_file: str, batches: int,
                    spot_weights: List[int], threads: int) -> tuple[int, int]:
    """``(protons done, batches started)`` of a sources-mode field (#95).  A lower bound.

    The batches run one after another -- TOPAS starts a run only once the last has ended -- so
    every batch before the latest one seen is done.

    Within the latest, event ``k`` fires one proton from every spot with more than ``k`` left,
    so events ``0..x-1`` hold ``P(x) = sum(min(w, x))`` protons: the first events nearly
    every spot, the last only the heaviest.

    The log only says when an event *starts*, every ``ShowHistoryCountAtInterval``-th one.
    Geant4 hands events out in blocks of :func:`geant4_block`, aligned at multiples of the
    block size and claimed in order; each thread works through one block at a time.  So:

    * of the blocks claimed so far -- up to the newest one with a logged start -- all but the
      newest ``threads`` are finished;
    * within each of those newest blocks, a logged start of event ``h`` means the block's
      events before ``h`` are finished.

    Nothing else is counted.  Counting started events put a real field at 84 % before any
    had finished, and counting one in flight per thread put a 100 000-primary single batch
    at 42 % while its whole first round of blocks -- half its protons -- was still running.
    """
    seen = {b: e for b, e in _events_seen(run_dir, topas_file).items() if 0 <= b < batches and e}
    if not seen:
        return 0, 0
    latest = max(seen)
    events = sorted(seen[latest])
    block = geant4_block(max(spot_weights), threads)

    def protons(x: int) -> int:
        return sum(min(w, x) for w in spot_weights)

    newest = events[-1] // block
    finished_blocks = max(0, newest - threads + 1)          # blocks 0 .. newest - threads
    done = protons(finished_blocks * block)
    highest_in_block: dict = {}
    for event in events:
        b = event // block
        if b >= finished_blocks:
            highest_in_block[b] = max(event, highest_in_block.get(b, -1))
    for b, h in highest_in_block.items():
        done += protons(h) - protons(b * block)            # events b*block .. h-1 finished
    return latest * sum(spot_weights) + done, latest + 1


def _runs_started(run_dir: Path, topas_file: str) -> set:
    """Set of run indices that have appeared in the log.

    Threads process runs concurrently and slightly out of order, so a set of everything seen
    is more honest than the max index -- and lets us sum the right spot weights.
    """
    try:
        text = read_text_lenient(run_dir / log_name(topas_file))
    except OSError:
        return set()
    return {int(m.group(1)) for m in _RUN_LINE_RE.finditer(text)}


def field_progress(run_dir: str | os.PathLike, topas_file: str) -> FieldProgress:
    """Progress of one field, weighted by histories, from its sentinel, input and log."""
    run_dir = Path(run_dir)
    status = field_status(run_dir, topas_file)
    unit, weights, spot_weights = _layout(run_dir, topas_file)
    total_runs = len(weights)
    histories_total = sum(weights)

    if status == COMPLETED:
        histories_done, runs_started = histories_total, total_runs
    elif spot_weights:
        try:
            threads = _threads(read_text_lenient(run_dir / topas_file))
        except OSError:
            threads = os.cpu_count() or 1
        histories_done, runs_started = _batch_progress(run_dir, topas_file, total_runs, spot_weights, threads)
    else:
        # Only count runs we actually have a weight for, so a stray index can't overshoot.
        started = {k for k in _runs_started(run_dir, topas_file) if 0 <= k < total_runs}
        histories_done, runs_started = sum(weights[k] for k in started), len(started)

    return FieldProgress(
        topas_file=topas_file, status=status,
        histories_done=histories_done, histories_total=histories_total,
        runs_started=runs_started, total_runs=total_runs,
        failure=field_failure(run_dir, topas_file) if status == FAILED else None,
        unit=unit,
        started=(run_dir / log_name(topas_file)).exists(),
    )


def run_progress(run_dir: str | os.PathLike) -> List[FieldProgress]:
    """Per-field progress for a whole run, in submission order.  Empty if never submitted."""
    info = read_run_metadata(run_dir)
    if info is None:
        return []
    run_dir = Path(run_dir)
    if _local_run_is_queued(run_dir, info):
        progress = []
        for f in info.fields:
            unit, weights = _run_weights(run_dir, f.topas_file)
            progress.append(FieldProgress(
                topas_file=f.topas_file,
                status=QUEUED,
                histories_done=0,
                histories_total=sum(weights),
                runs_started=0,
                total_runs=len(weights),
                unit=unit,
            ))
        return progress
    return [field_progress(run_dir, f.topas_file) for f in info.fields]


def estimate_remaining_seconds(
    progress: List[FieldProgress], submitted: Optional[str],
    now: Optional[datetime.datetime] = None,
) -> Optional[float]:
    """Rough ETA in seconds: linear extrapolation from elapsed time and histories done.

    Deliberately simple -- ``elapsed × (1 − f) / f`` over the whole run's histories.  It
    ignores per-field startup cost and any SLURM queue wait folded into ``submitted``, so it
    is an estimate, not a promise.  Returns None until there is enough to extrapolate from.
    """
    done = sum(p.histories_done for p in progress)
    total = sum(p.histories_total for p in progress)
    if total <= 0 or done <= 0 or done >= total:
        return None
    try:
        started = datetime.datetime.fromisoformat(submitted) if submitted else None
    except (ValueError, TypeError):
        return None
    if started is None:
        return None
    elapsed = ((now or datetime.datetime.now()) - started).total_seconds()
    if elapsed <= 0:
        return None
    fraction = done / total
    return elapsed * (1.0 - fraction) / fraction


def estimate_completion_time(
    progress: List[FieldProgress], submitted: Optional[str],
    now: Optional[datetime.datetime] = None,
) -> Optional[datetime.datetime]:
    """Rough wall-clock finish time, or None if it cannot be estimated yet."""
    now = now or datetime.datetime.now()
    remaining = estimate_remaining_seconds(progress, submitted, now=now)
    if remaining is None:
        return None
    return now + datetime.timedelta(seconds=remaining)


def cancel_run(run_dir: str | os.PathLike) -> None:
    """Best-effort stop of an unfinished run, so its directory can be deleted safely.

    Never raises: a job that already exited, or a pid that has been recycled away, is not
    an error at the call site (a user pressing "delete").
    """
    run_dir = Path(run_dir)
    info = read_run_metadata(run_dir)
    if info is None:
        return
    try:
        _cancel_marker(run_dir).write_text(datetime.datetime.now().isoformat(timespec="seconds") + "\n")
    except OSError:
        pass

    if info.backend == SLURM:
        idents = sorted({f.ident for f in info.fields if f.ident})
        if idents and shutil.which("scancel"):
            subprocess.run(["scancel", *idents], capture_output=True, text=True)
        return

    # Local backend: the fields share one detached shell (a process-group leader on POSIX, a
    # new-process-group root on Windows).  Stopping the worker takes TOPAS down with it.
    for pid in sorted({f.ident for f in info.fields if f.ident}):
        portable.terminate_worker(pid)
    start_next_local_run(_studies_root_for(run_dir))


def main(argv: Optional[list[str]] = None) -> int:
    """Small worker entry point used by the local FIFO scheduler."""
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) == 2 and argv[0] == "--start-next":
        start_next_local_run(argv[1])
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
