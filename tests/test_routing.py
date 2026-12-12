"""Mocked tests for auto-routing, 3-role safe restore, exit hooks, watchdog, and UI."""

import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from src.keyshift.__main__ import install_exit_hooks
from src.keyshift.engine.devices import Device, guard
from src.keyshift.engine.live import LiveEngine
from src.keyshift.engine.routing import (
    AutoRouter, detect_cable, guard_output_not_cable,
)
from src.keyshift.engine.watchdog import Endpoint, run_watchdog, safe_restore_from_state
from src.keyshift.ui.window import Window


class FakeBackend:
    def __init__(self, endpoints: list[Endpoint], defaults: dict[int, str], cable_vm=(1.0, False)):
        self.endpoints = list(endpoints)
        self.defaults = dict(defaults)
        self.calls: list[tuple[str, object]] = []
        self.fail_on_set = False
        self.volumes: dict[str, tuple[float, bool]] = {
            ep.id: cable_vm for ep in endpoints if "cable" in ep.name.lower()
        }

    def list_render_endpoints(self) -> list[Endpoint]:
        return list(self.endpoints)

    def get_default_outputs(self) -> dict[int, Endpoint]:
        by_id = {ep.id: ep for ep in self.endpoints}
        return {r: by_id.get(eid, Endpoint(eid, eid)) for r, eid in self.defaults.items()}

    def get_default_output_ids(self) -> dict[int, str]:
        self.calls.append(("get", dict(self.defaults)))
        return dict(self.defaults)

    def set_default_output_ids(self, targets: str | dict[int, str]) -> None:
        self.calls.append(("set", targets))
        if self.fail_on_set:
            raise OSError("Simulated COM SetDefaultEndpoint failure")
        if isinstance(targets, str):
            for role in (0, 1, 2):
                self.defaults[role] = targets
        else:
            self.defaults.update(targets)

    def is_endpoint_active(self, endpoint_id: str) -> bool:
        return any(ep.id == endpoint_id for ep in self.endpoints)

    def get_endpoint_volume_mute(self, endpoint_id: str) -> tuple[float, bool] | None:
        return self.volumes.get(endpoint_id)

    def set_endpoint_volume_mute(self, endpoint_id: str, volume: float, mute: bool) -> None:
        self.volumes[endpoint_id] = (float(volume), bool(mute))


def make_fixture_devices():
    cable_id = "{0.0.0.00000000}.{cable}"
    spk_id = "{0.0.0.00000000}.{speakers}"
    hp_id = "{0.0.0.00000000}.{headphones}"
    cable_16_id = "{0.0.0.00000000}.{cable16}"

    endpoints = [
        Endpoint(cable_16_id, "CABLE In 16ch (VB-Audio Virtual Cable)"),
        Endpoint(cable_id, "CABLE Input (VB-Audio Virtual Cable)"),
        Endpoint(spk_id, "Speakers (Realtek(R) Audio)"),
        Endpoint(hp_id, "Headphones (USB Audio)"),
    ]
    sources = [
        Device(26, "CABLE In 16ch (VB-Audio Virtual Cable) [Loopback]", 48000, 2, False, cable_16_id),
        Device(27, "CABLE Input (VB-Audio Virtual Cable) [Loopback]", 48000, 2, False, cable_id),
        Device(28, "Speakers (Realtek(R) Audio) [Loopback]", 48000, 2, True, spk_id),
    ]
    outputs = [
        Device(19, "CABLE In 16ch (VB-Audio Virtual Cable)", 48000, 2, False, cable_16_id),
        Device(20, "CABLE Input (VB-Audio Virtual Cable)", 48000, 2, False, cable_id),
        Device(21, "Speakers (Realtek(R) Audio)", 48000, 2, True, spk_id),
        Device(22, "Headphones (USB Audio)", 48000, 2, False, hp_id),
    ]
    return endpoints, sources, outputs, cable_id, spk_id, hp_id


