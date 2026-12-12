"""Windows default-output routing with atomic state, crash recovery, and watchdog."""

from collections.abc import Callable
import ctypes
from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
from threading import Lock
import uuid

from .devices import Device, guard
from .watchdog import (
    ROLES, Endpoint, RecoveryResult, WindowsRoutingBackend,
    get_process_creation_time, is_cable_name, is_pid_alive, safe_restore_from_state,
)

log = logging.getLogger(__name__)

VBCABLE_URL = "https://vb-audio.com/Cable/"


@dataclass(frozen=True)
class CableRoute:
    loopback: Device
    output: Device
    endpoint: Endpoint


def detect_cable(
    sources: list[Device],
    outputs: list[Device],
    endpoints: list[Endpoint] | None = None,
) -> CableRoute | None:
    """Locate VB-Cable ('CABLE Input') across WASAPI loopback, playback, and MMDevice."""
    def score(name: str) -> tuple[int, int]:
        low = name.casefold()
        if "cable input" in low and "16ch" not in low:
            return (0, len(low))
        if "cable" in low and "16ch" not in low:
            return (1, len(low))
        return (2, len(low))

    loopbacks = sorted((d for d in sources if is_cable_name(d.key)), key=lambda d: score(d.key))
    for loopback in loopbacks:
        out = next((d for d in outputs if d.key == loopback.key), None)
        if not out:
            continue
        if endpoints is not None:
            endpoint = next(
                (ep for ep in endpoints if ep.id == out.endpoint_id or ep.name.casefold() == out.key),
                None,
            )
            if not endpoint:
                continue
        else:
            endpoint = Endpoint(out.endpoint_id or out.name, out.name)
        return CableRoute(loopback, out, endpoint)
    return None


def guard_output_not_cable(output: Device, cable: CableRoute | None = None) -> None:
    """Refuse to route KEYSHIFT's shifted playback back into a virtual cable."""
    if is_cable_name(output.key) or (cable and output.endpoint_id and output.endpoint_id == cable.endpoint.id):
        raise ValueError("Output device cannot be a virtual cable. Choose speakers or headphones.")


def default_state_path() -> Path:
    return Path(os.getenv("LOCALAPPDATA", Path.home())) / "KEYSHIFT" / "routing_state.json"


def _python_for_watchdog() -> str:
    base = Path(getattr(sys, "_base_executable", sys.executable))
    for candidate in (base, Path(sys.executable)):
        if candidate.name.lower() == "python.exe":
            pyw = candidate.with_name("pythonw.exe")
            if pyw.exists():
                return str(pyw)
        if candidate.exists():
            return str(candidate)
    return sys.executable


