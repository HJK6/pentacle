"""Local publisher fixtures for release staging: an npm-style registry and a signed Claude manifest."""
import base64
import hashlib
import http.server
import io
import json
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile
import threading

import provider_cli_release_host as release_host


class Publisher:
    def __init__(self, tmp_path, monkeypatch):
        self.files = {}
        self.tmp = tmp_path
        handler = self._handler()
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}/"
        monkeypatch.setattr(release_host, "CODEX_REGISTRY", self.base + "npm/@openai/codex/")
        monkeypatch.setattr(release_host, "CLAUDE_RELEASES", self.base + "claude-code-releases/")
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        self.npm_key = ec.generate_private_key(ec.SECP256R1())
        der = self.npm_key.public_key().public_bytes(serialization.Encoding.DER,
                                                     serialization.PublicFormat.SubjectPublicKeyInfo)
        monkeypatch.setattr(release_host, "NPM_KEY", base64.b64encode(der).decode())
        monkeypatch.setattr(release_host, "NPM_KEY_ID", "SHA256:fixture")
        self.gnupg = tempfile.mkdtemp(prefix="pcu-t-", dir="/tmp")
        os.chmod(self.gnupg, 0o700)
        env = {"GNUPGHOME": self.gnupg, "PATH": os.environ["PATH"]}
        subprocess.run(["gpg", "--batch", "--passphrase", "", "--quick-gen-key", "Fixture Release <fixture@example.test>",
                        "ed25519", "sign", "never"], env=env, check=True, capture_output=True)
        listing = subprocess.run(["gpg", "--batch", "--with-colons", "--list-keys"], env=env, check=True,
                                 capture_output=True, text=True).stdout
        self.fingerprint = next(line.split(":")[9] for line in listing.splitlines() if line.startswith("fpr:"))
        armored = subprocess.run(["gpg", "--batch", "--armor", "--export", self.fingerprint], env=env, check=True,
                                 capture_output=True, text=True).stdout
        monkeypatch.setattr(release_host, "CLAUDE_KEY", armored)
        monkeypatch.setattr(release_host, "CLAUDE_KEY_FINGERPRINT", self.fingerprint)
        self.env = env

    def close(self):
        self.server.shutdown()
        subprocess.run(["gpgconf", "--kill", "all"], env=self.env, capture_output=True)
        import shutil
        shutil.rmtree(self.gnupg, ignore_errors=True)

    def _handler(self):
        files = self.files

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                data = files.get(self.path.lstrip("/"))
                if data is None:
                    self.send_response(404); self.end_headers(); return
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass
        return Handler

    def codex(self, version, platform, *, version_output=None, unsafe=False, bad_signature=False, bad_checksum=False):
        package = f"{version}-{platform}"
        triple = release_host.CODEX_TRIPLES[platform]
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
            def add(name, data, mode=0o644):
                info = tarfile.TarInfo(name); info.size = len(data); info.mode = mode
                tar.addfile(info, io.BytesIO(data))
            script = f"#!/bin/sh\necho '{version_output or 'codex-cli ' + version}'\n".encode()
            add(f"package/vendor/{triple}/bin/codex", script, 0o755)
            add(f"package/vendor/{triple}/codex/resource.txt", b"resource")
            if unsafe:
                info = tarfile.TarInfo("package/link"); info.type = tarfile.SYMTYPE; info.linkname = "/etc/passwd"
                tar.addfile(info)
        archive = buffer.getvalue()
        integrity = "sha512-" + base64.b64encode(hashlib.sha512(archive).digest()).decode()
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec
        message = f"@openai/codex@{package}:{integrity}".encode()
        signature = self.npm_key.sign(b"tampered" if bad_signature else message, ec.ECDSA(hashes.SHA256()))
        tarball = f"{self.base}npm/@openai/codex/-/codex-{package}.tgz"
        metadata = {"name": "@openai/codex", "version": package, "dist": {
            "tarball": tarball, "integrity": integrity,
            "shasum": "0" * 40 if bad_checksum else hashlib.sha1(archive).hexdigest(),
            "signatures": [{"keyid": "SHA256:fixture", "sig": base64.b64encode(signature).decode()}]}}
        self.files[f"npm/@openai/codex/{package}"] = json.dumps(metadata).encode()
        self.files[f"npm/@openai/codex/-/codex-{package}.tgz"] = archive

    def claude(self, version, platforms, *, version_output=None, bad_signature=False, bad_checksum=False):
        binary = f"#!/bin/sh\necho '{version_output or version + ' (Claude Code)'}'\n".encode()
        manifest = {"version": version, "platforms": {p: {"binary": "claude", "size": len(binary),
            "checksum": "0" * 64 if bad_checksum else hashlib.sha256(binary).hexdigest()} for p in platforms}}
        data = json.dumps(manifest).encode()
        path = Path(self.gnupg) / "manifest.json"
        path.write_bytes(b"tampered" if bad_signature else data)
        subprocess.run(["gpg", "--batch", "--yes", "--detach-sign", "-o", str(path) + ".sig", str(path)],
                       env=self.env, check=True, capture_output=True)
        prefix = f"claude-code-releases/{version}/"
        self.files[prefix + "manifest.json"] = data
        self.files[prefix + "manifest.json.sig"] = (Path(str(path) + ".sig")).read_bytes()
        for platform in platforms:
            self.files[prefix + platform + "/claude"] = binary
        return binary


def foreign_signature(data):
    """A detached signature by a fresh key that is not pinned."""
    import shutil
    home = tempfile.mkdtemp(prefix="pcu-f-", dir="/tmp")
    os.chmod(home, 0o700)
    env = {"GNUPGHOME": home, "PATH": os.environ["PATH"]}
    try:
        subprocess.run(["gpg", "--batch", "--passphrase", "", "--quick-gen-key", "Other <other@example.test>",
                        "ed25519", "sign", "never"], env=env, check=True, capture_output=True)
        path = Path(home) / "data"
        path.write_bytes(data)
        subprocess.run(["gpg", "--batch", "--yes", "--detach-sign", "-o", str(path) + ".sig", str(path)],
                       env=env, check=True, capture_output=True)
        return Path(str(path) + ".sig").read_bytes()
    finally:
        subprocess.run(["gpgconf", "--kill", "all"], env=env, capture_output=True)
        shutil.rmtree(home, ignore_errors=True)
