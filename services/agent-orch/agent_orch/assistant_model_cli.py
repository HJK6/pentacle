"""`agent-orch assistant model`: show the model of the assistant, or change it and wait for the outcome."""
from __future__ import annotations

import asyncio
import sys
import time

NOTHING = "Nothing was changed."
NAMES = "The command agent-orch models lists the names."
REFUSALS = {
    "assistant_model_invalid": f"Name the model as provider/model/effort. {NAMES}",
    "assistant_model_unauthorized": "Only the owner or the assistant itself can change the model. Run this with your operator login.",
    "assistant_model_unavailable": "The assistant is not running, so it cannot hand over.",
    "assistant_model_changing": "The model is already changing to another one. Wait for it to finish.",
    "assistant_model_busy": "The assistant was still working after ten minutes. Try again later.",
    "assistant_model_failed": "The change failed inside the service. Its log has the reason.",
    "assistant_instructions_unavailable": "The instructions file that the setup named cannot be read or is empty. "
                                          "Put it back, then run this again.",
    "spawn_provider_unavailable": f"Pentacle does not know this provider. {NAMES}",
    "spawn_model_unsupported": f"Pentacle does not know this model. {NAMES}",
    "spawn_model_retired": f"This model is no longer available. {NAMES}",
    "spawn_effort_unsupported": f"This model does not have this effort. {NAMES}",
    "spawn_pair_unsupported": f"This model does not have this effort. {NAMES}",
}
UNSURE = {"assistant_model_unconfirmed"}


def _name(shown):
    return "/".join(str(shown[key]) for key in ("provider", "model", "effort"))


def _refused(code, target):
    if code in UNSURE:
        print("Whether the new assistant started is not confirmed. New messages go to the present one. "
              "Look at agent-orch list before you try again.", file=sys.stderr)
    else:
        words = REFUSALS.get(code) or (
            f"The assistant could not start ({code}). Check that {target.split('/')[0]} starts and is signed in: run it in a "
            "terminal on the computer of the assistant and answer what it asks.")
        print(f"{words} {NOTHING}", file=sys.stderr)
    return 1


def run(args, *, load_config, assistant_once, sleep=time.sleep):
    """The change itself runs in the service. A lost connection does not stop it, and the same command joins it."""
    def ask(**choice):
        return asyncio.run(assistant_once(load_config(), {"type": "assistant.model", **choice}, timeout=args.timeout))

    target = args.choice
    if parts := getattr(args, "model_parts", None):
        if len(parts) != 2 or any("/" in part for part in (target, *parts)):
            return _refused("assistant_model_invalid", target)
        target = "/".join((target, *parts))
    reply = ask(**({"choice": target} if target else {}))
    if reply.get("type") != "assistant.model.ok":
        code = str(reply.get("error_code") or "unknown")
        if code in UNSURE and reply.get("phase") == "not_started":
            print("The service is starting or stopping. Try again later.", file=sys.stderr)
            return 1
        return _refused(code, target or "the provider")
    change = reply.get("change")
    if not target:
        print(_name(reply))
        if change and change["state"] in ("waiting", "starting"):
            print(f"Changing to {_name(change['target'])}.", file=sys.stderr)
        return 0
    if not change:
        print(f"The assistant already runs {_name(reply)}.")
        return 0
    wanted, said = _name(change["target"]), None
    if reply.get("own"):  # The change waits for the end of this very turn.
        print(f"Your successor starts on {wanted} when this turn ends. Tell the operator so and end your turn. "
              "Open messages and new ones go to it. If it cannot start, you stay.")
        return 0
    while change and change["state"] in ("waiting", "starting"):
        if change["state"] != said:
            said = change["state"]
            print("Waiting until the assistant has finished its answer." if said == "waiting"
                  else f"Starting {wanted}. This can take some minutes. New messages wait.", file=sys.stderr)
        sleep(2)
        reply = ask()
        if reply.get("type") != "assistant.model.ok":
            print("The service did not say how the change ended. Run agent-orch assistant model to see the present model.",
                  file=sys.stderr)
            return 1
        change = reply.get("change")
    if _name(reply) != wanted or (change or {}).get("state") == "failed":
        return _refused(str((change or {}).get("error") or "assistant_model_failed"), wanted)
    print(f"The assistant now runs {wanted}.")
    if change and change.get("instructions") is False:
        print("No saved setup was found in its folder, so it got the handover without setup instructions.", file=sys.stderr)
    if change and change.get("left_open"):
        print(f"The earlier agent {change['left_open']} could not be closed. Close it yourself.", file=sys.stderr)
    return 0
