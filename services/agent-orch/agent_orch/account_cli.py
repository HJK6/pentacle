"""Account controls using the existing authenticated daemon transport."""
import asyncio
import json
import uuid


def register(subparsers):
    parser = subparsers.add_parser("account", help="daemon-owned provider account controls")
    parser.add_argument("action", choices=("default", "status", "relogin", "upgrade", "repin", "pin-status", "pin-set", "pool-control-set", "close-seats", "seat-override-set", "probe", "revalidate-health", "report-failure", "observe-failure"))
    parser.add_argument("--provider", choices=("codex", "claude"))
    parser.add_argument("--account")
    parser.add_argument("default_action", nargs="?", choices=("set",))
    parser.add_argument("--host")
    parser.add_argument("--reason")
    parser.add_argument("--kind", choices=("auth", "quota", "capacity", "network", "permission"))
    parser.add_argument("--login-generation")
    parser.add_argument("--operation-id")
    parser.add_argument("--new-generation")
    parser.add_argument("--expected-version")
    parser.add_argument("--expected-executable-sha256")
    parser.add_argument("--expected-revision", type=int)
    parser.add_argument("--pool-id")
    parser.add_argument("--keep", action="append", help="Open stream to keep during close-seats (repeatable)")
    parser.add_argument("--dry-run", action="store_true", help="Preview close-seats without closing a seat")
    parser.add_argument("--blocked", choices=("true","false"))
    parser.add_argument("--stop-pct", help="finite ceiling 0..100, or none")
    parser.add_argument("--window", help="exact observed window key, or none")
    parser.add_argument("--authority-ref")
    parser.add_argument("--supersedes-authority-ref")
    parser.add_argument("--stream")
    parser.add_argument("--expected-generation")
    parser.add_argument("--enabled", choices=("true","false"))
    parser.add_argument("--pin-file", help="reviewed exact pair JSON snapshot")
    parser.add_argument("--target-pin-file", help="immutable revision-one target for a pre-enforcement repin")
    parser.add_argument("--initial-parked-cells-file", help="explicit initial-only cell decisions JSON array")
    parser.add_argument("--expected-readiness-digest")
    parser.add_argument("--expected-pin-revision", type=int)
    parser.add_argument("--expected-pin-digest")
    parser.add_argument("--reconcile-of")
    parser.add_argument("--expected-origin-digest")
    parser.add_argument("--supersede-repin")
    parser.add_argument("--recover-receipt")
    parser.add_argument("--expected-raw-digest")
    parser.add_argument("--expected-high-water-revision", type=int)
    parser.add_argument("--local-admin-token-file", help="private local-admin credential file; pin actions only")
    parser.add_argument("--from", dest="from_stream_id")
    parser.add_argument("--timeout", type=float, default=None,
                        help="RPC deadline seconds (relogin/repin: 415; pin-set/pin-status with --pin-file: 330; "
                             "probe/revalidate-health/upgrade: 210; other actions: 30)")
    parser.set_defaults(func=execute)


async def _pool_action(rpc, config, payload, timeout):
    if alias := payload.get("account"):
        provider = payload["provider"]
        status = await rpc(config, {
            "type": "account", "action": "status", "provider": provider, "account": alias,
            "from_stream_id": payload["from_stream_id"],
            "request_id": payload["request_id"] + "-resolve",
        }, timeout=timeout)
        if status.get("type") != "account.ok":
            return status
        pools = {row["pool_id"] for row in status.get("accounts", [])
                 if row.get("provider") == provider and row.get("alias") == alias
                 and isinstance(row.get("pool_id"), str) and row["pool_id"]}
        if len(pools) != 1:
            return {"type": "account.error", "error_code": "account_pool_alias_ambiguous" if pools else "account_pool_unknown"}
        payload = {key: value for key, value in payload.items() if key != "account"}
        payload["pool_id"] = next(iter(pools))
    return await rpc(config, payload, timeout=timeout)


