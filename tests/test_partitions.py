"""The SLURM partitions offered at submission (#146)."""

import subprocess

import pytest

from pregdos import partitions
from pregdos.partitions import Partition

# What `sinfo -h --exact -o "%P|%a|%c|%m|%l"` prints: a partition once per group of nodes that
# differ.  ("128+" is what sinfo prints without --exact; it still parses.)
SINFO = """\
debug*|up|28|64000|1-00:00:00
long|up|64|512000|7-00:00:00
long|up|128+|1024000|7-00:00:00
research|up|16|32000|infinite
broken|down|8|16000|2:00:00
"""


def test_sinfo_gives_one_partition_per_name_with_the_most_of_each():
    found = partitions.parse_sinfo(SINFO)

    assert [p.name for p in found] == ["debug", "long", "research", "broken"]
    assert found[0] == Partition("debug", default=True, up=True, cpus=28, memory_mb=64000, time_limit="1-00:00:00")
    assert found[1].cpus == 128 and found[1].memory_mb == 1024000 and not found[1].default
    assert not found[3].up


def test_a_partition_is_up_if_any_of_its_node_groups_is():
    found = partitions.parse_sinfo("mixed|down|8|1000|1:00:00\nmixed|up|8|1000|1:00:00\n")
    assert found == [Partition("mixed", default=False, up=True, cpus=8, memory_mb=1000, time_limit="1:00:00")]


def test_unreadable_lines_are_skipped():
    assert partitions.parse_sinfo("garbage\n|up|1|1|1\n\n") == []


@pytest.mark.parametrize("partition, described", [
    (Partition("long", False, True, 64, 512000, "7-00:00:00"), "64 CPUs, 500 GB, max 7-00:00:00"),
    (Partition("research", False, True, 16, 512, "infinite"), "16 CPUs, 512 MB, no time limit"),
    (Partition("broken", False, False, 0, 0, ""), "down"),
])
def test_a_partition_says_what_its_nodes_offer(partition, described):
    assert partition.describe() == described


def test_sinfo_runs_as_the_submitting_account_with_a_timeout(mocker):
    run = mocker.patch("pregdos.partitions.subprocess.run",
                       return_value=subprocess.CompletedProcess([], 0, SINFO, ""))
    mocker.patch("pregdos.partitions.executor.as_submit_user", side_effect=lambda argv: ["runuser", *argv])

    found = partitions.list_partitions()

    assert found is not None and len(found) == 4
    argv = run.call_args.args[0]
    assert argv[:2] == ["runuser", "sinfo"] and "%P|%a|%c|%m|%l" in argv
    # Without --exact, nodes that differ are grouped as their minimum plus "+".
    assert "--exact" in argv
    assert run.call_args.kwargs["timeout"] == partitions.SINFO_TIMEOUT


@pytest.mark.parametrize("failure", [
    FileNotFoundError("sinfo"),
    subprocess.TimeoutExpired("sinfo", 5),
    subprocess.CompletedProcess([], 1, "", "slurm_load_partitions: Unable to contact slurm controller"),
    subprocess.CompletedProcess([], 0, "", ""),
])
def test_any_failure_of_sinfo_reads_as_no_list(mocker, failure):
    if isinstance(failure, BaseException):
        mocker.patch("pregdos.partitions.subprocess.run", side_effect=failure)
    else:
        mocker.patch("pregdos.partitions.subprocess.run", return_value=failure)

    assert partitions.list_partitions() is None


def test_everything_is_offered_without_an_allowlist():
    found = partitions.parse_sinfo(SINFO)
    assert partitions.offered(found) == found


def test_the_allowlist_narrows_what_is_offered(write_config):
    write_config('[scheduler]\npartitions = ["long", "debug"]\n')
    assert [p.name for p in partitions.offered(partitions.parse_sinfo(SINFO))] == ["debug", "long"]


def test_a_partition_not_on_offer_or_down_is_refused(write_config):
    write_config('[scheduler]\npartitions = ["long", "broken"]\n')
    found = partitions.parse_sinfo(SINFO)

    assert partitions.refusal("long", found) is None
    assert "not one this site offers" in (partitions.refusal("research", found) or "")
    assert "is down" in (partitions.refusal("broken", found) or "")
    # SLURM's default (debug) is not on the allowlist, so it cannot be chosen as "default" either.
    assert "default partition is not one this site offers" in (partitions.refusal("", found) or "")


def test_slurms_default_is_fine_without_an_allowlist():
    assert partitions.refusal("", partitions.parse_sinfo(SINFO)) is None


def test_slurms_default_is_refused_when_it_is_down():
    found = partitions.parse_sinfo("clinical*|down|64|131072|7-00:00:00\nlong|up|64|512000|7-00:00:00\n")
    assert "default partition 'clinical' is down" in (partitions.refusal("", found) or "")


def test_nothing_is_refused_without_a_list():
    """sbatch decides then, and says why."""
    assert partitions.refusal("anything", None) is None
