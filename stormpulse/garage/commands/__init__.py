"""Garage whitelisted commands, split by trust surface.

``readonly.py`` (diagnostics), ``raw.py`` (single state-changing CLI calls),
``jobs.py`` (orchestrated admin-API / S3 jobs with lazy handler thunks).
``garage_refresh`` is gone: the agent synthesizes refresh for any Integration
with ``collect_state``. ``garage_cli`` and ``params.py`` declare the CLI
prefix and shared validated params once, so a pattern cannot drift.
``test_commands.py::test_all_commands_present`` pins the full inventory.
"""

from __future__ import annotations

from stormpulse.config import CommandSpec
from stormpulse.garage.commands.jobs import build_job_specs
from stormpulse.garage.commands.raw import build_raw_specs
from stormpulse.garage.commands.readonly import build_readonly_specs
from stormpulse.garage.config import GarageConfig


def build_garage_specs(config: GarageConfig) -> dict[str, CommandSpec]:
    """Build the Garage command registry from config.

    Uses config.docker_binary, config.container_name, and config.garage_binary
    to construct the full subprocess command templates, and binds each job's
    handler thunk to ``config``.
    """
    docker = config.docker_binary
    container = config.container_name
    garage = config.garage_binary

    def garage_cli(*args: str) -> list[str]:
        """The ``docker exec <container> /garage ...`` prefix, written once.

        Subprocess specs pass only their garage subcommand and arguments;
        the docker/exec/container/binary plumbing lives here so each spec
        reads as the garage command it actually runs.
        """
        return [docker, "exec", container, garage, *args]

    specs: dict[str, CommandSpec] = {}
    for group in (
        build_readonly_specs(garage_cli),
        build_raw_specs(garage_cli),
        build_job_specs(config),
    ):
        overlap = specs.keys() & group.keys()
        if overlap:
            raise ValueError(f"duplicate garage command specs: {sorted(overlap)}")
        specs.update(group)
    return specs
