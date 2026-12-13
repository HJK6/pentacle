"""Host actions for a fleet CLI upgrade: stage, select and maintenance services.

Sources, publisher keys and signers are constants. Every action is journaled
under the operation id and repeats with the same receipt.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import stat
import subprocess
import tarfile
import tempfile
import time
import urllib.parse
import urllib.request

from provider_accounts import AccountError, _mkdir, write_private_json
from _shared.provider_cli_release import PLATFORMS, SEMVER

CODEX_REGISTRY = "https://registry.npmjs.org/@openai/codex/"
CODEX_PACKAGE = "@openai/codex"
NPM_KEY_ID = "SHA256:DhQ8wR5APBvFHLF/+Tc+AYvPOdTpcIDqOhxsBHRwC7U"
NPM_KEY = ("MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAEY6Ya7W++7aUPzvMTrezH6Ycx3c+HOKYCcNGybJZSCJq/"
           "fd7Qa8uuAKtdIkUQtQiEKERhAmE5lMMJhP8OkDOa2g==")
CLAUDE_RELEASES = "https://downloads.claude.ai/claude-code-releases/"
CLAUDE_KEY_FINGERPRINT = "31DDDE24DDFAB679F42D7BD2BAA929FF1A7ECACE"
# https://downloads.claude.ai/keys/claude-code.asc, fetched 2026-12-12; a rotation updates both constants.
CLAUDE_KEY = """-----BEGIN PGP PUBLIC KEY BLOCK-----

