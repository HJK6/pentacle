"""Step an outbound queue's clock so its next drain runs the error-alert pass."""

import math

from outbound_notices import ERROR_ALERT_RECONCILE_INTERVAL_S


def advance_error_alert_clock(queue) -> None:
    # A whole-second base keeps each step exact: near a power of two,
    # uptime + interval can round down and leave the gate one ulp short.
    now = math.ceil(queue.monotonic()) + ERROR_ALERT_RECONCILE_INTERVAL_S
    queue.monotonic = lambda: now