def test_detect_cable_prefers_cable_input():
    endpoints, sources, outputs, cable_id, _, _ = make_fixture_devices()
    cable = detect_cable(sources, outputs, endpoints)
    assert cable is not None
    assert cable.endpoint.id == cable_id
    assert cable.loopback.index == 27
    assert cable.output.index == 20


def test_detect_cable_returns_none_when_absent():
    _, sources, outputs, _, spk_id, _ = make_fixture_devices()
    no_cable_src = [d for d in sources if "cable" not in d.key]
    no_cable_out = [d for d in outputs if "cable" not in d.key]
    assert detect_cable(no_cable_src, no_cable_out, [Endpoint(spk_id, "Speakers (Realtek(R) Audio)")]) is None


def test_save_all_three_roles_with_names_and_restore(tmp_path: Path):
    endpoints, sources, outputs, cable_id, spk_id, hp_id = make_fixture_devices()
    state_path = tmp_path / "routing_state.json"

    class RecordingBackend(FakeBackend):
        def set_default_output_ids(self, targets):
            assert state_path.exists()
            super().set_default_output_ids(targets)

    rec_backend = RecordingBackend(endpoints, {0: spk_id, 1: spk_id, 2: hp_id}, cable_vm=(0.35, True))
    router = AutoRouter(rec_backend, state_path, spawn_watchdog=False)
    cable = detect_cable(sources, outputs, endpoints)

    router.engage(cable, outputs[2])
    saved = json.loads(state_path.read_text(encoding="utf-8"))
    assert saved["roles"] == {
        "0": {"id": spk_id, "name": "Speakers (Realtek(R) Audio)"},
        "1": {"id": spk_id, "name": "Speakers (Realtek(R) Audio)"},
        "2": {"id": hp_id, "name": "Headphones (USB Audio)"},
    }
    assert rec_backend.defaults == {0: cable_id, 1: cable_id, 2: cable_id}
    assert rec_backend.volumes[cable_id] == (1.0, False)

    result = router.restore()
    assert result.restored is True
    assert result.fallback_used is False
    assert "Speakers (Realtek(R) Audio)" in result.message
    assert "Headphones (USB Audio)" in result.message
    assert rec_backend.defaults == {0: spk_id, 1: spk_id, 2: hp_id}
    assert rec_backend.volumes[cable_id] == (0.35, True)
    assert not state_path.exists()


def test_engage_replaces_already_stuck_cable_role_with_real_output(tmp_path: Path):
    endpoints, sources, outputs, cable_id, spk_id, _ = make_fixture_devices()
    # Role 2 (eCommunications) was previously stuck on CABLE Input
    backend = FakeBackend(endpoints, {0: spk_id, 1: spk_id, 2: cable_id})
    router = AutoRouter(backend, tmp_path / "routing_state.json", spawn_watchdog=False)
    cable = detect_cable(sources, outputs, endpoints)

    router.engage(cable, outputs[2])  # Speakers
    assert backend.defaults == {0: cable_id, 1: cable_id, 2: cable_id}
    res = router.restore()
    assert res.restored is True
    assert backend.defaults == {0: spk_id, 1: spk_id, 2: spk_id}


def test_user_changed_default_meanwhile_is_preserved(tmp_path: Path):
    endpoints, sources, outputs, cable_id, spk_id, hp_id = make_fixture_devices()
    backend = FakeBackend(endpoints, {0: spk_id, 1: spk_id, 2: spk_id})
    state_path = tmp_path / "routing_state.json"
    router = AutoRouter(backend, state_path, spawn_watchdog=False)
    cable = detect_cable(sources, outputs, endpoints)

    router.engage(cable, outputs[2])
    # User manually switches eCommunications (2) to Headphones while KEYSHIFT is running.
    backend.defaults[2] = hp_id

    result = router.restore()
    assert result.restored is True
    assert backend.defaults == {0: spk_id, 1: spk_id, 2: hp_id}
    assert not state_path.exists()