mQINBGnK73ABEACnbytJXkjweYrwIr0aLEFRlH+C0nF44KxFc7gQmJ6PjSPMGZAD
dxZcaixU7zZl8WxEpVO0wLmIH8cf2zGOdyuZg1Yaugk1vHb2b8WBhAGCQJdPgB8W
XquedepEYtk56uP/gCoTjJDUZluEGBHnlnuujSJ4orxEdhSykEoAUfJZGEILPpMd
bphFt/Sn+Eb/TxM5jpKPdwnv8AShNF/1mZU1fWTQq9tRKJUakZj04gdaDFElQXak
CtTij+GT6yoYCARSHwGO+PC/Pr6q4tc+D7LRjxSBvUWDoFSmlqb/PJ1hj9D/7I2O
e4XXniAPWMR56KvxHlzOzrNQdJujbJdSkCwh1ZijkSd3y8ayW5WYUTGdRab99NUw
agzlabe/VVF6kzJ0Scn5q3PihB2Y9Bwo0CKnkYk7a7KT77EWv0Kkq+VHmOtqX3a2
hhX+b6a6ve9rzJ1qZYGj+obv/C3Sx1LzUjAfqVy7RJDf2uAoP5t2g8u/TkSpUxhM
VEjZBkSxYZhMyzQM6t8IgkUfnSrIPTHixbDWARZ4beMOBjxyPZK1nP7OOrNR3TkK
JtwLMQAabURCDnL0PjS0iwBTU4jtumBD1XSULyWuoTvMljrpQr1nV1oDyOt0OLqa
KA2McWtd9PdXhC8y2EIg7TmrTlJLfHYbdmkiCYj4J49Q8HWkN/6WE+RTUwARAQAB
tD5BbnRocm9waWMgQ2xhdWRlIENvZGUgUmVsZWFzZSBTaWduaW5nIDxzZWN1cml0
eUBhbnRocm9waWMuY29tPokCUQQTAQoAOxYhBDHd3iTd+rZ59C170rqpKf8afsrO
BQJpyu9wAhsPBQsJCAcCAiICBhUKCQgLAgQWAgMBAh4HAheAAAoJELqpKf8afsrO
l5IP/2I8X1dFy5xYczWB/coIxGjuzS/V6ByZGZZEJsbr04pmuHiFUykJqPGWGQ6q
U0YF5iEwvEkaagS5m7DzhSEf3FM3Cgafax/6d70tar9Vr1D+w6uPfxetu7u/WYJp
aolIsdh5fTrBh9zSM1Njl8FM8wG8CwZQjS33Oa7d8cwRkgdUWbt6LXgz+cTQNuBn
BgW6Ks7oZFI25dfu0ojDR+aDFJg4+4wZoyDLPvJz1SIrJ5WFGs67zsx9SfS3yZnf
XKmBe+f0dUy+GJ2nFZrXFf99+c0dPEHYO8DCeAHZizjkFrdYtUHdDU0YDYEGkLJa
bE+pgcpkHf5EvsZzHsyDbl95W/eh7pcXMbwkN+W4CBYUE9X4uHhqzWaC5yAVRWUA
1BJ9V4LjZfHPLEJt0I3TxzXiEg9/BVeaTYq9RjaxIFo9Nfk158HqJY6SA5jslBlx
Gv/No8u+xVcze2UJyGVfEIUfm92+0UAIkny3+5cuVV0ICzJxXlXj0CnLM9Lt50wE
p3suVwuBEviCbZ08eAH1Ht8gbBdSsiOkIU8CX3v/scwHHx5q0+NBL6xLrQObg13a
tRXBlKObfElkPN3lTUbUnJOW4U8uSjH8VRP+AujKWMDFe7x0zCs+iYY1mTOvbrTS
9n3CmZUmbynZ+E/QWNENpW/pDNZdWFy43PASmML5FHu4m9Sn
=oqMI
-----END PGP PUBLIC KEY BLOCK-----
"""
TEAM_IDS = {"codex": "2DC432GLL2", "claude": "Q6L2SF6YDW"}
CODEX_TRIPLES = {"darwin-arm64": "aarch64-apple-darwin", "darwin-x64": "x86_64-apple-darwin",
                 "linux-arm64": "aarch64-unknown-linux-musl", "linux-x64": "x86_64-unknown-linux-musl"}
VERSION_OUTPUT = {"codex": "codex-cli {}", "claude": "{} (Claude Code)"}
MAX_ARCHIVE = 600_000_000
STOP_WAIT_SECONDS = 30


def _fetch(url, *, limit=MAX_ARCHIVE, timeout=120):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            data = response.read(limit + 1)
    except Exception:  # noqa: BLE001 - every transport failure has one code
        raise AccountError("release_download_failed") from None
    if len(data) > limit:
        raise AccountError("release_download_failed", reason="too_large")
    return data


def _arguments(provider, version, platform):
    # The version is checked before any URL or path is built from it.
    if provider not in TEAM_IDS or not isinstance(version, str) or not SEMVER.fullmatch(version):
        raise AccountError("release_request_invalid")
    if platform not in PLATFORMS:
        raise AccountError("release_request_invalid")


def _native(platform):
    from provider_cli_artifact import platform_key
    try:
        return platform_key() == platform
    except AccountError:
        return False


def release_root(config):
    value = config.get("release_root")
    if not isinstance(value, str) or not os.path.isabs(value):
        raise AccountError("release_root_unconfigured")
    root = Path(value)
    _mkdir(root)
    return root


def _read_only(path):
    for item in sorted(path.rglob("*"), reverse=True) if path.is_dir() else ():
        if item.is_symlink():
            raise AccountError("release_unsafe_member")
        item.chmod(0o555 if item.is_dir() or item.stat().st_mode & 0o111 else 0o444)
    path.chmod(0o555 if path.is_dir() or path.stat().st_mode & 0o111 else 0o444)


def _verify_npm_signature(name, version, integrity, signatures):
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
    except ImportError:
        raise AccountError("release_verifier_unavailable", verifier="cryptography") from None
    if not isinstance(signatures, list) or not signatures:
        raise AccountError("release_signature_invalid")
    pinned = [s for s in signatures if isinstance(s, dict) and s.get("keyid") == NPM_KEY_ID]
    if not pinned:
        raise AccountError("release_verifier_key_unknown")
    key = serialization.load_der_public_key(base64.b64decode(NPM_KEY))
    message = f"{name}@{version}:{integrity}".encode()
    try:
        key.verify(base64.b64decode(pinned[0]["sig"]), message, ec.ECDSA(hashes.SHA256()))
    except (InvalidSignature, ValueError, KeyError, TypeError):
        raise AccountError("release_signature_invalid") from None


def _verify_gpg(manifest, signature):
    gpg = shutil.which("gpg") or next((p for p in ("/opt/homebrew/bin/gpg", "/usr/bin/gpg") if os.path.exists(p)), None)
    if gpg is None:
        raise AccountError("release_verifier_unavailable", verifier="gpg")
    # A short private keyring path; gpg sockets refuse long paths.
    home = tempfile.mkdtemp(prefix="pcu-gpg-", dir="/tmp")
    try:
        os.chmod(home, 0o700)
        (Path(home) / "manifest.json").write_bytes(manifest)
        (Path(home) / "manifest.json.sig").write_bytes(signature)
        (Path(home) / "key.asc").write_text(CLAUDE_KEY)
        env = {"GNUPGHOME": home, "PATH": "/usr/bin:/bin:/opt/homebrew/bin:/usr/local/bin", "LANG": "C"}
        imported = subprocess.run([gpg, "--batch", "--quiet", "--import", str(Path(home) / "key.asc")],
                                  env=env, capture_output=True, text=True, timeout=30)
        if imported.returncode:
            raise AccountError("release_verifier_unavailable", verifier="gpg")
        result = subprocess.run([gpg, "--batch", "--status-fd", "1", "--verify",
                                 str(Path(home) / "manifest.json.sig"), str(Path(home) / "manifest.json")],
                                env=env, capture_output=True, text=True, timeout=30)
        status = result.stdout.splitlines()
        valid = [line.split() for line in status if line.startswith("[GNUPG:] VALIDSIG ")]
        if any(line.startswith(("[GNUPG:] NO_PUBKEY", "[GNUPG:] ERRSIG")) for line in status) and not valid:
            raise AccountError("release_verifier_key_unknown")
        # VALIDSIG field 11 is the primary key fingerprint.
        if result.returncode or len(valid) != 1 or len(valid[0]) < 12 or valid[0][11] != CLAUDE_KEY_FINGERPRINT:
            raise AccountError("release_signature_invalid")
    except (OSError, subprocess.SubprocessError):
        raise AccountError("release_verifier_unavailable", verifier="gpg") from None
    finally:
        if shutil.which("gpgconf"):
            subprocess.run(["gpgconf", "--kill", "all"], env={"GNUPGHOME": home, "PATH": os.environ.get("PATH", "")},
                           capture_output=True, timeout=10, check=False)
        shutil.rmtree(home, ignore_errors=True)


def _codesign(provider, executable, run):
    try:
        verified = run(["codesign", "--verify", "--strict", str(executable)], capture_output=True, text=True, timeout=60)
        shown = run(["codesign", "-dv", "--verbose=2", str(executable)], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        raise AccountError("release_verifier_unavailable", verifier="codesign") from None
    teams = [line.split("=", 1)[1].strip() for line in (shown.stderr or "").splitlines() if line.startswith("TeamIdentifier=")]
    if verified.returncode or shown.returncode or teams != [TEAM_IDS[provider]]:
        raise AccountError("release_signer_invalid")


def _version_output(provider, version, executable, run):
    home = tempfile.mkdtemp(prefix="pcu-home-")
    try:
        result = run([str(executable), "--version"], capture_output=True, text=True, timeout=30,
                     env={"HOME": home, "PATH": "/usr/bin:/bin", "LANG": "C"}, cwd=home)
    except (OSError, subprocess.SubprocessError):
        raise AccountError("release_version_mismatch") from None
    finally:
        shutil.rmtree(home, ignore_errors=True)
    if result.returncode or (result.stdout or "").strip() != VERSION_OUTPUT[provider].format(version):
        raise AccountError("release_version_mismatch")


def _stage_codex(version, platform, work):
    package = version + "-" + platform
    metadata_bytes = _fetch(CODEX_REGISTRY + urllib.parse.quote(package), limit=4_000_000, timeout=60)
    try:
        metadata = json.loads(metadata_bytes)
        dist = metadata["dist"]
        if metadata["name"] != CODEX_PACKAGE or metadata["version"] != package:
            raise ValueError()
        tarball, integrity, shasum = dist["tarball"], dist["integrity"], dist["shasum"]
        if not isinstance(tarball, str) or not tarball.startswith(CODEX_REGISTRY + "-/"):
            raise ValueError()
    except (ValueError, KeyError, TypeError):
        raise AccountError("release_metadata_invalid") from None
    _verify_npm_signature(CODEX_PACKAGE, package, integrity, dist.get("signatures"))
    archive = _fetch(tarball)
    if (integrity != "sha512-" + base64.b64encode(hashlib.sha512(archive).digest()).decode()
            or shasum != hashlib.sha1(archive).hexdigest()):  # noqa: S324 - registry-published digest
        raise AccountError("release_checksum_invalid")
    path = work / "package.tgz"
    path.write_bytes(archive)
    try:
        with tarfile.open(path) as tar:
            for member in tar.getmembers():
                parts = Path(member.name).parts
                if (not (member.isfile() or member.isdir()) or not parts or parts[0] != "package"
                        or ".." in parts or Path(member.name).is_absolute()):
                    raise AccountError("release_unsafe_member")
            tar.extractall(work, filter="data")
    except tarfile.TarError:
        raise AccountError("release_unsafe_member") from None
    path.unlink()
    resources = work / "package" / "vendor" / CODEX_TRIPLES[platform]
    executable = resources / "bin" / "codex"
    if not executable.is_file():
        raise AccountError("release_metadata_invalid")
    return tarball, resources, executable


def _stage_claude(version, platform, work):
    base = CLAUDE_RELEASES + version + "/"
    manifest = _fetch(base + "manifest.json", limit=1_000_000, timeout=60)
    signature = _fetch(base + "manifest.json.sig", limit=100_000, timeout=60)
    _verify_gpg(manifest, signature)
    try:
        value = json.loads(manifest)
        entry = value["platforms"][platform]
        checksum = entry["checksum"]
        if value["version"] != version or not isinstance(checksum, str) or entry.get("binary", "claude") != "claude":
            raise ValueError()
    except (ValueError, KeyError, TypeError):
        raise AccountError("release_metadata_invalid") from None
    url = base + platform + "/claude"
    data = _fetch(url)
    if hashlib.sha256(data).hexdigest() != checksum:
        raise AccountError("release_checksum_invalid")
    executable = work / "claude"
    executable.write_bytes(data)
    executable.chmod(0o755)
    return url, executable, executable


def _receipt(provider, version, platform, provenance, resources, executable):
    from provider_cli_artifact import resource_digest
    native = hashlib.sha256(Path(executable).read_bytes()).hexdigest()
    return {"provider": provider, "version": version, "platform": platform,
            "artifact": {"provenance": provenance, "native_sha256": native,
                         "resource_sha256": resource_digest(resources)},
            "executable": str(executable), "resource_root": str(resources)}


def _remove_work(work):
    """Remove an unpublished work tree, read-only or not."""
    if not work.exists():
        return
    for path in (work, *work.rglob("*")):
        if path.is_dir() and not path.is_symlink():
            path.chmod(0o700)
    shutil.rmtree(work, ignore_errors=True)


def stage(config, provider, version, platform, *, run=subprocess.run):
    _arguments(provider, version, platform)
    root = release_root(config)
    target = root / provider / version / platform
    saved = target.parent / (platform + ".receipt.json")
    if saved.exists():
        # A repeat verifies the installed tree and returns the same receipt.
        prior = json.loads(saved.read_text())
        again = _receipt(provider, version, platform, prior["artifact"]["provenance"],
                         prior["resource_root"], prior["executable"])
        if again != prior:
            raise AccountError("release_tree_changed")
        return dict(prior, outcome="ok")
    _mkdir(target.parent)
    work = Path(tempfile.mkdtemp(prefix=".stage-" + platform + "-", dir=target.parent))
    try:
        fetch = _stage_codex if provider == "codex" else _stage_claude
        provenance, resources, executable = fetch(version, platform, work)
        native = _native(platform)
        if native and os.uname().sysname == "Darwin":
            _codesign(provider, executable, run)
        if native:
            # Only after every publisher check, with a scrubbed environment.
            _version_output(provider, version, executable, run)
        moved = lambda p: target / Path(p).relative_to(work)  # noqa: E731
        if target.exists():
            # An earlier stage published this tree and died before its receipt: keep it only when
            # it matches the tree just fetched and verified, byte for byte.
            fresh = _receipt(provider, version, platform, provenance, resources, executable)["artifact"]
            try:
                orphan = _receipt(provider, version, platform, provenance, moved(resources), moved(executable))["artifact"]
            except OSError:
                orphan = None
            if orphan != fresh:
                raise AccountError("release_tree_changed")
            shutil.rmtree(work)
        else:
            _read_only(work)
            os.replace(work, target)
    except BaseException:
        _remove_work(work)
        raise
    receipt = _receipt(provider, version, platform, provenance, moved(resources), moved(executable))
    write_private_json(saved, receipt)
    return dict(receipt, outcome="ok")


# --- release-select ---------------------------------------------------------

def _config_path():
    return Path.home() / ".config/pentacle/provider-account-host.json"


def _write_config(path, before_bytes, value):
    """Atomic replace only when the file still has the bytes this action read."""
    info = path.stat()
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=".host-config-")
    try:
        with os.fdopen(descriptor, "w") as stream:
            json.dump(value, stream, indent=2, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, stat.S_IMODE(info.st_mode))
        if os.getuid() == 0:
            os.chown(temporary, info.st_uid, info.st_gid)
        if hashlib.sha256(path.read_bytes()).hexdigest() != hashlib.sha256(before_bytes).hexdigest():
            raise AccountError("release_select_conflict")
        os.replace(temporary, path)
    except BaseException:
        if os.path.exists(temporary):
            os.unlink(temporary)
        raise


FIELDS = ("executable", "version", "executable_sha256", "resource_root")


def select(host, provider, alias, operation_id, release, *, restore=False, path=None):
    """Compare-and-set one cell's four release fields; the preimage stays in the journal."""
    path = path or _config_path()
    journal_id = "release-select-" + operation_id
    prior = host._read_operation(journal_id)
    before_bytes = path.read_bytes()
    config = json.loads(before_bytes)
    key = provider + ":" + alias
    cell = config.get("cells", {}).get(key)
    if not isinstance(cell, dict):
        raise AccountError("account_cell_unconfigured")
    if restore:
        if not prior:
            return {"outcome": "ok", "restored": False}
        preimage, target = prior["preimage"], prior["target"]
        current = {k: cell.get(k) for k in FIELDS}
        if current == preimage:
            return {"outcome": "ok", "restored": True, "cell": current}
        if current != target:
            raise AccountError("release_select_conflict")
        cell.update(preimage)
        _write_config(path, before_bytes, config)
        host._save_operation(journal_id, {**prior, "state": "restored"})
        return {"outcome": "ok", "restored": True, "cell": preimage}
    try:
        _arguments(provider, release["version"], release["platform"])
        if release["provider"] != provider:
            raise KeyError()
        target = {"executable": release["executable"],
                  "version": VERSION_OUTPUT[provider].format(release["version"]),
                  "executable_sha256": release["artifact"]["native_sha256"],
                  "resource_root": release["resource_root"]}
    except (KeyError, TypeError):
        raise AccountError("release_request_invalid") from None
    root = release_root(host.config)
    for value in (target["executable"], target["resource_root"]):
        if not Path(value).is_absolute() or not Path(value).resolve().is_relative_to(root.resolve()):
            raise AccountError("release_request_invalid")
    if hashlib.sha256(Path(target["executable"]).read_bytes()).hexdigest() != target["executable_sha256"]:
        raise AccountError("release_tree_changed")
    current = {k: cell.get(k) for k in FIELDS}
    if prior and prior.get("target") == target and current == target and prior.get("state") == "selected":
        return {"outcome": "ok", "cell": target, "preimage": prior["preimage"]}
    if prior and prior.get("state") == "selected" and current != target:
        raise AccountError("release_select_conflict")
    preimage = prior["preimage"] if prior else current
    if current not in (preimage, target):
        raise AccountError("release_select_conflict")
    roots = dict(cell.get("resource_roots") or {})
    # verify() reads the outgoing mapping once the cell's executable changes.
    if preimage["executable"] and preimage["resource_root"]:
        roots.setdefault(preimage["executable"], preimage["resource_root"])
    roots[target["executable"]] = target["resource_root"]
    host._save_operation(journal_id, {"state": "selecting", "provider": provider, "alias": alias,
                                      "preimage": preimage, "target": target})
    cell.update(target)
    cell["resource_roots"] = roots
    _write_config(path, before_bytes, config)
    host._save_operation(journal_id, {"state": "selected", "provider": provider, "alias": alias,
                                      "preimage": preimage, "target": target})
    return {"outcome": "ok", "cell": target, "preimage": preimage}


