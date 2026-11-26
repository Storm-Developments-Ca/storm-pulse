"""Install-time hook: ship the agent sealed by default.

Imported for its registration side effect, so the orchestrator never imports
this Feature. A new agent lands sealed with ``run_verify_block`` closed until
an explicit ``stormpulse signoff unseal`` (CORE-004).
"""

from __future__ import annotations

import logging
from pathlib import Path

from stormpulse.config import load_config
from stormpulse.init.registry import register_init_step
from stormpulse.signoff import SignoffState, state_dir_from_db_path

logger = logging.getLogger(__name__)


def signoff_init_step(config_path: Path) -> None:
    """Ship the agent sealed: create the seal flag before first run."""
    config = load_config(config_path)
    state_dir = state_dir_from_db_path(config.storage.db_path)
    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    SignoffState(state_dir).seal()
    logger.info("Sealed agent at install time: %s", state_dir)


register_init_step(signoff_init_step)
