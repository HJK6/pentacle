"""Helper staging, code identity, and artifact proof for releases."""
from __future__ import annotations

import ast
from contextlib import closing
import importlib.util
import json
from pathlib import Path
import re
import shlex
import sqlite3
import subprocess
import sys
import time

from deploy.coordinated import Invalid, canonical, digest
import qualification_admission
from provider_cli_artifact import code_identity, validate_proof
from provider_accounts import AccountError, Binding
from account_store import AccountStore
from account_repin_state import causes, generation_intents
from provider_cli_maintenance import PREFIX as MAINTENANCE_PREFIX, status as maintenance_status
from provider_cli_pin import check as check_pin, current as current_pin
import provider_cli_upgrade


SERVICE = "services/chat-stream-v2"
HELPER = SERVICE + "/provider_account_host.py"
# Three times the observed registry-lock hold maximum fits within this budget.
# Shared by all helper proofs in one controller invocation; never reset per cell.
HELPER_BUSY_DEADLINE_SECONDS = 15.0
HELPER_BUSY_BACKOFF_SECONDS = 0.25


def helper_release_root(script):
    script = Path(script)
    if not script.is_absolute() or not str(script).endswith("/" + HELPER):
        raise Invalid("installed helper source path is unsupported")
    source = script.parents[2]
    if source.name == "app" and re.fullmatch(r"[0-9a-f]{40}", source.parent.name):
        if source.parent.parent.name != ".pentacle-account-helpers":
            raise Invalid("helper source must use a runtime checkout or the managed helper release root")
        return source.parent.parent
    if ".pentacle-account-helpers" in source.parts:
        raise Invalid("malformed managed helper source path")
    return source.parent / ".pentacle-account-helpers"


def code_identity_at(repo, sha, runner):
    """Use the actual identity implementation over isolated Git source bytes.

    Its source manifest is read from the target, not copied into this deployer.
    Refuse a changed algorithm until the controller supports that contract.
    """
    def blob(name):
        result = runner(("git", "show", f"{sha}:{name}"), Path(repo))
        if result.returncode:
            raise Invalid("candidate identity source is unavailable")
        return result.stdout
    source = blob(SERVICE + "/provider_cli_artifact.py")
    tree = ast.parse(source)
    function = next((node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "code_identity"), None)
    if function is None:
        raise Invalid("candidate code_identity implementation is missing")
    installed = ast.parse(Path(code_identity.__code__.co_filename).read_text())
    supported = next(node for node in installed.body if isinstance(node, ast.FunctionDef) and node.name == "code_identity")
    if ast.dump(function) != ast.dump(supported):
        raise Invalid("candidate code_identity algorithm requires a compatible controller")
    # Execute the unchanged real function with a read-only Git-backed Path.
    class SourcePath:
        def __init__(self, name): self.name = name
        @property
        def parent(self): return SourcePath(str(Path(self.name).parent))
        def __truediv__(self, name): return SourcePath(str(Path(self.name) / name))
        def read_bytes(self): return blob(self.name).encode()
    from types import FunctionType
    actual = FunctionType(code_identity.__code__, {**code_identity.__globals__,
        "__file__": SERVICE + "/provider_cli_artifact.py", "Path": SourcePath})
    return actual()