# --- maintenance services ---------------------------------------------------

def _inside(path, root):
    try:
        return Path(path).resolve().is_relative_to(Path(root).resolve())
    except (OSError, ValueError):
        return False


def services(host, provider):
    """The declared services for this provider, after refusing any unsafe root."""
    entries = host.config.get("maintenance_services") or []
    protected = []
    if host.config.get("release_root"):
        protected.append(host.config["release_root"])
    for cell in (host.config.get("cells") or {}).values():
        if not isinstance(cell, dict):
            continue
        protected += [v for v in (cell.get("resource_root"),) if isinstance(v, str)]
        protected += [v for v in (cell.get("resource_roots") or {}).values() if isinstance(v, str)]
        if isinstance(cell.get("executable"), str):
            protected.append(str(Path(cell["executable"]).parent))
    for binding in host.registry.bindings():
        for executable in (binding.executable, binding.observer):
            if executable:
                protected.append(str(Path(executable).parent))
    chosen = []
    try:
        if not isinstance(entries, list):
            raise ValueError()
        for entry in entries:
            roots = entry["process_roots"]
            if (not isinstance(entry.get("name"), str) or not set(entry["providers"]) <= set(TEAM_IDS)
                    or not isinstance(roots, list) or not roots
                    or any(not isinstance(c, list) or not c or not all(isinstance(p, str) for p in c)
                           for c in [*entry["stop"], *entry["start"], *([entry["verify"]] if entry.get("verify") else [])])):
                raise ValueError()
            for root in roots:
                if not isinstance(root, str) or not os.path.isabs(root):
                    raise ValueError()
                for other in protected:
                    # A root may not equal, contain or lie inside any protected path.
                    if _inside(root, other) or _inside(other, root):
                        raise ValueError()
            if provider in entry["providers"]:
                chosen.append(entry)
    except (KeyError, TypeError, ValueError):
        raise AccountError("maintenance_services_invalid") from None
    return chosen


