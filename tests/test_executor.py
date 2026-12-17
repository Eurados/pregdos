"""Tests for the SLURM / local execution backends (issue #43)."""

import json
import os
import subprocess
import time
from pathlib import Path

import pytest

from pregdos import executor, field_memory, portable, structure_metrics


@pytest.fixture
def run_dir(tmp_path):
    """A run directory holding two generated TOPAS inputs."""
    (tmp_path / "topas_field01.txt").write_text("# topas")
    (tmp_path / "topas_field02.txt").write_text("# topas")
    return tmp_path


@pytest.fixture(autouse=True)
def _clear_env(monkeypatch):
    monkeypatch.delenv("PREGDOS_EXECUTOR", raising=False)
    monkeypatch.delenv("TOPAS_BIN", raising=False)
    # What this machine has free must not decide a test's thread counts (#175).
    monkeypatch.setattr(executor.field_memory, "available_memory", lambda: None)


# --- backend selection ---

def test_auto_prefers_slurm_when_sbatch_present(monkeypatch):
    monkeypatch.setattr(executor.shutil, "which", lambda name: "/usr/bin/sbatch")
    assert executor.select_backend() == executor.SLURM


def test_auto_falls_back_to_local_without_sbatch(monkeypatch):
    """The failure the user hit: no sbatch (and no runuser) on a plain workstation."""
    monkeypatch.setattr(executor.shutil, "which", lambda name: None)
    assert executor.select_backend() == executor.LOCAL


def test_explicit_backend_overrides_detection(monkeypatch):
    monkeypatch.setattr(executor.shutil, "which", lambda name: None)
    monkeypatch.setenv("PREGDOS_EXECUTOR", "slurm")
    assert executor.select_backend() == executor.SLURM

    monkeypatch.setattr(executor.shutil, "which", lambda name: "/usr/bin/sbatch")
    monkeypatch.setenv("PREGDOS_EXECUTOR", "local")
    assert executor.select_backend() == executor.LOCAL


# --- the wrapped command ---

def test_field_command_records_topas_exit_code(monkeypatch):
    monkeypatch.setenv("TOPAS_BIN", "/opt/topas")
    cmd = executor.field_command("topas_field01.txt")
    assert cmd == "/opt/topas topas_field01.txt > topas_field01.log 2>&1; echo $? > topas_field01.exit_code"


def test_field_command_quotes_hostile_names(monkeypatch):
    monkeypatch.setenv("TOPAS_BIN", "my topas")
    cmd = executor.field_command("a b.txt")
    assert "'my topas'" in cmd and "'a b.txt'" in cmd


# --- local backend ---

@pytest.mark.parametrize("backend", [executor.SLURM, executor.LOCAL])
def test_material_identity_comes_from_the_pasted_table(run_dir, monkeypatch, mocker, backend):
    """dicomexport >= 2.0 pastes the table (-S) and records its SHA-256.  That is what TOPAS
    reads, so it is the identity -- not whatever file sits at that path now."""
    sha = "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"     # sha256("abc")
    (run_dir.parent / "HUtoMaterial Site.txt").write_bytes(b"changed since conversion")
    (run_dir / "topas_field01.txt").write_text(
        f"# INCLUDE_INLINE: ../HUtoMaterial Site.txt sha256={sha}\n"
        f"# BEGIN INCLUDE_INLINE: ../HUtoMaterial Site.txt sha256={sha}\n"
        "abc\n"
        "# END INCLUDE_INLINE: ../HUtoMaterial Site.txt\n"
    )
    monkeypatch.setenv("PREGDOS_EXECUTOR", backend)
    mocker.patch.object(executor.subprocess, "run", return_value=mocker.Mock(
        returncode=0, stdout="Submitted batch job 123\n"))
    mocker.patch.object(executor, "start_next_local_run")

    executor.submit_run(run_dir, ["topas_field01.txt"])

    saved = executor.read_run_metadata(run_dir)
    assert saved.material_table == "HUtoMaterial Site.txt"
    assert saved.material_table_sha256 == sha


def test_submission_records_what_the_run_was_converted_with(run_dir, monkeypatch, mocker):
    """From the first field's header, into run.json -- so a report can say it after the site's
    directory or dicomexport itself has changed (#132)."""
    from tests.test_provenance import FIELD

    (run_dir / "topas_field01.txt").write_text(FIELD)
    monkeypatch.setenv("PREGDOS_EXECUTOR", executor.LOCAL)
    mocker.patch.object(executor, "start_next_local_run")

    executor.submit_run(run_dir, ["topas_field01.txt"])

    record = executor.read_run_metadata(run_dir).conversion
    assert record.material_overrides == ["Hip implant=ImplantSteel", "BODY=G4_WATER"]
    assert record.config_dir == "/etc/dicomexport (--config-dir)"


def test_the_record_comes_from_a_field_even_when_the_mask_prepass_is_submitted_first(run_dir, monkeypatch, mocker):
    """Reading the pre-pass instead of a field lost dicomexport's header (#161)."""
    from tests.test_provenance import FIELD

    (run_dir / "structure_mask_prepass.txt").write_text("# PregDos RTSTRUCT mask pre-pass\n")
    (run_dir / "topas_field01.txt").write_text(FIELD)
    monkeypatch.setenv("PREGDOS_EXECUTOR", executor.LOCAL)
    mocker.patch.object(executor, "start_next_local_run")

    executor.submit_run(run_dir, ["structure_mask_prepass.txt", "topas_field01.txt"])

    record = executor.read_run_metadata(run_dir).conversion
    assert record is not None
    assert record.config_dir == "/etc/dicomexport (--config-dir)"


@pytest.mark.parametrize("backend", [executor.SLURM, executor.LOCAL])
def test_submission_preserves_material_identity_after_file_changes(run_dir, monkeypatch, mocker, backend):
    """A field converted by dicomexport 1.x names the table with includeFile."""
    table = run_dir.parent / "HUtoMaterial Site.txt"
    table.write_bytes(b"abc")
    (run_dir / "topas_field01.txt").write_text(
        'includeFile = "../HUtoMaterial Site.txt" # selected table\n'
    )
    monkeypatch.setenv("PREGDOS_EXECUTOR", backend)
    mocker.patch.object(executor.subprocess, "run", return_value=mocker.Mock(
        returncode=0, stdout="Submitted batch job 123\n"))
    mocker.patch.object(executor, "start_next_local_run")

    executor.submit_run(run_dir, ["topas_field01.txt"])
    table.write_bytes(b"changed after submission")
    saved = executor.read_run_metadata(run_dir)
    assert saved.material_table == "HUtoMaterial Site.txt"
    assert saved.material_table_sha256 == "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"

    # The local scheduler rewrites run metadata as queued fields acquire process ids.
    executor._write_run_metadata(run_dir, saved)
    table.unlink()
    assert executor.read_run_metadata(run_dir).material_table_sha256 == saved.material_table_sha256


