"""Synthetic satellite runtime rows for the pin operation; no host/SSH/provider calls."""
import json
import time

import pytest


@pytest.fixture(autouse=True)
def pin_wall_clock(monkeypatch):
    # These fixtures seed counterpart telemetry before invoking the pin writer.
    # Freeze wall time so store setup cannot make that synthetic row stale.
    # Activation deadlines still use the real event-loop monotonic clock.
    now = time.time()
    monkeypatch.setattr(time, 'time', lambda: now)


def runtime(sha):
    return {'sha': sha, 'pid': 4321, 'incarnation': 'candidate-boot', 'admitted': True,
            'observed_at': 'fixture-now', 'observed_at_epoch': time.time() + 0.1,
            'useful_events': 1, 'useful_observed_at_epoch': time.time() + 0.1,
            'recovery_pending': 0, 'recovery_gaps': []}


def prior_runtime(sha):
    """A satellite pushing now on the pin before the change."""
    return {**runtime(sha), 'incarnation': 'prior-boot', 'useful_events': 0}


def follow(monkeypatch, store_class, hosts):
    """Each named satellite boots on whatever pin was just staged or restored, as a real one self-updates."""
    for name in ('stage_event_push_target_sha', 'rollback_event_push_target_sha'):
        async def written(store, *args, _write=getattr(store_class, name)):
            result = await _write(store, *args)
            sha = await store.get('event_push.target_sha')
            for host in hosts:
                await store.put(f'event_push.runtime.{host}', json.dumps({**runtime(sha), 'incarnation': 'boot-' + sha[:7]}))
            return result
        monkeypatch.setattr(store_class, name, written)