def test_engage_failure_cleans_up_state(tmp_path: Path):
    endpoints, sources, outputs, _, spk_id, _ = make_fixture_devices()
    backend = FakeBackend(endpoints, {0: spk_id, 1: spk_id, 2: spk_id})
    backend.fail_on_set = True
    state_path = tmp_path / "routing_state.json"
    router = AutoRouter(backend, state_path, spawn_watchdog=False)
    cable = detect_cable(sources, outputs, endpoints)

    with pytest.raises(OSError):
        router.engage(cable, outputs[2])
    assert not state_path.exists()
    assert backend.defaults == {0: spk_id, 1: spk_id, 2: spk_id}


def test_startup_recovery_respects_live_owner_and_restores_dead_owner(tmp_path: Path):
    endpoints, _, _, cable_id, spk_id, _ = make_fixture_devices()
    backend = FakeBackend(endpoints, {0: cable_id, 1: cable_id, 2: cable_id})
    state_path = tmp_path / "routing_state.json"
    state_path.write_text(json.dumps({
        "roles": {
            "0": {"id": spk_id, "name": "Speakers (Realtek(R) Audio)"},
            "1": {"id": spk_id, "name": "Speakers (Realtek(R) Audio)"},
            "2": {"id": spk_id, "name": "Speakers (Realtek(R) Audio)"},
        },
        "cable_id": cable_id,
        "pid": 999999,
        "proc_created": 12345,
    }), encoding="utf-8")

    # Live owner must NOT be disturbed
    live_router = AutoRouter(backend, state_path, spawn_watchdog=False, is_pid_alive_fn=lambda _p, _c: True)
    assert live_router.recover_on_launch().restored is False
    assert state_path.exists()
    assert backend.defaults == {0: cable_id, 1: cable_id, 2: cable_id}

    # Dead owner triggers recovery + deletes state file
    dead_router = AutoRouter(backend, state_path, spawn_watchdog=False, is_pid_alive_fn=lambda _p, _c: False)
    res = dead_router.recover_on_launch()
    assert res.restored is True
    assert res.message == "Your output was restored to: Speakers (Realtek(R) Audio)"
    assert backend.defaults == {0: spk_id, 1: spk_id, 2: spk_id}
    assert not state_path.exists()


def test_crash_recovery_falls_back_if_saved_endpoint_unplugged(tmp_path: Path):
    endpoints, _, _, cable_id, spk_id, hp_id = make_fixture_devices()
    remaining = [ep for ep in endpoints if ep.id != spk_id]
    backend = FakeBackend(remaining, {0: cable_id, 1: cable_id, 2: cable_id})
    state_path = tmp_path / "routing_state.json"
    state_path.write_text(json.dumps({
        "roles": {
            "0": {"id": spk_id, "name": "Speakers (Realtek(R) Audio)"},
            "1": {"id": spk_id, "name": "Speakers (Realtek(R) Audio)"},
            "2": {"id": spk_id, "name": "Speakers (Realtek(R) Audio)"},
        },
        "cable_id": cable_id,
    }), encoding="utf-8")

    router = AutoRouter(backend, state_path, spawn_watchdog=False)
    res = router.recover_on_launch()
    assert res.restored is True
    assert res.fallback_used is True
    assert "Headphones (USB Audio)" in res.message
    assert backend.defaults == {0: hp_id, 1: hp_id, 2: hp_id}
    assert not state_path.exists()


