#!/usr/bin/env python3
"""Enroll an existing primary assistant in protected Home using a registered desktop credential."""
import argparse
from pathlib import Path
import sys
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
VERB = "thread_ledger.home.enroll"
REFUSALS = {
    "assistant_home_review_required": "Review Home history and its census before choosing a Home thread.",
    "assistant_home_saved_choice": "Home routing is off or a saved choice prevents enrollment. Review the Home settings.",
    "assistant_home_binding_changed": "The primary assistant changed or is unavailable. Check its binding.",
    "unsupported_in_v2": "Update the daemon before enrolling Home.",
}


def enroll(url, credential):
    endpoint = urlsplit(url)
    if (endpoint.scheme not in ("ws", "wss") or not endpoint.hostname or endpoint.username is not None
            or endpoint.password is not None or endpoint.query or endpoint.fragment):
        raise ValueError("Supply the daemon URL without credentials or a query.")
    credential = credential.expanduser().resolve(strict=True)
    if not credential.is_file() or credential.stat().st_mode & 0o077:
        raise ValueError("The operator credential must be an owner-only file.")
    from tools.live_window import authenticated_operator_connection
    with authenticated_operator_connection(url, credential, 30, snapshot=False) as operator:
        binding = operator.rpc({"type": "assistant.binding"})
        if binding.get("type") != "assistant.binding.ok" or not binding.get("generation"):
            raise ValueError("Check the registered operator credential and primary assistant binding.")
        expected = {key: binding[key] for key in ("stream_id", "generation", "revision")}
        answer = operator.rpc({"type": VERB, "expected_binding": expected})
    if answer.get("type") != VERB + ".ok" or answer.get("status") not in ("enabled", "already_enabled"):
        raise ValueError(REFUSALS.get(answer.get("error_code"), "Enrollment refused. Check operator access."))
    return answer["status"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", required=True)
    parser.add_argument("--credential-file", type=Path, required=True)
    args = parser.parse_args()
    sys.path[:0] = [str(ROOT / "services/chat-stream-v2"), str(ROOT / "services")]
    try:
        status = enroll(args.url, args.credential_file)
    except ValueError as exc:
        print(str(exc) if str(exc) in REFUSALS.values() else
              "Check the URL, owner-only credential and primary assistant.", file=sys.stderr)
        return 1
    except Exception:
        # A connection may fail after commit. Never print credential or transport data.
        print("Enrollment was not confirmed. Check the daemon and retry the same command.", file=sys.stderr)
        return 1
    print("Home is already protected." if status == "already_enabled" else "Protected Home is enabled.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