def execute(args):
    from .config import load_config
    from .stream_id import discover_leader_stream_id_short
    from .wsclient import account_once
    from .cli import _print_response, _direct_rpc_transport_error
    if args.action == "upgrade":
        import re
        if (not args.host or args.provider != "codex"
                or not all((args.account, args.login_generation, args.new_generation, args.operation_id, args.expected_version, args.reason))
                or args.login_generation == "active" or args.new_generation in {"active", args.login_generation}
                or not re.fullmatch(r"[a-f0-9]{64}", args.expected_executable_sha256 or "")):
            _print_response({"type": "account.error", "error_code": "account_request_invalid"}); return 2
    if args.action == "revalidate-health" and (
            type(args.expected_revision) is not int or args.expected_revision < 0
            or not all((args.host, args.provider, args.account, args.operation_id, args.reason, args.login_generation))
            or args.login_generation == "active"):
        _print_response({"type": "account.error", "error_code": "account_request_invalid"}); return 2
    config = load_config()
    admin_recovery=bool(getattr(args,"local_admin_token_file",None)) and args.action in {"pin-set","pin-status"}
    actor = None if admin_recovery else args.from_stream_id or discover_leader_stream_id_short(config)
    payload = {"type": "account", "action": "default-set" if args.action == "default" else args.action, "from_stream_id": actor,
               "request_id": "account-" + uuid.uuid4().hex}
    for field in ("provider", "account", "host", "reason", "kind", "login_generation", "operation_id", "expected_revision",
                  "new_generation", "expected_version", "expected_executable_sha256", "expected_pin_revision",
                  "expected_pin_digest", "reconcile_of", "expected_origin_digest", "supersede_repin", "recover_receipt", "expected_raw_digest", "expected_high_water_revision","expected_readiness_digest"):
        value = getattr(args, field, None)
        if value is not None: payload[field] = value
    for field in ("pool_id","authority_ref","supersedes_authority_ref","stream","expected_generation"):
        value=getattr(args,field,None)
        if value is not None: payload[field]=value
    try:
        if args.action in {"pool-control-set", "close-seats"}:
            if not args.provider or bool(args.pool_id) == bool(args.account):
                raise ValueError()
        if args.action == "close-seats":
            if not args.reason or not args.reason.strip():
                raise ValueError()
            payload.update(keep=args.keep or [], dry_run=args.dry_run)
        elif args.keep or args.dry_run:
            raise ValueError()
        if args.action=="pool-control-set":
            if args.blocked is None or args.stop_pct is None or args.window is None: raise ValueError()
            payload.update(blocked=args.blocked=="true",stop_pct=None if args.stop_pct=="none" else float(args.stop_pct),
                           window=None if args.window=="none" else args.window)
            import math
            if payload["stop_pct"] is not None and (not math.isfinite(payload["stop_pct"]) or not 0<=payload["stop_pct"]<=100): raise ValueError()
        if args.action=="seat-override-set":
            if args.enabled is None: raise ValueError()
            payload["enabled"]=args.enabled=="true"
        if args.action in {"pool-control-set","seat-override-set"} and (
                args.expected_revision is None or args.expected_revision<0 or not all((args.operation_id,args.reason,args.authority_ref))):
            raise ValueError()
    except ValueError:
        _print_response({"type":"account.error","error_code":"account_request_invalid"}); return 2
    try:
        from pathlib import Path
        def unique(pairs):
            result={}
            for key,value in pairs:
                if key in result: raise ValueError()
                result[key]=value
            return result
        input_option = None
        if getattr(args,"pin_file",None):
            if args.action not in {"pin-set","pin-status"}: raise ValueError()
            input_option = "--pin-file"
            payload["pin"]=json.loads(Path(args.pin_file).read_text(),object_pairs_hook=unique)
            input_option = None
        if getattr(args,"target_pin_file",None):
            input_option = None
            if args.action!="repin" or args.expected_pin_revision!=0:raise ValueError()
            input_option = "--target-pin-file"
            payload["target_pin"]=json.loads(Path(args.target_pin_file).read_text(),object_pairs_hook=unique)
            input_option = None
        if getattr(args,"initial_parked_cells_file",None):
            input_option = None
            if args.action not in {"pin-set","pin-status"}:raise ValueError()
            input_option = "--initial-parked-cells-file"
            payload["initial_parked_cells"]=json.loads(Path(args.initial_parked_cells_file).read_text(),object_pairs_hook=unique)
            if not isinstance(payload["initial_parked_cells"],list):raise ValueError()
            input_option = None
        if getattr(args,"local_admin_token_file",None):
            input_option = None
            if args.action not in {"pin-set","pin-status"}: raise ValueError()
            input_option = "--local-admin-token-file"
            import os,stat
            path=Path(args.local_admin_token_file)
            info=path.lstat()
            if (path.resolve()!=path.absolute() or not stat.S_ISREG(info.st_mode) or info.st_uid!=os.getuid()
                    or stat.S_IMODE(info.st_mode)!=0o600 or info.st_nlink!=1): raise ValueError()
            payload["local_admin_token"]=path.read_text().strip()
            input_option = None
    except (ValueError,OSError):
        response={"type":"account.error","error_code":"account_request_invalid"}
        if input_option is not None: response["option"]=input_option
        _print_response(response); return 2
    if (args.action == "default") != (args.default_action == "set"):
        _print_response({"type": "account.error", "error_code": "account_action_invalid"}); return 2
    if args.action not in {"status","pin-status","pin-set","pool-control-set","seat-override-set","close-seats"}:
        payload.setdefault("login_generation", "active")
    try:
        timeout = args.timeout if args.timeout is not None else (415 if args.action in {"repin","relogin"} else 330 if
            args.action in {"pin-set","pin-status"} and "pin" in payload else 210 if args.action in {"probe", "revalidate-health", "upgrade"} else 30)
        if args.action in {"pool-control-set", "close-seats"}:
            reply = asyncio.run(_pool_action(account_once, config, payload, timeout))
        else:
            reply = asyncio.run(account_once(config, payload, timeout=timeout))
    except Exception as exc:
        reply, code, _ = _direct_rpc_transport_error("account", payload["request_id"], exc)
        _print_response(reply); return code
    _print_response(reply)
    return 0 if reply.get("type") == "account.ok" and not reply.get("failed") else 1


