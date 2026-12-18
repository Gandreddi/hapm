"""Small facade over the message broker."""

import logging
from typing import Any

log = logging.getLogger(__name__)


def publish(topic: str, payload: dict[str, Any]) -> None:
    """Send one event."""
    log.info("event %s with %d fields", topic, len(payload))
