"""Garage node discovery - checks if this agent manages a Garage node."""

from __future__ import annotations

import logging

from stormpulse.garage.config import GarageConfig
from stormpulse.garage.state import GarageState, collect_garage_state

logger = logging.getLogger(__name__)


def discover_garage(config: GarageConfig | None) -> GarageState | None:
    """Detect a Garage node and return its initial state for the register payload.

    None when there is no enabled ``[garage]`` section, ``config_path`` is
    missing, or ``garage status`` fails or returns no nodes.
    """
    if config is None:
        return None

    if not config.enabled:
        logger.debug("Garage integration disabled in config")
        return None

    if not config.config_path.is_file():
        logger.warning(
            "Garage config_path does not exist: %s",
            config.config_path,
        )
        return None

    logger.info("Garage node detected, collecting initial state")
    return collect_garage_state(config)
