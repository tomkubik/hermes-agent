"""TUI idle reaper must not reclaim live messaging-lane leases in the unified gateway.

Regression for #164745: when ``GatewayRunner`` and ``tui_gateway`` share one PID
(unified / multiplexed gateway), ``tui_gateway/session_reaper.py::_reclaim_orphaned_leases``
and ``_other_runtime_lease_guard`` previously passed only TUI session leases to
``release_orphaned_leases`` / ``_drop_self_orphans``, dropping any in-flight
messaging-lane (including ``hermes chat -q``) turn lease older than the 30s grace window.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import gateway.run as gateway_run
from hermes_cli import active_sessions
from hermes_cli.active_sessions import (
    _SELF_ORPHAN_GRACE_SECONDS,
    active_session_registry_snapshot,
    try_acquire_active_session,
)
from tui_gateway import server


def _backdate_registry(home: Path, age_seconds: float) -> None:
    state_path = home / "runtime" / "active_sessions.json"
    data = json.loads(state_path.read_text(encoding="utf-8"))
    for entry in data["entries"]:
        entry["started_at"] = float(entry.get("started_at") or 0.0) - age_seconds
    state_path.write_text(json.dumps(data), encoding="utf-8")


def _setup_home(tmp_path: Path, monkeypatch) -> Path:
    home = tmp_path / ".hermes"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(home))
    return home


def test_reclaim_orphaned_leases_preserves_live_messaging_lane_turn_lease(tmp_path, monkeypatch):
    home = _setup_home(tmp_path, monkeypatch)
    live_lease, err1 = try_acquire_active_session(
        session_id="local-767d", surface="gateway:local", config={}, registry_home=home,
    )
    orphan_lease, err2 = try_acquire_active_session(
        session_id="leaked-tui", surface="desktop", config={}, registry_home=home, track_liveness=True,
    )
    assert err1 is None and live_lease is not None
    assert err2 is None and orphan_lease is not None

    fake_runner = SimpleNamespace(
        _sessions={"local-767d": SimpleNamespace(turn=SimpleNamespace(lease=live_lease))}
    )
    monkeypatch.setattr(gateway_run, "_gateway_runner_ref", lambda: fake_runner)
    _backdate_registry(home, _SELF_ORPHAN_GRACE_SECONDS + 300.0)

    server._reclaim_orphaned_leases()

    remaining = [entry["session_id"] for entry in active_session_registry_snapshot(home)]
    assert remaining == ["local-767d"]
    live_lease.release()


def test_reclaim_orphaned_leases_drops_unreferenced_gateway_lease(tmp_path, monkeypatch):
    home = _setup_home(tmp_path, monkeypatch)
    leaked_lease, err = try_acquire_active_session(
        session_id="local-leaked", surface="gateway:local", config={}, registry_home=home,
    )
    assert err is None and leaked_lease is not None

    fake_runner = SimpleNamespace(
        _sessions={"local-leaked": SimpleNamespace(turn=SimpleNamespace(lease=None))}
    )
    monkeypatch.setattr(gateway_run, "_gateway_runner_ref", lambda: fake_runner)
    _backdate_registry(home, _SELF_ORPHAN_GRACE_SECONDS + 300.0)

    server._reclaim_orphaned_leases()

    assert active_session_registry_snapshot(home) == []


def test_other_runtime_lease_guard_vouched_for_live_messaging_lane_lease(tmp_path, monkeypatch):
    home = _setup_home(tmp_path, monkeypatch)
    live_lease, err = try_acquire_active_session(
        session_id="local-shared", surface="gateway:local", config={}, registry_home=home,
    )
    assert err is None and live_lease is not None

    fake_runner = SimpleNamespace(
        _sessions={"local-shared": SimpleNamespace(turn=SimpleNamespace(lease=live_lease))}
    )
    monkeypatch.setattr(gateway_run, "_gateway_runner_ref", lambda: fake_runner)
    _backdate_registry(home, _SELF_ORPHAN_GRACE_SECONDS + 300.0)

    assert str(live_lease.lease_id) in server._own_live_lease_ids()
    with server._other_runtime_lease_guard("local-shared", {"profile_home": home}) as sibling_active:
        assert sibling_active is True
    assert [e["session_id"] for e in active_sessions.active_session_registry_snapshot(home)] == ["local-shared"]
    live_lease.release()