def _wait_for(path: Path, timeout=10.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if path.exists():
            return True
        time.sleep(0.02)
    return False


def test_local_backend_runs_fields_and_writes_sentinels(run_dir, monkeypatch):
    """End-to-end through the real local backend, with `true` standing in for TOPAS."""
    monkeypatch.setenv("PREGDOS_EXECUTOR", "local")
    monkeypatch.setenv("TOPAS_BIN", "true")

    info = executor.submit_run(run_dir, ["topas_field01.txt", "topas_field02.txt"])
    assert info.backend == executor.LOCAL
    assert len(info.fields) == 2

    assert _wait_for(run_dir / "topas_field02.exit_code")
    assert (run_dir / "topas_field01.exit_code").read_text().strip() == "0"
    assert executor.run_status(run_dir) == executor.COMPLETED


def test_local_backend_records_failure_and_captures_log(run_dir, monkeypatch):
    """A crashing TOPAS yields a non-zero sentinel and its output lands in the log."""
    monkeypatch.setenv("PREGDOS_EXECUTOR", "local")
    # `sh -c 'echo boom >&2; exit 3'` would need quoting; a missing binary is simpler and
    # exercises the same path: non-zero exit, diagnostics on stderr -> the log file.
    monkeypatch.setenv("TOPAS_BIN", "false")

    executor.submit_run(run_dir, ["topas_field01.txt"])
    assert _wait_for(run_dir / "topas_field01.exit_code")

    assert (run_dir / "topas_field01.exit_code").read_text().strip() == "1"
    assert (run_dir / "topas_field01.log").exists()
    assert executor.field_status(run_dir, "topas_field01.txt") == executor.FAILED
    assert executor.run_status(run_dir) == executor.FAILED


def test_local_backend_continues_after_a_failing_field(run_dir, monkeypatch):
    """Fields are chained with `;`, so one crash must not skip the rest."""
    monkeypatch.setenv("PREGDOS_EXECUTOR", "local")
    monkeypatch.setenv("TOPAS_BIN", "false")
    executor.submit_run(run_dir, ["topas_field01.txt", "topas_field02.txt"])

    assert _wait_for(run_dir / "topas_field02.exit_code")
    assert executor.field_status(run_dir, "topas_field02.txt") == executor.FAILED


def test_local_backend_queues_second_run_while_one_is_running(tmp_path, monkeypatch):
    monkeypatch.setenv("PREGDOS_EXECUTOR", "local")
    monkeypatch.setenv("TOPAS_BIN", "sleep")
    study = tmp_path / "alpha"
    run1 = study / "run_20260712_100000"
    run2 = study / "run_20260712_100001"
    run1.mkdir(parents=True)
    run2.mkdir()

    info1 = executor.submit_run(run1, ["30"])
    info2 = executor.submit_run(run2, ["30"])

    assert info1.fields[0].ident
    assert info2.fields[0].ident == ""
    assert executor.run_status(run1) == executor.RUNNING
    assert executor.run_status(run2) == executor.QUEUED

    executor.cancel_run(run1)
    # Canceling the active run advances the queue, so clean up the second worker too.
    deadline = time.time() + 2
    while time.time() < deadline and not executor.read_run_metadata(run2).fields[0].ident:
        time.sleep(0.02)
    pid2 = executor.read_run_metadata(run2).fields[0].ident
    executor.cancel_run(run2)
    if pid2:
        deadline = time.time() + 5
        while time.time() < deadline and _proc_state(int(pid2)) not in ("", "Z"):
            time.sleep(0.02)


def test_scheduler_waits_for_a_canceled_worker_to_actually_die(tmp_path, monkeypatch, mocker):
    """SIGTERM is asynchronous: a multithreaded TOPAS flushing its scorers takes time to exit.

    The cancel marker makes ``run_status`` report CANCELED immediately, so without an explicit
    liveness check the scheduler would see "nothing is RUNNING" and launch the next run *while
    the old one is still on the CPU* -- exactly what the one-run-at-a-time queue exists to stop.
    """
    monkeypatch.setenv("PREGDOS_EXECUTOR", "local")
    study = tmp_path / "alpha"
    dying = study / "run_20260712_100000"
    queued = study / "run_20260712_100001"
    dying.mkdir(parents=True)
    queued.mkdir()

    (dying / executor.RUN_METADATA).write_text(json.dumps({
        "backend": "local", "submitted": "a",
        "fields": [{"topas_file": "topas_field01.txt", "ident": "4242"}],
    }))
    (dying / executor.CANCEL_MARKER).write_text("now\n")
    (queued / executor.RUN_METADATA).write_text(json.dumps({
        "backend": "local", "submitted": "b",
        "fields": [{"topas_file": "topas_field01.txt", "ident": ""}],
    }))

    launch = mocker.patch("pregdos.executor._launch_local_worker")

    # The canceled worker has not exited yet.
    mocker.patch("pregdos.executor.portable.worker_alive", return_value=True)
    assert executor.start_next_local_run(tmp_path) is None
    launch.assert_not_called()

    # It is gone now, so the queue may advance.
    mocker.patch("pregdos.executor.portable.worker_alive", return_value=False)
    assert executor.start_next_local_run(tmp_path) == queued
    launch.assert_called_once()


def test_cancel_marks_local_run_as_canceled(run_dir):
    (run_dir / executor.RUN_METADATA).write_text(json.dumps({
        "backend": "local", "submitted": "now",
        "fields": [{"topas_file": "topas_field01.txt", "ident": ""}],
    }))

    executor.cancel_run(run_dir)

    assert executor.run_status(run_dir) == executor.CANCELED
    assert executor.field_status(run_dir, "topas_field01.txt") == executor.CANCELED


def test_move_local_run_up_swaps_fifo_order(tmp_path):
    study = tmp_path / "alpha"
    run1 = study / "run_20260712_100000"
    run2 = study / "run_20260712_100001"
    run1.mkdir(parents=True)
    run2.mkdir()
    (run1 / executor.RUN_METADATA).write_text(json.dumps({
        "backend": "local", "submitted": "2026-07-12T10:00:00",
        "fields": [{"topas_file": "topas_field01.txt", "ident": ""}],
    }))
    (run2 / executor.RUN_METADATA).write_text(json.dumps({
        "backend": "local", "submitted": "2026-07-12T10:01:00",
        "fields": [{"topas_file": "topas_field01.txt", "ident": ""}],
    }))

    assert executor.move_local_run_up(tmp_path, run2)

    assert executor.read_run_metadata(run1).submitted == "2026-07-12T10:01:00"
    assert executor.read_run_metadata(run2).submitted == "2026-07-12T10:00:00"


# --- slurm backend ---

def test_slurm_backend_chdirs_into_run_dir(run_dir, monkeypatch, mocker):
    """TOPAS must run from the run dir: the .txt's paths are relative to it (#41)."""
    monkeypatch.setenv("PREGDOS_EXECUTOR", "slurm")
    fake = mocker.Mock(returncode=0, stdout="Submitted batch job 77\n", stderr="")
    run = mocker.patch("pregdos.executor.subprocess.run", return_value=fake)
    mocker.patch("pregdos.executor.os.geteuid", return_value=1000)  # not root -> no runuser

    info = executor.submit_run(run_dir, ["topas_field01.txt"])
    assert info.backend == executor.SLURM
    assert info.fields[0].ident == "77"

    argv = run.call_args[0][0]
    assert argv[0] == "sbatch"          # no runuser prefix when unprivileged
    assert f"--chdir={run_dir}" in argv
    assert argv[-1] == executor.field_command("topas_field01.txt")


def test_slurm_backend_uses_runuser_when_root(run_dir, monkeypatch, mocker):
    monkeypatch.setenv("PREGDOS_EXECUTOR", "slurm")
    mocker.patch("pregdos.executor.subprocess.run",
                 return_value=mocker.Mock(returncode=0, stdout="Submitted batch job 1\n", stderr=""))
    mocker.patch("pregdos.executor.os.geteuid", return_value=0)
    mocker.patch("pregdos.executor.shutil.which", return_value="/usr/sbin/runuser")

    executor.submit_run(run_dir, ["topas_field01.txt"])
    argv = executor.subprocess.run.call_args[0][0]
    assert argv[:4] == ["/usr/sbin/runuser", "-u", "slurm", "--"]


def test_slurm_submission_failure_is_collected_not_raised(run_dir, monkeypatch, mocker):
    monkeypatch.setenv("PREGDOS_EXECUTOR", "slurm")
    mocker.patch("pregdos.executor.subprocess.run",
                 return_value=mocker.Mock(returncode=1, stdout="", stderr="slurmctld down"))
    mocker.patch("pregdos.executor.os.geteuid", return_value=1000)

    info = executor.submit_run(run_dir, ["topas_field01.txt"])
    assert info.fields == []
    assert "slurmctld down" in info.errors[0]
    # nothing was launched, so no metadata is written
    assert not (run_dir / executor.RUN_METADATA).exists()


# --- status is read from disk, not from process state ---

def test_status_survives_a_restart(run_dir):
    """Nothing is remembered in-process: run.json plus sentinels are the whole story."""
    (run_dir / executor.RUN_METADATA).write_text(json.dumps({
        "backend": "slurm", "submitted": "2026-07-09T12:00:00",
        "fields": [{"topas_file": "topas_field01.txt", "ident": "5"},
                   {"topas_file": "topas_field02.txt", "ident": "6"}],
    }))

    assert executor.run_status(run_dir) == executor.RUNNING

    (run_dir / "topas_field01.exit_code").write_text("0\n")
    assert executor.run_status(run_dir) == executor.RUNNING   # field02 still going

    (run_dir / "topas_field02.exit_code").write_text("0\n")
    assert executor.run_status(run_dir) == executor.COMPLETED

    (run_dir / "topas_field02.exit_code").write_text("139\n")
    assert executor.run_status(run_dir) == executor.FAILED


def test_unparseable_sentinel_counts_as_failure(run_dir):
    (run_dir / "topas_field01.exit_code").write_text("")
    assert executor.field_status(run_dir, "topas_field01.txt") == executor.FAILED


def test_status_of_unsubmitted_run_is_queued(run_dir):
    assert executor.run_status(run_dir) == executor.QUEUED
    assert executor.read_run_metadata(run_dir) is None


def test_corrupt_metadata_does_not_raise(run_dir):
    (run_dir / executor.RUN_METADATA).write_text("{ not json")
    assert executor.read_run_metadata(run_dir) is None


@pytest.mark.parametrize("payload", [
    '[1, 2, 3]',                                        # valid JSON, wrong shape
    '"a string"',
    'null',
    '{"fields": "not a list"}',
    '{"fields": [1, 2]}',                               # entries not objects
    '{"fields": [{"ident": "5"}]}',                     # entry missing topas_file
    '{"fields": [{"topas_file": null, "ident": "5"}]}',
    '{"fields": [{"topas_file": "", "ident": "5"}]}',
])
def test_malformed_metadata_never_raises(run_dir, payload):
    """run.json may be truncated by a crash or half-written while we read it.  Every caller
    is a page render, so a bad shape must not 500 the jobs page."""
    (run_dir / executor.RUN_METADATA).write_text(payload)
    info = executor.read_run_metadata(run_dir)          # must not raise
    assert info is None or info.fields == []
    assert executor.run_status(run_dir) == executor.QUEUED
    executor.cancel_run(run_dir)                        # must not raise either


def test_malformed_entries_are_skipped_not_fatal(run_dir):
    """A partially valid file still yields the fields we can understand."""
    (run_dir / executor.RUN_METADATA).write_text(json.dumps({
        "backend": "local", "submitted": "2026-07-09T12:00:00",
        "fields": [
            {"ident": "1"},                             # no topas_file -> skipped
            {"topas_file": "topas_field01.txt", "ident": "2"},
            "garbage",                                  # not an object -> skipped
        ],
    }))
    info = executor.read_run_metadata(run_dir)
    assert [f.topas_file for f in info.fields] == ["topas_field01.txt"]


def test_unknown_backend_falls_back_to_local(run_dir):
    (run_dir / executor.RUN_METADATA).write_text(json.dumps({
        "backend": "kubernetes", "submitted": 12345,
        "fields": [{"topas_file": "f.txt"}],
    }))
    info = executor.read_run_metadata(run_dir)
    assert info.backend == executor.LOCAL
    assert info.submitted == ""
    assert info.fields[0].ident == ""


# --- cancellation ---

def test_cancel_local_run_kills_the_process_group(run_dir, monkeypatch, mocker):
    monkeypatch.setenv("PREGDOS_EXECUTOR", "local")
    monkeypatch.setenv("TOPAS_BIN", "sleep 30 #")  # long-running stand-in

    (run_dir / executor.RUN_METADATA).write_text(json.dumps({
        "backend": "local", "submitted": "now",
        "fields": [{"topas_file": "topas_field01.txt", "ident": "4242"}],
    }))
    killpg = mocker.patch("pregdos.executor.os.killpg")
    executor.cancel_run(run_dir)
    # `killpg` is called more than once: cancel_run() kicks the scheduler, which probes the same
    # process group with signal 0 to find out whether the worker has actually exited yet -- it
    # must not start the next run while a SIGTERMed TOPAS is still shutting down.  What this test
    # is about is only that the TERM was delivered to the group.
    killpg.assert_any_call(4242, executor.signal.SIGTERM)


def test_cancel_slurm_run_calls_scancel(run_dir, mocker):
    (run_dir / executor.RUN_METADATA).write_text(json.dumps({
        "backend": "slurm", "submitted": "now",
        "fields": [{"topas_file": "f1.txt", "ident": "9"}, {"topas_file": "f2.txt", "ident": "9"}],
    }))
    mocker.patch("pregdos.executor.shutil.which", return_value="/usr/bin/scancel")
    run = mocker.patch("pregdos.executor.subprocess.run")
    executor.cancel_run(run_dir)
    run.assert_called_once_with(["scancel", "9"], capture_output=True, text=True)


def test_cancel_is_safe_when_process_is_gone(run_dir, mocker):
    (run_dir / executor.RUN_METADATA).write_text(json.dumps({
        "backend": "local", "submitted": "now",
        "fields": [{"topas_file": "f1.txt", "ident": "999999"}],
    }))
    mocker.patch("pregdos.executor.os.killpg", side_effect=ProcessLookupError)
    executor.cancel_run(run_dir)  # must not raise


def test_cancel_without_metadata_is_a_noop(run_dir):
    executor.cancel_run(run_dir)  # must not raise


def _proc_state(pid: int) -> str:
    """Linux process state letter, or '' when the pid is gone.

    A killed child of this process becomes a zombie ('Z') until it is reaped, and a zombie
    still answers ``killpg(pid, 0)`` -- so liveness must be judged on the state, not on
    whether the pid can be signalled.
    """
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return ""
    # The comm field may contain spaces/parens; state is the first field after the last ')'
    return stat[stat.rindex(")") + 2]


def test_real_local_run_can_be_cancelled(run_dir, monkeypatch):
    """Kill the detached shell's process group and the running TOPAS goes with it."""
    monkeypatch.setenv("PREGDOS_EXECUTOR", "local")
    monkeypatch.setenv("TOPAS_BIN", "sleep")
    # field_command() builds `sleep 30 > 30.log 2>&1; ...`, i.e. a long-running stand-in.
    info = executor.submit_run(run_dir, ["30"])
    pid = int(info.fields[0].ident)

    time.sleep(0.1)
    assert _proc_state(pid) in ("S", "R"), "the run should still be going"
    assert not (run_dir / "30.exit_code").exists()

    executor.cancel_run(run_dir)

    deadline = time.time() + 5
    while time.time() < deadline and _proc_state(pid) not in ("", "Z"):
        time.sleep(0.02)
    # gone, or a zombie awaiting reaping -- either way it is no longer sleeping
    assert _proc_state(pid) in ("", "Z")
    assert not (run_dir / "30.exit_code").exists(), "cancelled run must not report success"


# --- process-group liveness: a zombie is not a running job ---

def _wait_for_state(pid, wanted, timeout=5.0):
    """Poll /proc until the process reaches `wanted` (e.g. "Z" for zombie)."""
    import time
    from pathlib import Path as _Path
    state = None
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            state = (_Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split())[0]
        except (OSError, IndexError):
            return None
        if state == wanted:
            return state
        time.sleep(0.01)
    return state


def test_process_group_alive_is_false_for_a_zombie():
    """The bug: cancelling left the wrapper shell defunct, and `killpg(pid, 0)` succeeds on a
    zombie -- so the scheduler saw a dead run as running and never started anything again."""
    import os
    import subprocess

    proc = subprocess.Popen(["sh", "-c", "exit 0"], start_new_session=True)
    try:
        assert _wait_for_state(proc.pid, "Z") == "Z"        # defunct, not yet reaped
        os.killpg(proc.pid, 0)                              # what the old check relied on
        assert portable.worker_alive(str(proc.pid)) is False
    finally:
        proc.wait()                                         # reap, so the test leaks nothing


def test_process_group_alive_is_true_for_a_running_worker():
    import subprocess

    proc = subprocess.Popen(["sleep", "30"], start_new_session=True)
    try:
        assert portable.worker_alive(str(proc.pid)) is True
    finally:
        proc.kill()
        proc.wait()


def test_process_group_alive_is_false_for_an_unusable_ident():
    assert portable.worker_alive("") is False
    assert portable.worker_alive("not-a-pid") is False
    assert portable.worker_alive("21474836") is False       # no such group


# --- issue #80: a failed field must not make a live run look finished ---

def test_run_status_stays_running_while_a_later_field_is_unfinished(tmp_path):
    """The fields share one shell chained with `;`, so field01 crashing does not stop field02.

    Reporting the run as failed here is what made it uncancellable and let the scheduler
    start a second run alongside it.
    """
    (tmp_path / executor.RUN_METADATA).write_text(json.dumps({
        "backend": "local", "submitted": "now",
        "fields": [{"topas_file": "topas_field01.txt", "ident": "1"},
                   {"topas_file": "topas_field02.txt", "ident": "1"}],
    }))
    (tmp_path / "topas_field01.exit_code").write_text("139\n")     # SIGSEGV
    # field02 has no sentinel yet: still going.

    assert executor.field_status(tmp_path, "topas_field01.txt") == executor.FAILED
    assert executor.run_status(tmp_path) == executor.RUNNING

    (tmp_path / "topas_field02.exit_code").write_text("0\n")
    assert executor.run_status(tmp_path) == executor.FAILED        # terminal only once done


def test_scheduler_is_blocked_by_a_live_worker_whose_field_failed(tmp_path, mocker, monkeypatch):
    """The observed bug: field01 died, the run read "failed", and the queue advanced anyway."""
    monkeypatch.setenv("PREGDOS_EXECUTOR", "local")
    study = tmp_path / "alpha"
    busy = study / "run_20260819_133337"
    waiting = study / "run_20260819_135539"
    busy.mkdir(parents=True)
    waiting.mkdir()

    (busy / executor.RUN_METADATA).write_text(json.dumps({
        "backend": "local", "submitted": "a",
        "fields": [{"topas_file": "topas_field01.txt", "ident": "4242"},
                   {"topas_file": "topas_field02.txt", "ident": "4242"}],
    }))
    (busy / "topas_field01.exit_code").write_text("139\n")
    (waiting / executor.RUN_METADATA).write_text(json.dumps({
        "backend": "local", "submitted": "b",
        "fields": [{"topas_file": "topas_field01.txt", "ident": ""}],
    }))

    launch = mocker.patch("pregdos.executor._launch_local_worker")

    mocker.patch("pregdos.executor.portable.worker_alive", return_value=True)
    assert executor.start_next_local_run(tmp_path) is None
    launch.assert_not_called()

    mocker.patch("pregdos.executor.portable.worker_alive", return_value=False)
    assert executor.start_next_local_run(tmp_path) == waiting


def test_process_group_alive_ignores_a_pid_recycled_into_another_directory(tmp_path):
    """A run directory outlives the pid in its metadata; an unrelated process that inherits
    that pid must not be mistaken for our worker."""
    import subprocess

    other = tmp_path / "somewhere_else"
    other.mkdir()
    proc = subprocess.Popen(["sleep", "30"], cwd=str(other), start_new_session=True)
    try:
        assert portable.worker_alive(str(proc.pid)) is True          # it is alive
        assert portable.worker_alive(str(proc.pid), tmp_path) is False  # but not ours
        assert portable.worker_alive(str(proc.pid), other) is True
    finally:
        proc.kill()
        proc.wait()


def test_worker_alive_is_false_for_a_run_that_never_started(tmp_path):
    (tmp_path / executor.RUN_METADATA).write_text(json.dumps({
        "backend": "local", "submitted": "now",
        "fields": [{"topas_file": "topas_field01.txt", "ident": ""}],
    }))
    assert executor.worker_alive(tmp_path) is False


# --- issue #82: a signal death must not read like a bad input ---

@pytest.mark.parametrize("code,expected", [
    ("1", "TOPAS exited with code 1"),
    ("99", "TOPAS exited with code 99"),
    ("134", "killed by SIGABRT"),
    ("137", "killed by SIGKILL"),
    ("139", "killed by SIGSEGV"),
])
def test_field_failure_decodes_the_exit_code(tmp_path, code, expected):
    (tmp_path / "topas_field01.exit_code").write_text(code + "\n")
    assert executor.field_failure(tmp_path, "topas_field01.txt").startswith(expected)


def test_field_failure_explains_the_two_out_of_memory_deaths(tmp_path):
    """SIGKILL and SIGSEGV can both mean "too big for this machine", which the bare code hides."""
    for code in ("137", "139"):
        (tmp_path / "topas_field01.exit_code").write_text(code + "\n")
        assert "memory" in executor.field_failure(tmp_path, "topas_field01.txt")


def test_a_segfault_is_not_asserted_to_be_memory(tmp_path):
    """A corrupted TOPAS/Geant4 build segfaults too; "out of memory" sent a user looking in the
    wrong place (#175)."""
    (tmp_path / "topas_field01.exit_code").write_text("139\n")
    reason = executor.field_failure(tmp_path, "topas_field01.txt")
    assert "usually out of memory" not in reason
    assert "installation" in reason


def test_field_failure_is_none_for_success_and_for_an_unfinished_field(tmp_path):
    assert executor.field_failure(tmp_path, "topas_field01.txt") is None   # no sentinel yet
    (tmp_path / "topas_field01.exit_code").write_text("0\n")
    assert executor.field_failure(tmp_path, "topas_field01.txt") is None


def test_field_progress_carries_the_failure_reason(tmp_path):
    (tmp_path / "topas_field01.exit_code").write_text("139\n")
    progress = executor.field_progress(tmp_path, "topas_field01.txt")
    assert progress.status == executor.FAILED
    assert "SIGSEGV" in progress.failure


def test_field_progress_has_no_failure_reason_while_running(tmp_path):
    progress = executor.field_progress(tmp_path, "topas_field01.txt")
    assert progress.status == executor.RUNNING and progress.failure is None


# --- site SLURM: the [scheduler] config section (#89, #96) ---

def _sbatch_argv_with(config_text, run_dir, monkeypatch, mocker, write_config, topas_file="topas_field01.txt"):
    """Submit one field under the given config and return the argv sbatch was called with."""
    write_config(config_text)
    monkeypatch.setenv("PREGDOS_EXECUTOR", "slurm")
    run = mocker.patch("pregdos.executor.subprocess.run",
                       return_value=mocker.Mock(returncode=0, stdout="Submitted batch job 1\n", stderr=""))
    mocker.patch("pregdos.executor.os.geteuid", return_value=1000)
    executor.submit_run(run_dir, [topas_file])
    return run.call_args[0][0]


def test_scheduler_flags_are_omitted_when_unset(run_dir, monkeypatch, mocker, write_config):
    """An empty partition means SLURM applies its own site default, not --partition=''."""
    argv = _sbatch_argv_with("[scheduler]\n", run_dir, monkeypatch, mocker, write_config)
    joined = " ".join(argv)
    for flag in ("--partition", "--account", "--qos", "--time", "--mem="):
        assert flag not in joined


@pytest.mark.parametrize("key, value, expected", [
    ("partition", "clinical", "--partition=clinical"),
    ("account", "radonc", "--account=radonc"),
    ("qos", "high", "--qos=high"),
    ("walltime", "04:00:00", "--time=04:00:00"),
    ("memory", "16G", "--mem=16G"),
])
def test_scheduler_flags_reach_sbatch(run_dir, monkeypatch, mocker, write_config, key, value, expected):
    argv = _sbatch_argv_with(f'[scheduler]\n{key} = "{value}"\n', run_dir, monkeypatch, mocker, write_config)
    assert expected in argv


def test_sbatch_argv_shape_survives_every_optional_flag(run_dir, monkeypatch, mocker, write_config):
    """sbatch first and --wrap last are both load-bearing; optional flags go between."""
    argv = _sbatch_argv_with(
        '[scheduler]\npartition = "clinical"\naccount = "radonc"\nqos = "high"\n'
        'walltime = "04:00:00"\nmemory = "16G"\n',
        run_dir, monkeypatch, mocker, write_config,
    )
    assert argv[0] == "sbatch"
    assert argv[-2] == "--wrap"
    assert argv[-1] == executor.field_command("topas_field01.txt")


def test_cpus_per_task_comes_from_config(run_dir, monkeypatch, mocker, write_config):
    argv = _sbatch_argv_with("[scheduler]\ncpus_per_task = 8\n", run_dir, monkeypatch, mocker, write_config)
    assert "--cpus-per-task=8" in argv


def test_cpus_per_task_zero_falls_back_to_cpu_count(write_config, monkeypatch):
    write_config("[scheduler]\ncpus_per_task = 0\n")
    monkeypatch.setattr(executor.os, "cpu_count", lambda: 12)
    assert executor._cpus_per_task("topas_field01.txt") == 12


def test_prepass_stays_single_threaded_whatever_the_site_configures(write_config):
    """A site asking for 32 CPUs must not inflate a single-threaded mask rasterisation."""
    write_config("[scheduler]\ncpus_per_task = 32\n")
    assert executor._cpus_per_task("structure_mask_prepass.txt") == 1
    assert executor._cpus_per_task("topas_field01.txt") == 32


# --- submit identity ---

def test_submit_as_user_empty_never_drops_privileges(run_dir, monkeypatch, mocker, write_config):
    """The site-SLURM case: PregDos submits as its own service account, even if it is root."""
    write_config('[scheduler]\nsubmit_as_user = ""\n')
    monkeypatch.setenv("PREGDOS_EXECUTOR", "slurm")
    run = mocker.patch("pregdos.executor.subprocess.run",
                       return_value=mocker.Mock(returncode=0, stdout="Submitted batch job 1\n", stderr=""))
    mocker.patch("pregdos.executor.os.geteuid", return_value=0)
    mocker.patch("pregdos.executor.shutil.which", return_value="/usr/sbin/runuser")

    executor.submit_run(run_dir, ["topas_field01.txt"])
    assert run.call_args[0][0][0] == "sbatch"


def test_submit_as_user_names_an_account(run_dir, monkeypatch, mocker, write_config):
    write_config('[scheduler]\nsubmit_as_user = "pregdos"\n')
    monkeypatch.setenv("PREGDOS_EXECUTOR", "slurm")
    run = mocker.patch("pregdos.executor.subprocess.run",
                       return_value=mocker.Mock(returncode=0, stdout="Submitted batch job 1\n", stderr=""))
    mocker.patch("pregdos.executor.os.geteuid", return_value=0)
    mocker.patch("pregdos.executor.shutil.which", return_value="/usr/sbin/runuser")

    executor.submit_run(run_dir, ["topas_field01.txt"])
    assert run.call_args[0][0][:4] == ["/usr/sbin/runuser", "-u", "pregdos", "--"]


# --- the module-load prologue ---

PROLOGUE = '[scheduler]\nprologue = ". /etc/profile.d/modules.sh\\nmodule load topas"\n'


def test_prologue_heads_the_sbatch_wrap(run_dir, monkeypatch, mocker, write_config):
    argv = _sbatch_argv_with(PROLOGUE, run_dir, monkeypatch, mocker, write_config)
    assert argv[-1].startswith(". /etc/profile.d/modules.sh\nmodule load topas\n")
    assert argv[-1].endswith(executor.field_command("topas_field01.txt"))


def test_prologue_runs_once_per_local_run_not_once_per_field(run_dir, monkeypatch, mocker, write_config):
    """The property that motivated _with_prologue: the local backend chains fields into one sh -c."""
    write_config(PROLOGUE)
    monkeypatch.setenv("PREGDOS_EXECUTOR", "local")
    popen = mocker.patch("pregdos.executor.subprocess.Popen",
                         return_value=mocker.Mock(pid=4242))

    executor.submit_run(run_dir, ["topas_field01.txt", "topas_field02.txt"])

    script = popen.call_args[0][0][2]      # ["sh", "-c", script]
    assert script.count("module load topas") == 1
    assert script.startswith(". /etc/profile.d/modules.sh\nmodule load topas\n")
    assert "topas_field01.txt" in script and "topas_field02.txt" in script


def test_no_prologue_leaves_the_command_byte_identical(run_dir, monkeypatch, mocker, write_config):
    argv = _sbatch_argv_with("[scheduler]\n", run_dir, monkeypatch, mocker, write_config)
    assert argv[-1] == executor.field_command("topas_field01.txt")
    assert executor._with_prologue("anything") == "anything"


# ---------------------------------------------------------------------------
# Thread count: what the file asks for must match what the scheduler granted
# ---------------------------------------------------------------------------

DICOMEXPORT_SETUP = """\
i:Ts/ShowHistoryCountAtInterval          = 100000
i:Ts/NumberOfThreads                     = 0
b:Ts/ShowCPUTime                         = "True"
"""


def test_zero_threads_becomes_the_granted_cpu_count(tmp_path):
    """0 means "every core on the machine", which is not what SLURM allocated."""
    path = tmp_path / "topas_field01.txt"
    path.write_text(DICOMEXPORT_SETUP)

    executor.set_thread_count(path, 16)

    assert "i:Ts/NumberOfThreads                     = 16" in path.read_text()
    assert "= 0" not in path.read_text()


def test_thread_count_is_replaced_not_duplicated(tmp_path):
    """TOPAS rejects a parameter defined twice, so the key must be rewritten in place."""
    path = tmp_path / "topas_field01.txt"
    path.write_text(DICOMEXPORT_SETUP)

    executor.set_thread_count(path, 16)
    executor.set_thread_count(path, 30)

    assert path.read_text().count("i:Ts/NumberOfThreads") == 1
    assert "= 30" in path.read_text()


def test_thread_count_is_appended_when_the_key_is_absent(tmp_path):
    path = tmp_path / "hand_written.txt"
    path.write_text("d:Ge/World/HLX = 1.0 m\n")

    executor.set_thread_count(path, 8)

    text = path.read_text()
    assert text.count("i:Ts/NumberOfThreads") == 1
    assert "d:Ge/World/HLX" in text            # the original content survives


def test_submit_pins_each_field_to_its_own_allocation(run_dir, monkeypatch, write_config):
    """The pre-pass is single-threaded; the fields get what cpus_per_task grants."""
    monkeypatch.setenv("PREGDOS_EXECUTOR", "local")
    monkeypatch.setenv("TOPAS_BIN", "true")
    write_config("[scheduler]\ncpus_per_task = 16\n")
    prepass = run_dir / "structure_mask_prepass.txt"
    prepass.write_text(DICOMEXPORT_SETUP)
    (run_dir / "topas_field01.txt").write_text(DICOMEXPORT_SETUP)

    executor.submit_run(run_dir, ["structure_mask_prepass.txt", "topas_field01.txt"])

    assert "NumberOfThreads                     = 1\n" in prepass.read_text()
    assert "NumberOfThreads                     = 16\n" in (run_dir / "topas_field01.txt").read_text()


def test_thread_count_follows_the_config_at_submit_time(run_dir, monkeypatch, write_config):
    """cpus_per_task can change between converting a study and submitting it."""
    monkeypatch.setenv("PREGDOS_EXECUTOR", "local")
    monkeypatch.setenv("TOPAS_BIN", "true")
    (run_dir / "topas_field01.txt").write_text(DICOMEXPORT_SETUP)
    write_config("[scheduler]\ncpus_per_task = 30\n")

    executor.submit_run(run_dir, ["topas_field01.txt"])

    assert "= 30" in (run_dir / "topas_field01.txt").read_text()


# ---------------------------------------------------------------------------
# Job names: `squeue` has to be readable with more than one run queued
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("topas_file, expected", [
    ("topas_field02.txt", "DCPT_headphantom:field02"),
    ("structure_mask_prepass.txt", "DCPT_headphantom:prepass"),
])
def test_job_name_identifies_the_study_and_the_field(tmp_path, topas_file, expected):
    run_dir = tmp_path / "DCPT_headphantom" / "run_20260909_195717"
    assert executor._job_name(run_dir, topas_file) == expected


def test_job_name_falls_back_to_the_directory_itself(tmp_path):
    """A run directory that is not under a study dir still names something useful."""
    assert executor._job_name(tmp_path / "loose_run", "topas_field01.txt") == "loose_run:field01"


def test_sbatch_is_given_the_job_name(tmp_path):
    run_dir = tmp_path / "study" / "run_1"
    argv = executor._sbatch_argv(run_dir, "topas_field01.txt")
    assert "--job-name=study:field01" in argv
    assert argv[-2] == "--wrap"          # --wrap stays last


# ---------------------------------------------------------------------------
# run.json must never be observable half-written
#
# read_run_metadata tolerates a torn file by returning None, and start_next_local_run reads
# None as "not submitted" and continues -- skipping the _worker_alive check with it.  A torn
# read of a RUNNING run therefore makes it invisible, the scheduler thinks the local slot is
# free, and starts a second worker: two TOPAS runs on a machine sized for one.
# ---------------------------------------------------------------------------

def test_run_metadata_is_never_readable_half_written(tmp_path):
    """A writer loop in another process, read continuously here.  Without os.replace the
    reader catches a truncated file and read_run_metadata returns None."""
    import subprocess
    import sys
    import textwrap

    run_dir = tmp_path / "run_1"
    run_dir.mkdir()
    # A wide payload widens the window a torn read needs; a tiny file can be written in one go.
    info = executor.RunInfo(
        backend=executor.LOCAL, submitted="now",
        fields=[executor.FieldJob(f"topas_field{n:03d}.txt", str(n)) for n in range(400)],
    )
    executor._write_run_metadata(run_dir, info)

    writer = subprocess.Popen([sys.executable, "-c", textwrap.dedent(f"""
        import sys
        sys.path.insert(0, {str(Path(__file__).resolve().parent.parent)!r})
        from pathlib import Path
        from pregdos import executor
        run_dir = Path({str(run_dir)!r})
        info = executor.RunInfo(
            backend=executor.LOCAL, submitted="now",
            fields=[executor.FieldJob(f"topas_field{{n:03d}}.txt", str(n)) for n in range(400)],
        )
        for _ in range(300):
            executor._write_run_metadata(run_dir, info)
    """)])
    try:
        torn = 0
        reads = 0
        while writer.poll() is None and reads < 4000:
            if executor.read_run_metadata(run_dir) is None:
                torn += 1
            reads += 1
    finally:
        writer.wait(timeout=60)

    assert torn == 0, f"{torn} of {reads} reads saw a half-written run.json"
    assert not list(run_dir.glob("*.tmp")), "a temp file was left behind"


# --- Embedded files keep their bytes (#166) ---

_CRLF_TABLE = "# a table saved on Windows\r\ns:Ge/Patient/ImagingToMaterialConverter = \"Schneider\"\r\n\xe6\r\n"


def _with_crlf_table(path):
    """A field input with a pasted CRLF table, as dicomexport writes it: LF lines of its own,
    the table's bytes as they are, and the SHA-256 of those bytes."""
    import hashlib
    raw = _CRLF_TABLE.encode("latin-1")         # one byte that is not UTF-8, too
    sha = hashlib.sha256(raw).hexdigest()
    path.write_bytes(
        b"# BEGIN INCLUDE_INLINE: ../table.txt sha256=" + sha.encode() + b"\n" + raw
        + b"\n# END INCLUDE_INLINE: ../table.txt\n" + DICOMEXPORT_SETUP.encode())
    return raw


def _pasted_table_bytes(path):
    from pregdos import topas_include
    from pregdos.textio import read_text_exact
    table = topas_include.material_table(read_text_exact(path))
    assert table is not None
    return table.content.encode("utf-8", "surrogateescape"), table.sha256


def test_thread_count_keeps_a_pasted_crlf_table_byte_for_byte(tmp_path):
    import hashlib
    path = tmp_path / "topas_field01.txt"
    raw = _with_crlf_table(path)

    executor.set_thread_count(path, 8)
    executor.set_history_interval(path, 8)

    content, sha = _pasted_table_bytes(path)
    assert content == raw
    assert hashlib.sha256(content).hexdigest() == sha
    assert b"i:Ts/NumberOfThreads                     = 8" in path.read_bytes()


# --- The partition chosen at submission (#146) ---

@pytest.mark.parametrize("chosen, configured, expected", [
    ("long", "short", "--partition=long"),
    ("", "short", None),                      # SLURM's default: no flag at all
    (None, "short", "--partition=short"),     # nothing chosen: the config, as before
    (None, "", None),
])
def test_the_chosen_partition_overrides_the_configured_one(tmp_path, write_config, chosen, configured, expected):
    write_config(f'[scheduler]\npartition = "{configured}"\nsubmit_as_user = ""\n')

    argv = executor._sbatch_argv(tmp_path, "topas_field01.txt", chosen)

    flags = [a for a in argv if a.startswith("--partition")]
    assert flags == ([expected] if expected else [])


def test_run_json_records_the_partition(tmp_path):
    info = executor.RunInfo(backend=executor.SLURM, submitted="now",
                            fields=[executor.FieldJob("topas_field01.txt", "7")], partition="long")
    executor._write_run_metadata(tmp_path, info)

    read = executor.read_run_metadata(tmp_path)
    assert read is not None and read.partition == "long"


def test_a_run_from_before_the_partition_was_recorded_reads_as_none(tmp_path):
    (tmp_path / "run.json").write_text(json.dumps({
        "backend": "slurm", "submitted": "now", "fields": [{"topas_file": "topas_field01.txt", "ident": "7"}]}))

    read = executor.read_run_metadata(tmp_path)
    assert read is not None and read.partition is None


# --- #175: the mask pre-pass runs one structure per TOPAS run ---------------------------------

_FAKE_TOPAS = """#!/bin/sh
echo "fake topas $1"
case "$1" in *_02.txt) exit "${FAIL_CODE:-0}" ;; esac
exit 0
"""


def _run_prepass(tmp_path, monkeypatch, count, fail_code=0, missing=(), extras=(), per_run=1):
    fake = tmp_path / "bin" / "topas"
    fake.parent.mkdir()
    fake.write_text(_FAKE_TOPAS)
    fake.chmod(0o755)
    monkeypatch.setenv("TOPAS_BIN", str(fake))
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    if count:
        field = run_dir / "topas_field01.txt"
        field.write_text("# field\n")
        structure_metrics.write_mask_prepass(field, [f"ROI {i}" for i in range(count)])
        structure_metrics.group_prepass(run_dir, per_run)
        for i in missing:
            (run_dir / structure_metrics.prepass_part_name(i, count)).unlink()
    else:
        (run_dir / "structure_mask_prepass.txt").write_text(
            'sv:Sc/PregDosMask_CTV/OnlyIncludeIfInRTStructure = 1 "CTV"\n')
    for extra in extras:
        (run_dir / extra).write_text("# unrelated input\n")
    env = {**os.environ, "FAIL_CODE": str(fail_code)}
    subprocess.run(["sh", "-c", executor.field_command("structure_mask_prepass.txt")],
                   cwd=run_dir, check=True, env=env)
    return (run_dir / "structure_mask_prepass.log").read_text(), \
        (run_dir / "structure_mask_prepass.exit_code").read_text().strip()


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell")
def test_the_prepass_runs_each_part_in_turn_into_one_log(tmp_path, monkeypatch):
    log, code = _run_prepass(tmp_path, monkeypatch, 3, extras=[
        "structure_mask_prepass_01_field01.txt", "structure_mask_prepass_04.txt"])

    assert code == "0"
    runs = [line for line in log.splitlines() if line.startswith("fake topas")]
    assert runs == [f"fake topas structure_mask_prepass_0{i}.txt" for i in (1, 2, 3)]
    assert "fake topas structure_mask_prepass.txt" not in log      # shared input never run alone


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell")
def test_the_prepass_stops_at_the_first_failing_part_with_its_code(tmp_path, monkeypatch):
    log, code = _run_prepass(tmp_path, monkeypatch, 3, fail_code=139)

    assert code == "139"
    assert "structure_mask_prepass_03.txt" not in log


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell")
@pytest.mark.parametrize("missing", [(2,), (1, 2, 3)])
def test_missing_parts_fail_instead_of_skipping_a_structure_or_running_the_shared_input(tmp_path, monkeypatch, missing):
    log, code = _run_prepass(tmp_path, monkeypatch, 3, missing=missing)

    assert code == "1"
    assert f"Missing or empty pre-pass input: structure_mask_prepass_{missing[0]:02d}.txt" in log
    assert "fake topas structure_mask_prepass.txt" not in log
    assert "fake topas structure_mask_prepass_03.txt" not in log


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell")
def test_a_prepass_made_before_the_parts_runs_as_one_input(tmp_path, monkeypatch):
    log, code = _run_prepass(tmp_path, monkeypatch, 0, extras=["structure_mask_prepass_01_field01.txt"])

    assert code == "0"
    assert "fake topas structure_mask_prepass.txt" in log
    assert "_field01.txt" not in log


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell")
def test_a_prepass_whose_log_cannot_be_opened_is_not_recorded_as_done(tmp_path, monkeypatch):
    """The shell skips the whole group then: no TOPAS ran, so no mask exists to read."""
    monkeypatch.setenv("TOPAS_BIN", "/bin/false")
    field = tmp_path / "topas_field01.txt"
    field.write_text("# field\n")
    structure_metrics.write_mask_prepass(field, ["CTV"])
    (tmp_path / "structure_mask_prepass.log").mkdir()

    subprocess.run(["sh", "-c", executor.field_command("structure_mask_prepass.txt")],
                   cwd=tmp_path, check=True, capture_output=True)

    assert (tmp_path / "structure_mask_prepass.exit_code").read_text().strip() == "1"


# ---------------------------------------------------------------------------
# Fewer threads to fit the memory (#81, #175)
# ---------------------------------------------------------------------------

#: 4 GiB shared, 1 GiB a scorer copy: at() is about 1.1 * (4 + (t + 1)) GiB.
_MEMORY = field_memory.FieldMemory(fixed=4 * field_memory.GIB, scorers=field_memory.GIB)


def test_slurm_fields_get_the_threads_and_cpus_that_fit_the_job_memory(run_dir, monkeypatch, mocker, write_config):
    (run_dir / "topas_field01.txt").write_text(DICOMEXPORT_SETUP)
    monkeypatch.setattr(executor, "_field_memory", lambda *_: _MEMORY)
    budget = _MEMORY.at(6)

    argv = _sbatch_argv_with(f'[scheduler]\ncpus_per_task = 16\nmemory = "{-(-budget // field_memory.MIB)}M"\n',
                             run_dir, monkeypatch, mocker, write_config)

    assert "--cpus-per-task=6" in argv
    assert "NumberOfThreads                     = 6\n" in (run_dir / "topas_field01.txt").read_text()
    info = executor.read_run_metadata(run_dir)
    assert len(info.notes) == 1
    assert "6 threads instead of 16" in info.notes[0] and "[scheduler] memory" in info.notes[0]


def test_without_a_job_memory_slurm_threads_are_not_estimated(run_dir, monkeypatch, mocker, write_config):
    """A site whose nodes report no memory must not send --mem (#173), and nothing else is known."""
    estimate = mocker.patch.object(executor, "_field_memory")

    argv = _sbatch_argv_with("[scheduler]\ncpus_per_task = 16\n", run_dir, monkeypatch, mocker, write_config)

    assert "--cpus-per-task=16" in argv and not any(a.startswith("--mem") for a in argv)
    estimate.assert_not_called()


def test_a_field_that_fits_nowhere_runs_on_one_thread_with_a_warning(run_dir, monkeypatch, mocker, write_config):
    monkeypatch.setattr(executor, "_field_memory", lambda *_: _MEMORY)

    argv = _sbatch_argv_with('[scheduler]\ncpus_per_task = 16\nmemory = "2G"\n',
                             run_dir, monkeypatch, mocker, write_config)

    assert "--cpus-per-task=1" in argv
    assert "may run out of memory" in executor.read_run_metadata(run_dir).notes[0]


def test_an_estimate_that_fails_never_stops_a_submission(run_dir, monkeypatch, mocker, write_config):
    def broken(*_):
        raise ValueError("no CT-number-to-material table")
    monkeypatch.setattr(executor, "_field_memory", broken)

    argv = _sbatch_argv_with('[scheduler]\ncpus_per_task = 16\nmemory = "8G"\n',
                             run_dir, monkeypatch, mocker, write_config)

    assert "--cpus-per-task=16" in argv
    assert "could not be estimated (no CT-number-to-material table)" in executor.read_run_metadata(run_dir).notes[0]


def test_the_prepass_is_never_estimated(run_dir, monkeypatch, mocker, write_config):
    (run_dir / "structure_mask_prepass.txt").write_text(DICOMEXPORT_SETUP)
    estimate = mocker.patch.object(executor, "_field_memory")

    _sbatch_argv_with('[scheduler]\nmemory = "8G"\n', run_dir, monkeypatch, mocker, write_config,
                      topas_file="structure_mask_prepass.txt")

    estimate.assert_not_called()


def test_a_local_run_is_fitted_to_the_free_memory_when_it_starts(run_dir, monkeypatch, mocker, write_config):
    """Not at submission: a queued run starts after the one before it, and only then is it
    known what is free."""
    write_config("[scheduler]\ncpus_per_task = 12\n")
    monkeypatch.setenv("PREGDOS_EXECUTOR", "local")
    (run_dir / "topas_field01.txt").write_text(DICOMEXPORT_SETUP)
    monkeypatch.setattr(executor, "_field_memory", lambda *_: _MEMORY)
    monkeypatch.setattr(executor.field_memory, "available_memory",
                        lambda: _MEMORY.at(3) + executor.LOCAL_MEMORY_RESERVE)
    mocker.patch("pregdos.executor.subprocess.Popen", return_value=mocker.Mock(pid=4242))

    executor.submit_run(run_dir, ["topas_field01.txt"])

    assert "NumberOfThreads                     = 3\n" in (run_dir / "topas_field01.txt").read_text()
    notes = executor.read_run_metadata(run_dir).notes
    assert len(notes) == 1 and "3 threads instead of 12" in notes[0] and "free on this machine" in notes[0]


def test_run_metadata_keeps_the_notes(tmp_path):
    info = executor.RunInfo(backend=executor.LOCAL, submitted="now",
                            fields=[executor.FieldJob("topas_field01.txt", "1")], notes=["fewer threads"])
    executor._write_run_metadata(tmp_path, info)

    assert executor.read_run_metadata(tmp_path).notes == ["fewer threads"]


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell")
def test_an_input_holding_several_structures_runs_once(tmp_path, monkeypatch):
    log, code = _run_prepass(tmp_path, monkeypatch, 5, per_run=2)

    assert code == "0"
    runs = [line for line in log.splitlines() if line.startswith("fake topas")]
    assert runs == [f"fake topas structure_mask_prepass_0{i}.txt" for i in (1, 2, 3)]


def test_slurm_groups_the_prepass_to_fit_the_job_memory(tmp_path, monkeypatch, mocker, write_config):
    from types import SimpleNamespace
    field = tmp_path / "topas_field01.txt"
    field.write_text('s:Ge/Patient/DicomDirectory = "../dicom"\n')
    structure_metrics.write_mask_prepass(field, ["A", "B", "C", "D", "E"])
    voxels = 10_000_000
    monkeypatch.setattr(structure_metrics, "_ct_series", lambda _d: SimpleNamespace(shape=(100, 100, 1000)))
    budget = field_memory.prepass_bytes(voxels, 2)

    argv = _sbatch_argv_with(f'[scheduler]\nmemory = "{-(-budget // field_memory.MIB)}M"\n', tmp_path,
                             monkeypatch, mocker, write_config, topas_file="structure_mask_prepass.txt")

    assert "--cpus-per-task=1" in argv
    parts = structure_metrics.prepass_parts(tmp_path)
    assert [p.read_text().count("/Quantity = ") for p in parts] == [2, 2, 1]


def test_without_a_budget_the_prepass_masks_one_structure_a_run(tmp_path, monkeypatch, mocker, write_config):
    """A run regrouped for a larger budget before goes back to one structure a run."""
    field = tmp_path / "topas_field01.txt"
    field.write_text('s:Ge/Patient/DicomDirectory = "../dicom"\n')
    structure_metrics.write_mask_prepass(field, ["A", "B", "C"])
    structure_metrics.group_prepass(tmp_path, 3)

    _sbatch_argv_with("[scheduler]\n", tmp_path, monkeypatch, mocker, write_config,
                      topas_file="structure_mask_prepass.txt")

    assert len(structure_metrics.prepass_parts(tmp_path)) == 3


def test_a_prepass_that_does_not_fit_on_one_structure_warns(tmp_path, monkeypatch, mocker, write_config):
    from types import SimpleNamespace
    field = tmp_path / "topas_field01.txt"
    field.write_text('s:Ge/Patient/DicomDirectory = "../dicom"\n')
    structure_metrics.write_mask_prepass(field, ["A", "B"])
    monkeypatch.setattr(structure_metrics, "_ct_series", lambda _d: SimpleNamespace(shape=(658, 512, 512)))

    _sbatch_argv_with('[scheduler]\nmemory = "2G"\n', tmp_path, monkeypatch, mocker, write_config,
                      topas_file="structure_mask_prepass.txt")

    notes = executor.read_run_metadata(tmp_path).notes
    assert len(notes) == 1 and "pre-pass may run out of memory" in notes[0]
    assert len(structure_metrics.prepass_parts(tmp_path)) == 2