def test_exit_hooks_restore_on_exception_and_signals(tmp_path: Path):
    endpoints, sources, outputs, cable_id, spk_id, _ = make_fixture_devices()
    backend = FakeBackend(endpoints, {0: spk_id, 1: spk_id, 2: spk_id})
    router = AutoRouter(backend, tmp_path / "routing_state.json", spawn_watchdog=False)
    cable = detect_cable(sources, outputs, endpoints)

    prev_sys = sys.excepthook
    prev_thr = threading.excepthook
    try:
        threading.excepthook = lambda _args: None
        install_exit_hooks(router, app=None)
        router.engage(cable, outputs[2])
        assert backend.defaults == {0: cable_id, 1: cable_id, 2: cable_id}
        # Simulate unhandled exception hook
        try:
            raise RuntimeError("boom")
        except RuntimeError as exc:
            sys.excepthook(type(exc), exc, exc.__traceback__)
        assert backend.defaults == {0: spk_id, 1: spk_id, 2: spk_id}

        # Simulate thread unhandled exception hook
        router.engage(cable, outputs[2])
        t_exc = RuntimeError("thread boom")
        threading.excepthook(threading.ExceptHookArgs((RuntimeError, t_exc, None, threading.current_thread())))
        assert backend.defaults == {0: spk_id, 1: spk_id, 2: spk_id}
    finally:
        sys.excepthook = prev_sys
        threading.excepthook = prev_thr


def test_watchdog_restores_when_parent_killed_and_exits_when_clean(tmp_path: Path):
    endpoints, _, _, cable_id, spk_id, _ = make_fixture_devices()
    backend = FakeBackend(endpoints, {0: cable_id, 1: cable_id, 2: cable_id})
    state_path = tmp_path / "routing_state.json"

    # Case 1: parent exits normally / already deleted state_path -> watchdog exits False without restoring
    proc_clean = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.2)"])
    assert run_watchdog(proc_clean.pid, state_path, backend=backend, poll_ms=50) is False
    proc_clean.wait(timeout=5)
    assert backend.defaults == {0: cable_id, 1: cable_id, 2: cable_id}

    # Case 2: parent is force-killed while state_path exists -> watchdog restores and deletes state_path
    state_path.write_text(json.dumps({
        "roles": {
            "0": {"id": spk_id, "name": "Speakers (Realtek(R) Audio)"},
            "1": {"id": spk_id, "name": "Speakers (Realtek(R) Audio)"},
            "2": {"id": spk_id, "name": "Speakers (Realtek(R) Audio)"},
        },
        "cable_id": cable_id,
    }), encoding="utf-8")
    proc_victim = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    proc_victim.kill()
    proc_victim.wait(timeout=5)

    assert run_watchdog(proc_victim.pid, state_path, backend=backend, poll_ms=50) is True
    assert backend.defaults == {0: spk_id, 1: spk_id, 2: spk_id}
    assert not state_path.exists()


def test_guard_refuses_cable_output(tmp_path: Path):
    endpoints, sources, outputs, _, spk_id, _ = make_fixture_devices()
    backend = FakeBackend(endpoints, {0: spk_id, 1: spk_id, 2: spk_id})
    state_path = tmp_path / "routing_state.json"
    router = AutoRouter(backend, state_path, spawn_watchdog=False)
    cable = detect_cable(sources, outputs, endpoints)

    with pytest.raises(ValueError, match="virtual cable"):
        guard_output_not_cable(outputs[0], cable)
    with pytest.raises(ValueError):
        router.engage(cable, outputs[1])
    with pytest.raises(ValueError, match="virtual cable"):
        router.engage(cable, outputs[0])
    assert not state_path.exists()
    assert backend.defaults == {0: spk_id, 1: spk_id, 2: spk_id}


def test_same_endpoint_id_feedback_guard():
    a = Device(1, "Source [Loopback]", 48000, 2, False, "{same}")
    b = Device(2, "Different Label", 48000, 2, False, "{same}")
    with pytest.raises(ValueError, match="Volume mixer"):
        guard(a, b)


