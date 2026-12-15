"""Both ticket doors share the same post-commit refresh policy."""
import logging
from typing import Callable, Optional

from stompy_ticketing.log_fields import fields_message

logger = logging.getLogger(__name__)


def refresh_ticket_cache(callback: Optional[Callable], project: str, *, door: str) -> None:
    if callback is None:
        return
    try:
        callback(project)
    except Exception as exc:
        # The write is durable. Record the failure without exposing the exception text.
        fields = {"project": project, "door": door, "error_type": type(exc).__name__}
        logger.warning(*fields_message("ticket_cache_invalidation_failed", fields), extra=fields)