def load_installer(controller):
    path = controller / "services/agent-orch/deploy/install_fleet_spawn_tooling.py"
    spec = importlib.util.spec_from_file_location("coordinated_source_installer", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class Runtime:
    def account_snapshot(self, policy, database, *, scope=None, hold_digest=None):
        if hold_digest is not None and (not scope or len(scope.get("included_hosts", [])) != 1):
            raise Invalid("a host hold requires exactly one included host")
        with closing(sqlite3.connect(Path(database).as_uri() + "?mode=ro", uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN")
            ledger = AccountStore(conn, policy, initialize=False)
            pin = current_pin(ledger)
            bindings = [json.loads(row[0]) for row in conn.execute(
                "SELECT data FROM v2_account_bindings WHERE active=1 ORDER BY binding_key")]
            defaults = [list(row) for row in conn.execute("SELECT host,provider,alias,revision FROM v2_account_defaults ORDER BY host,provider")]
            selected = [raw for raw in bindings if any((raw["host"], raw["provider"], raw["alias"]) == tuple(row[:3]) for row in defaults)]
            cells = {tuple(row) for row in conn.execute("SELECT DISTINCT host,provider,alias FROM v2_account_bindings")}
            # Attempts can precede enrollment. Include their addressed cells as
            # well as registered bindings; historical row states are not fences.
            for row in conn.execute("SELECT data FROM v2_account_recovery"):
                record = json.loads(row[0])
                if not isinstance(record, dict) or not isinstance(record.get("arguments", {}), dict):
                    raise Invalid("invalid account recovery arguments")
                arguments = record.get("arguments", {})
                if {"host", "provider", "account"} <= arguments.keys():
                    cells.add(tuple(arguments[key] for key in ("host", "provider", "account")))
            hosts = {cell[0] for cell in cells}
            hosts.update(row[0] for row in conn.execute("SELECT host FROM v2_spawn_admission_hold"))
            hosts.update(row[0][len(MAINTENANCE_PREFIX):] for row in conn.execute(
                "SELECT k FROM kv WHERE substr(k,1,?)=?", (len(MAINTENANCE_PREFIX), MAINTENANCE_PREFIX)))
            owned_hold = None
            binding_pins = {}
            try:
                for host, provider, account in cells:
                    cell = {"host": host, "provider": provider, "account": account}
                    if causes(ledger, cell) or generation_intents(ledger, cell):
                        raise Invalid("in-flight account mutation/recovery blocks deployment")
                # A release may run while an upgrade is open, never while one of its cells rolls.
                for provider in provider_cli_upgrade.PROVIDERS:
                    operation = provider_cli_upgrade.record(conn, provider)
                    if provider_cli_upgrade.is_open(operation) and any(
                            c.get("state") == "rolling" for c in (operation.get("cells") or {}).values()):
                        raise Invalid("provider upgrade cell rolling blocks deployment")
                # A rolled candidate cell is proved against the same exact effective pin admission uses.
                for raw in selected:
                    if hold_digest is not None and raw["host"] in scope["included_hosts"]:
                        continue  # The held host proves CLI artifacts during repin and admission.
                    try:
                        proved = check_pin(ledger, Binding(**raw))
                    except AccountError:
                        continue
                    if proved is not None and proved != pin:
                        binding_pins[Binding(**raw).key] = proved
                for host in hosts:
                    maintenance = maintenance_status(ledger, host)
                    hold = maintenance["hold"]
                    allowed_hold = False
                    if hold_digest is not None and scope["included_hosts"] == [host]:
                        if (not hold or hold.get("provider") is not None or maintenance["hold_digest"] != hold_digest
                                or not 600 <= hold["held_until"] - time.time() <= 7 * 86400):
                            raise Invalid("expected a matching full-host hold with 10 minutes to 7 days remaining")
                        owned_hold = hold
                        allowed_hold = True
                    elif hold_digest is None and hold and str(hold["reason"]).startswith(qualification_admission.HOLD_PREFIX):
                        record = qualification_admission.record(conn)
                        allowed_hold = bool(
                            isinstance(record, dict) and record.get("hold") == hold
                            and isinstance(record.get("seal"), str) and re.fullmatch(r"[0-9a-f]{64}", record["seal"])
                            and hold["reason"] == qualification_admission.HOLD_PREFIX + record["seal"]
                            and hold["held_until"] == qualification_admission.HOLD_UNTIL
                            and scope is not None and host not in scope["included_hosts"]
                            and record["phase"] == "rollback"
                        )
                    if maintenance["slot"] is not None or (hold and hold["held_until"] > time.time() and not allowed_hold):
                        raise Invalid("active provider maintenance blocks deployment")
            except AccountError as exc:
                raise Invalid("account admission state invalid: " + str(exc)) from exc
            if hold_digest is not None and not owned_hold:
                raise Invalid("missing host hold")
            return {"pin": pin, "pin_digest": digest(pin), "bindings": bindings,
                    **({"owned_hold": owned_hold} if owned_hold else {}),
                    "bindings_digest": digest(bindings), "defaults": defaults,
                    "selected_bindings": selected, "database": str(database),
                    **({"binding_pins": binding_pins} if binding_pins else {})}

    def remote_json(self, helper, argv):
        target = self.installer.Target(**helper["target"])
        attempts, last_busy = 0, None
        budget = getattr(self, "_helper_busy_budget", None)

        def record(outcome):
            row = {"host": target.name, "attempt_count": attempts,
                   "elapsed_seconds": round(time.monotonic() - budget["started"], 6),
                   "deadline_seconds": HELPER_BUSY_DEADLINE_SECONDS,
                   "wait_reason": "account_busy", "last_outcome": outcome}
            if not hasattr(self, "helper_wait_events"):
                self.helper_wait_events = []
            self.helper_wait_events.append(row)
            observer = getattr(self, "helper_wait_observer", None)
            if observer:
                observer(row)
            return row

        def bounded(argv, **kwargs):
            timeout = 210 if last_busy is None else max(0.001, budget["deadline"] - time.monotonic())
            return subprocess.run(argv, timeout=timeout, **kwargs)

        while True:
            if last_busy is not None and time.monotonic() >= budget["deadline"]:
                last_busy.helper_wait = record("account_busy")
                raise last_busy
            attempts += 1
            try:
                output = self.installer._remote(target, shlex.join([str(a) for a in argv]), dry_run=False, runner=bounded)
                if last_busy is not None and time.monotonic() >= budget["deadline"]:
                    last_busy.helper_wait = record("account_busy")
                    raise last_busy
                break
            except subprocess.CalledProcessError as exc:
                try:
                    busy = (len(argv) > 2 and argv[2] == "verify-artifact" and exc.returncode == 1
                            and json.loads(exc.stdout, object_pairs_hook=lambda pairs: pairs) == [("outcome", "account_busy")])
                except (ValueError, TypeError):
                    busy = False
                if not busy:
                    if last_busy is not None:
                        exc.helper_wait = record("child_failed")
                    raise
                if budget is None:
                    started = time.monotonic()
                    budget = self._helper_busy_budget = {"started": started, "deadline": started + HELPER_BUSY_DEADLINE_SECONDS}
                last_busy = exc
                exc.helper_wait = record("account_busy")
                time.sleep(min(HELPER_BUSY_BACKOFF_SECONDS, max(0, budget["deadline"] - time.monotonic())))
            except subprocess.TimeoutExpired as exc:
                if last_busy is not None:
                    exc.helper_wait = record("child_timeout")
                raise
        try:
            value = json.loads(output)
            if not isinstance(value, dict): raise ValueError()
            if last_busy is not None:
                record("ok" if value.get("outcome") == "ok" else "response_other")
            return value
        except ValueError as exc:
            if last_busy is not None:
                record("response_invalid")
            raise Invalid("helper proof response invalid") from exc

    def _helper_proof(self, helper, accounts, identity, manifest, sha):
        target = self.installer.Target(**helper["target"])
        self.installer.verify_helper_source(target, sha, manifest)
        app = str(Path(helper["script"]).parents[2])
        program = r'''
import hashlib,importlib.metadata,json,pathlib,site,sys
app=pathlib.Path(sys.argv[1]); sys.path[:0]=[str(app/'services/chat-stream-v2'),str(app/'services'),str(app/'services/agent-orch')]
import provider_account_host,account_executor,provider_cli_artifact,account_runtime,main
origins={}; dependencies={}
for name,module in list(sys.modules.items()):
    value=getattr(module,'__file__',None)
    if value and (name.split('.')[0] in {'_shared','agent_orch'} or pathlib.Path(value).parent.name=='chat-stream-v2'):
        path=pathlib.Path(value).resolve(); assert path.is_relative_to(app), 'helper_import_source_mismatch'
        origins[name]=hashlib.sha256(path.read_bytes()).hexdigest()
    elif value:
        path=pathlib.Path(value).resolve()
        if path.is_file() and any(path.is_relative_to(pathlib.Path(root).resolve()) for root in site.getsitepackages()):
            dependencies[name]={'path':str(path),'sha256':hashlib.sha256(path.read_bytes()).hexdigest()}
exe=pathlib.Path(sys.executable).resolve()
print(json.dumps(dict(identity=provider_cli_artifact.code_identity(),python=sys.executable,
 real_python=str(exe),python_sha256=hashlib.sha256(exe.read_bytes()).hexdigest(),
 version=sys.version,modules=origins,dependency_files=dependencies,
 dependencies=sorted((d.metadata['Name'],d.version) for d in importlib.metadata.distributions()))))
'''
        closure = self.remote_json(helper, [helper["python"], "-I", "-c", program, app])
        if closure.get("identity") != identity or closure.get("python") != helper["python"]:
            raise Invalid("staged helper identity/interpreter mismatch")
        selected = [Binding(**r) for r in accounts["selected_bindings"] if r["host"] == target.name and r["enabled"]]
        if {binding.provider for binding in selected} != {"claude", "codex"}:
            raise Invalid("included host lacks both provider bindings")
        if accounts.get("owned_hold", {}).get("host") == target.name:
            return {"closure": closure, "artifacts": []}
        proofs = []
        for binding in selected:
            pin = accounts.get("binding_pins", {}).get(binding.key, accounts["pin"])
            proof = self.remote_json(helper, [helper["python"], helper["script"], "verify-artifact",
                "--provider", binding.provider, "--account", binding.alias, "--login-generation", binding.generation,
                "--operation-id", digest({"sha": sha, "binding": binding.key}), "--pin-json", canonical(pin).decode()])
            validate_proof(binding, pin, proof, consumer_identity=identity)
            proofs.append(proof)
        return {"closure": closure, "artifacts": proofs}