def test_stop_on_device_removal(monkeypatch, tmp_path: Path):
    endpoints, sources, outputs, cable_id, spk_id, hp_id = make_fixture_devices()
    backend = FakeBackend(endpoints, {0: spk_id, 1: spk_id, 2: spk_id})
    state_path = tmp_path / "routing_state.json"
    router = AutoRouter(backend, state_path, spawn_watchdog=False)
    cable = detect_cable(sources, outputs, endpoints)
    real_out = outputs[3]

    router.engage(cable, real_out)
    assert backend.defaults[0] == cable_id

    class FakeLoopbackStream:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def is_active(self): return True
        def get_input_latency(self): return 0.01
        def get_read_available(self): return 0

    class FakePyAudio:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def get_device_info_by_index(self, idx):
            return {"isLoopbackDevice": True, "name": cable.loopback.name}
        def open(self, **kwargs):
            return FakeLoopbackStream()

    class FakeSink:
        active = True
        latency = 0.01
        def __init__(self, **kwargs): pass
        def __enter__(self): return self
        def __exit__(self, *args): pass

    import src.keyshift.engine.live as live_mod
    monkeypatch.setattr(live_mod.pa, "PyAudio", FakePyAudio)
    monkeypatch.setattr(live_mod.sd, "_StreamBase", FakeSink)
    monkeypatch.setattr(live_mod.sd, "query_devices", lambda idx, kind=None: {"name": real_out.name})

    watch = router.make_device_watch(real_out)
    assert watch() is True
    backend.endpoints = [ep for ep in backend.endpoints if ep.id != hp_id]
    assert watch() is False

    checks = iter([False])
    engine = LiveEngine(
        cable.loopback, real_out, 400,
        on_stop=router.restore,
        device_check=lambda: next(checks, False),
    )
    engine.start()
    engine.thread.join(timeout=3.0)
    assert not engine.thread.is_alive()
    assert "disconnected" in engine.error.lower()
    assert backend.defaults == {0: spk_id, 1: spk_id, 2: spk_id}
    assert not state_path.exists()


def test_window_auto_route_recovery_notice_and_no_cable_ui(tmp_path: Path):
    app = QApplication.instance() or QApplication([])
    endpoints, sources, outputs, cable_id, spk_id, _ = make_fixture_devices()
    backend = FakeBackend(endpoints, {0: cable_id, 1: cable_id, 2: cable_id})
    state_path = tmp_path / "routing_state.json"
    state_path.write_text(json.dumps({
        "roles": {
            "0": {"id": spk_id, "name": "Speakers (Realtek(R) Audio)"},
            "1": {"id": spk_id, "name": "Speakers (Realtek(R) Audio)"},
            "2": {"id": spk_id, "name": "Speakers (Realtek(R) Audio)"},
        },
        "cable_id": cable_id,
    }), encoding="utf-8")
    router = AutoRouter(backend, state_path, spawn_watchdog=False)

    win = Window(
        settings_path=tmp_path / "settings.json",
        router=router,
        enumerator=lambda _force: (sources, outputs),
        enable_media=False,
    )
    try:
        assert backend.defaults == {0: spk_id, 1: spk_id, 2: spk_id}
        assert not state_path.exists()
        assert win.message.text() == "Your output was restored to: Speakers (Realtek(R) Audio)"
        assert not win.message.isHidden()
        assert win.auto_route.isChecked() is True
        assert win.auto_route.isEnabled() is True
        assert win.no_cable_card.isHidden() is True
        listed_outputs = [win.sink.itemData(i).key for i in range(win.sink.count())]
        assert all("cable" not in k for k in listed_outputs)
    finally:
        win.close()

    no_cable_endpoints = [ep for ep in endpoints if "cable" not in ep.name.lower()]
    no_cable_src = [d for d in sources if "cable" not in d.key]
    no_cable_out = [d for d in outputs if "cable" not in d.key]
    win2 = Window(
        settings_path=tmp_path / "settings2.json",
        router=AutoRouter(FakeBackend(no_cable_endpoints, {0: spk_id}), tmp_path / "r2.json", spawn_watchdog=False),
        enumerator=lambda _force: (no_cable_src, no_cable_out),
        enable_media=False,
    )
    try:
        assert win2.auto_route.isChecked() is False
        assert win2.auto_route.isEnabled() is False
        assert win2.no_cable_card.isHidden() is False
    finally:
        win2.close()