class AutoRouter:
    """Persists and switches Windows default audio output with watchdog + crash recovery."""

    def __init__(
        self,
        backend=None,
        state_path: Path | None = None,
        spawn_watchdog: bool = True,
        is_pid_alive_fn: Callable[[int, int | None], bool] = is_pid_alive,
    ):
        self.backend = backend or WindowsRoutingBackend()
        self.state_path = state_path or default_state_path()
        self.spawn_watchdog = spawn_watchdog
        self._is_pid_alive = is_pid_alive_fn
        self._lock = Lock()
        self._active_state: dict | None = None
        self._watchdog_proc: subprocess.Popen | None = None
        self._stop_event_handle: int | None = None
        self.last_recovery: RecoveryResult | None = None

    def _write_state(self, payload: dict) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        os.replace(tmp, self.state_path)

    def _delete_state(self) -> None:
        try:
            self.state_path.unlink(missing_ok=True)
        except OSError as exc:
            log.warning("Could not remove routing state %s: %s", self.state_path, exc)

    def _start_watchdog(self) -> None:
        if not self.spawn_watchdog or os.name != "nt":
            return
        event_name = f"Local\\KEYSHIFT_WD_{os.getpid()}_{uuid.uuid4().hex[:8]}"
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.CreateEventW(None, True, False, event_name)
        self._stop_event_handle = handle or None

        src_root = str(Path(__file__).resolve().parents[2])
        env = os.environ.copy()
        existing_pp = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = f"{src_root}{os.pathsep}{existing_pp}" if existing_pp else src_root

        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        cmd = [
            _python_for_watchdog(), "-m", "keyshift.engine.watchdog",
            str(os.getpid()), str(self.state_path), event_name if handle else "",
        ]
        self._watchdog_proc = subprocess.Popen(
            cmd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
            close_fds=True,
        )

    def _stop_watchdog(self) -> None:
        handle = self._stop_event_handle
        proc = self._watchdog_proc
        self._stop_event_handle = None
        self._watchdog_proc = None
        if handle and os.name == "nt":
            kernel32 = ctypes.windll.kernel32
            try:
                kernel32.SetEvent(handle)
            finally:
                kernel32.CloseHandle(handle)
        if proc is not None:
            try:
                proc.wait(timeout=1.5)
            except subprocess.TimeoutExpired:
                proc.terminate()

    def _default_outputs_map(self) -> dict[int, Endpoint]:
        if hasattr(self.backend, "get_default_outputs"):
            return self.backend.get_default_outputs()
        by_id = {ep.id: ep for ep in self.backend.list_render_endpoints()}
        return {
            role: by_id.get(ep_id, Endpoint(ep_id, ep_id))
            for role, ep_id in self.backend.get_default_output_ids().items()
        }

    def recover_on_launch(self) -> RecoveryResult:
        """Restore defaults from leftover state if no live KEYSHIFT process owns it."""
        with self._lock:
            if not self.state_path.exists():
                return RecoveryResult(False, [], False, "")
            try:
                data = json.loads(self.state_path.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    self._delete_state()
                    return RecoveryResult(False, [], False, "")
                owner_pid = data.get("pid")
                proc_created = data.get("proc_created")
                if owner_pid and int(owner_pid) != os.getpid():
                    if self._is_pid_alive(int(owner_pid), int(proc_created) if proc_created else None):
                        return RecoveryResult(False, [], False, "")
                result = safe_restore_from_state(self.backend, data)
                self._delete_state()
                if result.restored:
                    self.last_recovery = result
                return result
            except Exception as exc:
                log.warning("Crash-recovery routing restore failed: %s", exc)
                self._delete_state()
                return RecoveryResult(False, [], False, "")

    def engage(self, cable: CableRoute, output: Device) -> None:
        """Validate endpoints, persist all 3 roles + names atomically, switch default, and start watchdog."""
        guard(cable.loopback, output)
        guard_output_not_cable(output, cable)
        if output.endpoint_id and not self.backend.is_endpoint_active(output.endpoint_id):
            raise RuntimeError("Selected output device is no longer connected.")
        with self._lock:
            self.last_recovery = None
            originals = self._default_outputs_map()
            real_ep = Endpoint(output.endpoint_id, output.name) if output.endpoint_id else None
            if real_ep is None:
                real_ep = next(
                    (
                        ep for ep in self.backend.list_render_endpoints()
                        if ep.id != cable.endpoint.id and not is_cable_name(ep.name)
                        and ep.name.casefold() == output.key
                    ),
                    None,
                )
            for role, ep in list(originals.items()):
                if ep.id == cable.endpoint.id or is_cable_name(ep.name):
                    if real_ep is not None:
                        originals[role] = real_ep
            cable_audio = None
            cable_changed = False
            if hasattr(self.backend, "get_endpoint_volume_mute"):
                vm = self.backend.get_endpoint_volume_mute(cable.endpoint.id)
                if vm is not None:
                    vol, mute = vm
                    cable_changed = bool(mute or vol < 0.99)
                    cable_audio = {"volume": vol, "mute": mute, "changed": cable_changed}

            payload = {
                "roles": {
                    str(role): {"id": ep.id, "name": ep.name}
                    for role, ep in originals.items()
                },
                "cable_id": cable.endpoint.id,
                "cable_name": cable.endpoint.name,
                "cable_audio": cable_audio,
                "pid": os.getpid(),
                "proc_created": get_process_creation_time(os.getpid()),
            }
            self._write_state(payload)
            try:
                self.backend.set_default_output_ids(cable.endpoint.id)
                if cable_changed and hasattr(self.backend, "set_endpoint_volume_mute"):
                    self.backend.set_endpoint_volume_mute(cable.endpoint.id, 1.0, False)
                self._active_state = payload
                self._start_watchdog()
            except Exception:
                try:
                    safe_restore_from_state(self.backend, payload)
                finally:
                    self._active_state = None
                    self._delete_state()
                    self._stop_watchdog()
                raise

    def restore(self) -> RecoveryResult:
        """Safely restore saved roles, delete routing_state.json, and stop watchdog."""
        with self._lock:
            state = self._active_state
            if state is None and self.state_path.exists():
                try:
                    loaded = json.loads(self.state_path.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        state = loaded
                except Exception as exc:
                    log.warning("Could not read saved routing state: %s", exc)
            if not state:
                self._delete_state()
                self._stop_watchdog()
                return RecoveryResult(False, [], False, "")
            try:
                result = safe_restore_from_state(self.backend, state)
                if result.restored:
                    self.last_recovery = result
                return result
            finally:
                self._active_state = None
                self._delete_state()
                self._stop_watchdog()

    def consume_recovery(self) -> RecoveryResult | None:
        with self._lock:
            res = self.last_recovery
            self.last_recovery = None
            return res

    def make_device_watch(self, output: Device) -> Callable[[], bool]:
        """Return a periodic predicate verifying the explicit real output is still present."""
        endpoint_id = output.endpoint_id
        if not endpoint_id:
            return lambda: True
        return lambda: self.backend.is_endpoint_active(endpoint_id)
