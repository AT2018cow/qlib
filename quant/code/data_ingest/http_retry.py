"""HTTP retry hints for the public market-data adapters."""

from datetime import timezone
from email.utils import parsedate_to_datetime
import math
import time


def retry_after_seconds(value, *, now=None):
    """Return the server's requested wait; callers may decline, but never shorten it."""
    if not value:
        return None
    text = str(value).strip()
    try:
        seconds = float(text)
    except ValueError:
        try:
            parsed = parsedate_to_datetime(text)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            seconds = parsed.timestamp() - (time.time() if now is None else now)
        except (TypeError, ValueError, OverflowError, OSError):
            return None
    return max(0.0, seconds) if math.isfinite(seconds) else None


def permanent_client_error(status):
    return status is not None and 400 <= status < 500 and status not in (408, 429)
