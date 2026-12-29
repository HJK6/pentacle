"""Binding fields in retained lane events."""


def lead_bindings(operation, payload):
    """Return raw incoming and outgoing values for each reader to validate."""
    if operation == "lead_handoff" and ("to" in payload or "from" in payload):
        return payload.get("to"), payload.get("from")
    return payload.get("lead"), payload.get("prior_lead")
