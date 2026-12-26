"""One-step fleet provider CLI upgrades over the existing `account` RPC."""
import asyncio
import json
import uuid

FAILED_STATES = {"rolled_back", "failed_before_mutation", "drain_required", "parked", "abandoned"}


def register(subparsers):
    parser = subparsers.add_parser("provider", help="upgrade the fleet Claude or Codex CLI in one step")
    actions = parser.add_subparsers(dest="provider_action", required=True)
    upgrade = actions.add_parser("upgrade", help="stage, roll cell by cell with a canary, then promote")
    upgrade.add_argument("provider", choices=("claude", "codex"))
    upgrade.add_argument("version")
    upgrade.add_argument("--allow-waiting", action="store_true", help="let occupied cells wait for their home to empty")
    upgrade.add_argument("--canary-only", action="store_true", help="rehearse: roll one cell, then stop")
    upgrade.add_argument("--canary-cell", metavar="HOST:ACCOUNT",
                         help="restrict --canary-only to this host and account")
    upgrade.add_argument("--canary-model", help="explicit canary model id")
    status = actions.add_parser("status", help="every upgrade operation, its cells and one next action")
    status.add_argument("--json", action="store_true")
    cancel = actions.add_parser("cancel", help="roll every cell this operation rolled back to the previous release")
    cancel.add_argument("provider", choices=("claude", "codex"))
    abandon = actions.add_parser("abandon", help="end a parked operation without touching more cells")
    abandon.add_argument("provider", choices=("claude", "codex"))
    abandon.add_argument("--ack", required=True, help="why the operation is abandoned")
    for sub in (upgrade, cancel, abandon):
        sub.add_argument("--json", action="store_true")
    for sub in (upgrade, status, cancel, abandon):
        sub.add_argument("--from", dest="from_stream_id")
        sub.add_argument("--timeout", type=float, default=60)
        sub.set_defaults(func=execute)


def payload(args, actor):
    action = "provider-" + args.provider_action
    value = {"type": "account", "action": action, "from_stream_id": actor, "request_id": "provider-" + uuid.uuid4().hex}
    if args.provider_action != "status":
        value["provider"] = args.provider
    if args.provider_action == "upgrade":
        value["version"] = args.version
        if args.allow_waiting: value["allow_waiting"] = True
        if args.canary_only: value["canary_only"] = True
        if args.canary_cell is not None: value["canary_cell"] = args.canary_cell
        if args.canary_model: value["canary_model"] = args.canary_model
    if args.provider_action == "abandon":
        value["ack"] = args.ack
    return value


def exit_code(reply):
    if reply.get("type") != "account.ok":
        return 1
    operations = reply.get("operations") if "operations" in reply else [reply.get("operation") or {}]
    return 1 if any((op or {}).get("state") in FAILED_STATES for op in operations) else 0


def render(reply):
    """Human status: one line per operation and cell, the seats that keep a cell waiting, one next action."""
    if reply.get("type") != "account.ok":
        return [f"error: {reply.get('error_code') or reply.get('error')}"]
    operations = reply.get("operations") if "operations" in reply else [reply.get("operation") or {}]
    if not operations:
        return ["no upgrade operations"]
    lines = []
    for op in operations:
        title = f"{op.get('provider')} {op.get('version')}: {op.get('state')}"
        if op.get("operation_id"): title += f" ({op['operation_id']})"
        if op.get("park_reason"): title += f" parked: {op['park_reason']}"
        if op.get("reason"): title += f" reason: {op['reason']}"
        lines.append(title)
        if op.get("seats"):
            for cell, seats in sorted(op["seats"].items()):
                lines.append(f"  {cell} open seats: {', '.join(seats)}")
        for key, cell in sorted((op.get("cells") or {}).items()):
            line = f"  {key} {cell.get('state')}"
            if cell.get("reason"): line += f" ({cell['reason']})"
            if cell.get("seats"): line += f" waiting on {', '.join(cell['seats'])}"
            outcome = cell.get("last_outcome") or {}
            if outcome.get("code"): line += f" last host outcome {outcome['code']}"
            if outcome.get("unexpected_keys"): line += f" unexpected identity keys {', '.join(outcome['unexpected_keys'])}"
            lines.append(line)
        detail = op.get("park_detail") or {}
        for row in detail.get("unmanaged") or []:
            lines.append(f"  unmanaged provider process pid {row.get('pid')} at {row.get('path')}")
        if detail.get("unexpected_keys"):
            lines.append(f"  unexpected identity keys: {', '.join(detail['unexpected_keys'])}")
        if op.get("next_action"): lines.append(f"  next: {op['next_action']}")
    return lines


def execute(args):
    from .config import load_config
    from .stream_id import discover_leader_stream_id_short
    from .wsclient import account_once
    from .cli import _print_response, _direct_rpc_transport_error
    config = load_config()
    request = payload(args, args.from_stream_id or discover_leader_stream_id_short(config))
    try:
        reply = asyncio.run(account_once(config, request, timeout=args.timeout))
    except Exception as exc:
        reply, code, _ = _direct_rpc_transport_error("account", request["request_id"], exc)
        _print_response(reply)
        return code
    if getattr(args, "json", False):
        print(json.dumps(reply, sort_keys=True))
    elif reply.get("type") != "account.ok":
        _print_response(reply)
    else:
        print("\n".join(render(reply)))
    return exit_code(reply)
