"""Resolve the independent, prebuilt Web checkout used by the integration gate."""
import re
import subprocess
from pathlib import Path


def revision(root):
    return subprocess.check_output(["git", "-C", str(root), "rev-parse", "HEAD"],
                                   text=True, timeout=15).strip()


def web_checkout(core, env):
    pin = (core / "releases/web.commit").read_bytes().decode("ascii")
    if not re.fullmatch("[0-9a-f]{40}\\n", pin):
        raise ValueError("invalid releases/web.commit")
    web = Path(env.get("PENTACLE_WEB_GATE_CONSUMER_ROOT", core.parent / "pentacle-web")).resolve(strict=True)
    if web == core.resolve() or not (web / ".git").exists() or revision(web) != pin.strip():
        raise ValueError("expected a separate Web checkout at " + pin.strip())
    dirty = subprocess.check_output(["git", "-C", str(web), "status", "--porcelain"], timeout=30)
    if dirty:
        raise ValueError("use a clean Web checkout for the integration gate")
    subprocess.run(["node", "scripts/verify-build.cjs", pin.strip()], cwd=web, env=env,
                   stdout=subprocess.DEVNULL, check=True, timeout=30)
    subprocess.run(["node", "scripts/design-web-styles.cjs", str(web), pin.strip(), "--check"],
                   cwd=core, env=env, check=True, timeout=30)
    return web