def _command(argv, timeout=60):
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _service_pids(roots, managed):
    from provider_cli_occupancy import _native_executable
    try:
        listed = subprocess.run(["ps", "-U", str(os.getuid()), "-o", "pid="], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        raise AccountError("account_repin_occupancy_unavailable") from None
    found = {}
    for line in listed.stdout.split():
        if not line.isdecimal() or int(line) in managed or int(line) == os.getpid():
            continue
        try:
            path = _native_executable(int(line))
        except AccountError:
            continue  # It exited, or it is not readable as ours.
        if any(_inside(path, root) for root in roots):
            found[int(line)] = path
    return found


def services_stop(host, provider, operation_id, managed, *, wait=STOP_WAIT_SECONDS):
    chosen = services(host, provider)
    journal_id = "services-" + operation_id
    host._save_operation(journal_id, {"state": "services_down", "provider": provider,
                                      "services": [e["name"] for e in chosen]})
    for entry in chosen:
        for argv in entry["stop"]:
            _command(argv)
    roots = [root for entry in chosen for root in entry["process_roots"]]
    signalled = _service_pids(roots, managed)
    for pid in signalled:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    deadline = time.monotonic() + wait
    remaining = signalled
    while remaining and time.monotonic() < deadline:
        time.sleep(0.25)
        remaining = _service_pids(roots, managed)
    if remaining:
        raise AccountError("maintenance_service_busy",
                           processes=[{"pid": p, "path": v} for p, v in sorted(remaining.items())])
    return {"outcome": "ok", "stopped": [e["name"] for e in chosen],
            "signalled": [{"pid": p, "path": v} for p, v in sorted(signalled.items())]}


def services_start(host, provider, operation_id):
    journal_id = "services-" + operation_id
    prior = host._read_operation(journal_id)
    if not prior or prior.get("state") != "services_down":
        return {"outcome": "ok", "started": [], "repeat": True}
    chosen = services(host, provider)
    for entry in chosen:
        if not all(_command(argv) for argv in entry["start"]):
            raise AccountError("maintenance_service_start_failed", service=entry["name"])
        if entry.get("verify") and not _command(entry["verify"]):
            raise AccountError("maintenance_service_start_failed", service=entry["name"])
    host._save_operation(journal_id, {**prior, "state": "services_up"})
    return {"outcome": "ok", "started": [e["name"] for e in chosen]}
