"""Order lifecycle decisions against a colocated memory publisher.

A scan is usable only when the accepted work and goal trees were materialized
and did not change during the scan. The writer rechecks the trees under the
publisher's existing flock, before BEGIN IMMEDIATE, through COMMIT.
"""
from contextlib import contextmanager
from functools import wraps
from pathlib import Path
import subprocess


_DOCUMENTS = ("epics", "work/*/*/spec.md", "work/*/*/summary.md")


def publisher_root(root):
    if root is None:
        return None
    root = Path(root)
    if (root / ".git/memory_commit.lock").exists() or (root / "scripts/memory_writer_lock.py").exists():
        return root
    return None


def _git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True,
                          timeout=5, text=True).stdout.strip()


def _matches(root, observed):
    # Git prunes unchanged subtrees. A log-only save need not delay a decision.
    if not observed:
        return False
    _git(root, "diff", "--quiet", observed, "HEAD", "--", *_DOCUMENTS)
    return True


@contextmanager
def _shared(root):
    import fcntl
    with (root / ".git/memory_commit.lock").open("rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        yield


def scan_revision(root):
    try:
        with _shared(root):
            # HEAD can advance before the index and the checked-out files.
            if _git(root, "--no-optional-locks", "status", "--porcelain", "--untracked-files=all",
                    "--", *_DOCUMENTS):
                return None
            return _git(root, "rev-parse", "HEAD")
    except (OSError, subprocess.SubprocessError):
        return None


def ordered(store, function, *, automatic=False, replay=None):
    @wraps(function)
    def run(conn):
        from store_work_index import _state_conn
        from store_work_lanes import WorkLanePauseRefused
        root = getattr(store, "lane_publisher_root", None)
        if root is None or (replay and conn.execute(*replay).fetchone()):
            # The original transaction still checks identity and payload digest.
            return function(conn)
        acquired = False
        try:
            with _shared(root):
                observed = _state_conn(conn).get("publisher_revision")
                if _matches(root, observed):
                    acquired = True
                    return function(conn)
        except (OSError, subprocess.SubprocessError):
            if acquired:
                raise
        if automatic:
            # Verified activity can still pause or resume a lane. Only a
            # completion changes placement eligibility and requires ordering.
            return function(conn, allow_completion=False)
        raise WorkLanePauseRefused(retryable=True, source="publisher_refresh")
    return run
