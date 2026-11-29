"""The SLURM partitions a run can be submitted to (#146).

The choice is made at submission -- on the page after conversion, and for "Submit run" and
Rerun on the run's page -- not on the setup page.  ``sinfo`` lists the partitions, as the
account that submits (:func:`pregdos.executor.as_submit_user`): a partition's ``AllowGroups``
can hide it from one account and show it to another.

Every failure falls back to how PregDos submitted before: ``sinfo`` missing, slow or failing
gives None, and the page then offers no choice.  ``[scheduler] partitions`` narrows the list
to what the site wants offered, e.g. to keep research queues out.

Whether a partition's nodes have the CPUs a field asks for is not checked here; SLURM refuses
such a job at submission, and says why.
"""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from typing import List, Optional

from . import config, executor

#: Seconds to wait for ``sinfo``.  The page is rendered while it runs.
SINFO_TIMEOUT = 5

#: Partition, availability, CPUs per node, memory per node (MB), time limit.
_SINFO_FORMAT = "%P|%a|%c|%m|%l"

#: ``--exact``: without it, ``sinfo`` groups nodes that differ and prints the *least* CPUs and
#: memory among them followed by ``+``, which would hide a partition's larger nodes.
_SINFO_ARGV = ["sinfo", "-h", "--exact", "-o", _SINFO_FORMAT]


@dataclass(frozen=True)
class Partition:
    name: str
    default: bool
    """SLURM's default partition, marked ``*`` by ``sinfo``."""
    up: bool
    cpus: int
    """The most CPUs per node, 0 if unknown."""
    memory_mb: int
    """The most memory per node in MB, 0 if unknown."""
    time_limit: str

    def describe(self) -> str:
        """``64 CPUs, 512 GB, 7-00:00:00``: what the dropdown shows after the name."""
        parts = []
        if self.cpus:
            parts.append(f"{self.cpus} CPUs")
        if self.memory_mb:
            parts.append(f"{self.memory_mb / 1024:.0f} GB" if self.memory_mb >= 1024 else f"{self.memory_mb} MB")
        if self.time_limit:
            parts.append("no time limit" if self.time_limit == "infinite" else f"max {self.time_limit}")
        if not self.up:
            parts.append("down")
        return ", ".join(parts)


def _leading_int(text: str) -> int:
    """``64`` from ``64`` or ``64+``; 0 for anything else."""
    m = re.match(r"\s*(\d+)", text)
    return int(m.group(1)) if m else 0


def parse_sinfo(text: str) -> List[Partition]:
    """``sinfo -h --exact -o "%P|%a|%c|%m|%l"`` as one :class:`Partition` per name, in order.

    ``sinfo`` prints a partition once per group of nodes that differ, so one partition can take
    several lines: it is up if any line says so, and has the most CPUs and memory of any.
    """
    found: dict[str, Partition] = {}
    for line in text.splitlines():
        fields = line.strip().split("|")
        if len(fields) != 5 or not fields[0]:
            continue
        raw_name, availability, cpus, memory, time_limit = (f.strip() for f in fields)
        name = raw_name.rstrip("*")
        if not name:
            continue
        line_partition = Partition(name=name, default=raw_name.endswith("*"), up=availability == "up",
                                   cpus=_leading_int(cpus), memory_mb=_leading_int(memory),
                                   time_limit=time_limit)
        if (seen := found.get(name)) is None:
            found[name] = line_partition
        else:
            found[name] = Partition(name=name, default=seen.default or line_partition.default,
                                    up=seen.up or line_partition.up,
                                    cpus=max(seen.cpus, line_partition.cpus),
                                    memory_mb=max(seen.memory_mb, line_partition.memory_mb),
                                    time_limit=seen.time_limit or line_partition.time_limit)
    return list(found.values())


def list_partitions() -> Optional[List[Partition]]:
    """Every partition ``sinfo`` shows the submitting account, or None if it cannot be read."""
    argv = executor.as_submit_user(list(_SINFO_ARGV))
    try:
        result = subprocess.run(argv, capture_output=True, text=True, timeout=SINFO_TIMEOUT)
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    partitions = parse_sinfo(result.stdout)
    return partitions or None


def offered(partitions: List[Partition]) -> List[Partition]:
    """The partitions to offer: all of them, or those ``[scheduler] partitions`` names."""
    allow = config.load().scheduler.partitions
    return [p for p in partitions if not allow or p.name in allow]


def default_partition(partitions: List[Partition]) -> Optional[Partition]:
    """SLURM's default partition, when ``sinfo`` marks one."""
    return next((p for p in partitions if p.default), None)


def refusal(name: str, partitions: Optional[List[Partition]]) -> Optional[str]:
    """Why ``name`` (``""`` for SLURM's default) cannot be submitted to, or None.

    With no list to check against, nothing is refused here: ``sbatch`` decides, and says why.
    """
    if partitions is None:
        return None
    choices = offered(partitions)
    if name == "":
        default = default_partition(partitions)
        if config.load().scheduler.partitions and (default is None or default not in choices):
            return "SLURM's default partition is not one this site offers. Choose a partition."
        if default is not None and not default.up:
            return f"SLURM's default partition {default.name!r} is down. Choose a partition."
        return None
    chosen = next((p for p in choices if p.name == name), None)
    if chosen is None:
        return f"partition {name!r} is not one this site offers."
    if not chosen.up:
        return f"partition {name!r} is down."
    return None