def usage_status(request_id, *, host=None):
    from .config import load_config
    from .stream_id import discover_leader_stream_id_short
    from .wsclient import account_once
    config = load_config()
    payload = {"type": "account", "action": "status", "from_stream_id": discover_leader_stream_id_short(config),
               "request_id": request_id}
    if host is not None:
        payload["host"] = host
    return asyncio.run(account_once(config, payload, timeout=30))


def usage(args):
    from .cli import _print_response, _direct_rpc_transport_error
    request_id = "account-usage-" + uuid.uuid4().hex
    try: reply = usage_status(request_id)
    except Exception as exc:
        reply, code, _ = _direct_rpc_transport_error("account", request_id, exc)
        _print_response(reply); return code
    if reply.get("type") != "account.ok": _print_response(reply); return 1
    accounts = [row for row in reply.get("accounts", []) if row.get("alias") == args.account
                and (not args.host or row.get("host") == args.host)]
    pools = {(row["provider"], row["pool_id"]) for row in accounts}
    result = {"enabled": reply.get("enabled") is True, "accounts": accounts,
              "quota_pools": [row for row in reply.get("quota_pools", []) if (row["provider"], row["pool_id"]) in pools]}
    if args.json:
        print(json.dumps(result, separators=(",", ":")))
    else:
        print("PROVIDER ACCOUNT HOST GENERATION POOL HEALTH")
        for row in accounts:
            print(" ".join(str(row.get(key) or "unknown") for key in ("provider", "alias", "host", "generation", "pool_id", "health")))
        for pool in result["quota_pools"]:
            print(f'{pool["provider"]} {pool["pool_id"]}: ' + ("fresh" if pool["fresh"] else "unknown/stale") +
                  f' (age_seconds={pool.get("age_seconds")})')
            if "cap" in pool:
                print("  cap="+json.dumps(pool["cap"],separators=(",",":"))+" eligibility="+
                      json.dumps(pool.get("eligibility"),separators=(",",":")))
    return 0
