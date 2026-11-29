"""Step an outbound queue's clock so its next drain runs the error-alert pass."""

from outbound_notices import ERROR_ALERT_RECONCILE_INTERVAL_S


def advance_error_alert_clock(queue) -> None:
    now = queue.monotonic() + ERROR_ALERT_RECONCILE_INTERVAL_S
    queue.monotonic = lambda: now
