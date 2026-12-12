"""Standalone stdlib-only Windows audio restore and parent-process watchdog."""

from contextlib import contextmanager
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import sys
import time
import uuid

log = logging.getLogger(__name__)

ROLES = (0, 1, 2)  # eConsole, eMultimedia, eCommunications
ROLE_NAMES = {0: "eConsole", 1: "eMultimedia", 2: "eCommunications"}

_CLSCTX_ALL = 23
_STGM_READ = 0
_E_RENDER = 0
_DEVICE_STATE_ACTIVE = 1
_RPC_E_CHANGED_MODE = -2147417850

_SYNCHRONIZE = 0x00100000
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_EVENT_MODIFY_STATE = 0x0002
_STILL_ACTIVE = 259
_WAIT_OBJECT_0 = 0
_WAIT_TIMEOUT = 0x00000102
_WAIT_FAILED = 0xFFFFFFFF


@dataclass(frozen=True)
class Endpoint:
    id: str
    name: str


@dataclass(frozen=True)
class RecoveryResult:
    restored: bool
    device_names: list[str]
    fallback_used: bool
    message: str


def is_cable_name(name: str) -> bool:
    """Match VB-Audio Virtual Cable render/loopback names."""
    low = name.casefold()
    return "vb-audio virtual cable" in low or "cable input" in low or "cable in 16ch" in low


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]

    @classmethod
    def from_str(cls, text: str) -> "_GUID":
        value = uuid.UUID(text)
        tail = (ctypes.c_ubyte * 8).from_buffer_copy(value.bytes[8:])
        return cls(value.time_low, value.time_mid, value.time_hi_version, tail)


class _PROPERTYKEY(ctypes.Structure):
    _fields_ = [("fmtid", _GUID), ("pid", wintypes.DWORD)]


class _PROPVARIANT(ctypes.Structure):
    _fields_ = [
        ("vt", wintypes.WORD),
        ("wReserved1", wintypes.WORD),
        ("wReserved2", wintypes.WORD),
        ("wReserved3", wintypes.WORD),
        ("pwszVal", ctypes.c_wchar_p),
        ("pad", ctypes.c_void_p),
    ]


class _FILETIME(ctypes.Structure):
    _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]


_CLSID_MMDEVICE_ENUMERATOR = _GUID.from_str("{BCDE0395-E52F-467C-8E3D-C4579291692E}")
_IID_IMMDEVICE_ENUMERATOR = _GUID.from_str("{A95664D2-9614-4F35-A746-DE8DB63617E6}")
_CLSID_POLICY_CONFIG = _GUID.from_str("{870AF99C-171D-4F9E-AF0D-E63DF40C2BC9}")
_IID_IPOLICY_CONFIG = _GUID.from_str("{F8679F50-850A-41CF-9C72-430F290290C8}")
_IID_IAUDIO_ENDPOINT_VOLUME = _GUID.from_str("{5CDF2C82-841E-4546-9722-0CF74078229A}")
_PKEY_FRIENDLY_NAME = _PROPERTYKEY(_GUID.from_str("{A45C254E-DF1C-4EFD-8020-67D146A850E0}"), 14)


def _vcall(obj: ctypes.c_void_p, index: int, restype, *argtypes):
    vtbl = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    return ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)(vtbl[index])


def _release(obj: ctypes.c_void_p | None) -> None:
    if obj and obj.value:
        _vcall(obj, 2, wintypes.ULONG)(obj)


@contextmanager
def _com_scope():
    ole32 = ctypes.windll.ole32
    co_init = ole32.CoInitializeEx
    co_init.restype = ctypes.c_long
    hr = co_init(None, 2)  # Prefer STA (matches PortAudio/Qt), accept existing mode.
    if hr not in (0, 1, _RPC_E_CHANGED_MODE):
        raise ctypes.WinError(hr)
    try:
        yield ctypes.oledll.ole32
    finally:
        if hr in (0, 1):
            ole32.CoUninitialize()


class WindowsRoutingBackend:
    """Thin COM wrapper around IMMDeviceEnumerator, IPolicyConfig, and IAudioEndpointVolume."""

    def _create_enumerator(self, ole32) -> ctypes.c_void_p:
        enum = ctypes.c_void_p()
        ole32.CoCreateInstance(
            ctypes.byref(_CLSID_MMDEVICE_ENUMERATOR), None, _CLSCTX_ALL,
            ctypes.byref(_IID_IMMDEVICE_ENUMERATOR), ctypes.byref(enum),
        )
        return enum

    def _read_endpoint(self, ole32, dev: ctypes.c_void_p) -> Endpoint:
        id_ptr = ctypes.c_wchar_p()
        _vcall(dev, 5, ctypes.HRESULT, ctypes.POINTER(ctypes.c_wchar_p))(dev, ctypes.byref(id_ptr))
        dev_id = id_ptr.value or ""
        ole32.CoTaskMemFree(id_ptr)
        store = ctypes.c_void_p()
        _vcall(dev, 4, ctypes.HRESULT, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p))(
            dev, _STGM_READ, ctypes.byref(store)
        )
        pv = _PROPVARIANT()
        try:
            _vcall(store, 5, ctypes.HRESULT, ctypes.POINTER(_PROPERTYKEY), ctypes.POINTER(_PROPVARIANT))(
                store, ctypes.byref(_PKEY_FRIENDLY_NAME), ctypes.byref(pv)
            )
            name = pv.pwszVal if pv.vt == 31 and pv.pwszVal else ""
        finally:
            ole32.PropVariantClear(ctypes.byref(pv))
            _release(store)
        return Endpoint(dev_id, name)

    def list_render_endpoints(self) -> list[Endpoint]:
        with _com_scope() as ole32:
            enum = self._create_enumerator(ole32)
            coll = ctypes.c_void_p()
            try:
                _vcall(enum, 3, ctypes.HRESULT, ctypes.c_int, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p))(
                    enum, _E_RENDER, _DEVICE_STATE_ACTIVE, ctypes.byref(coll)
                )
                count = wintypes.UINT()
                _vcall(coll, 3, ctypes.HRESULT, ctypes.POINTER(wintypes.UINT))(coll, ctypes.byref(count))
                endpoints = []
                for i in range(count.value):
                    dev = ctypes.c_void_p()
                    _vcall(coll, 4, ctypes.HRESULT, wintypes.UINT, ctypes.POINTER(ctypes.c_void_p))(
                        coll, i, ctypes.byref(dev)
                    )
                    try:
                        endpoints.append(self._read_endpoint(ole32, dev))
                    finally:
                        _release(dev)
                return endpoints
            finally:
                _release(coll)
                _release(enum)

    def get_default_outputs(self) -> dict[int, Endpoint]:
        with _com_scope() as ole32:
            enum = self._create_enumerator(ole32)
            try:
                defaults: dict[int, Endpoint] = {}
                for role in ROLES:
                    dev = ctypes.c_void_p()
                    try:
                        _vcall(enum, 4, ctypes.HRESULT, ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p))(
                            enum, _E_RENDER, role, ctypes.byref(dev)
                        )
                        defaults[role] = self._read_endpoint(ole32, dev)
                    except OSError:
                        continue
                    finally:
                        _release(dev)
                if not defaults:
                    raise RuntimeError("No default Windows playback endpoint found.")
                return defaults
            finally:
                _release(enum)

    def get_default_output_ids(self) -> dict[int, str]:
        return {role: ep.id for role, ep in self.get_default_outputs().items()}

    def set_default_output_ids(self, targets: str | dict[int, str]) -> None:
        role_map = {role: targets for role in ROLES} if isinstance(targets, str) else targets
        with _com_scope() as ole32:
            policy = ctypes.c_void_p()
            ole32.CoCreateInstance(
                ctypes.byref(_CLSID_POLICY_CONFIG), None, _CLSCTX_ALL,
                ctypes.byref(_IID_IPOLICY_CONFIG), ctypes.byref(policy),
            )
            try:
                set_default = _vcall(policy, 13, ctypes.HRESULT, ctypes.c_wchar_p, ctypes.c_int)
                for role, endpoint_id in role_map.items():
                    if endpoint_id:
                        set_default(policy, endpoint_id, role)
            finally:
                _release(policy)

    def is_endpoint_active(self, endpoint_id: str) -> bool:
        if not endpoint_id:
            return False
        return any(ep.id == endpoint_id for ep in self.list_render_endpoints())

    def get_endpoint_volume_mute(self, endpoint_id: str) -> tuple[float, bool] | None:
        if not endpoint_id:
            return None
        with _com_scope() as ole32:
            enum = self._create_enumerator(ole32)
            dev = ctypes.c_void_p()
            ev = ctypes.c_void_p()
            try:
                _vcall(enum, 5, ctypes.HRESULT, ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_void_p))(
                    enum, endpoint_id, ctypes.byref(dev)
                )
                _vcall(dev, 3, ctypes.HRESULT, ctypes.POINTER(_GUID), wintypes.DWORD, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))(
                    dev, ctypes.byref(_IID_IAUDIO_ENDPOINT_VOLUME), _CLSCTX_ALL, None, ctypes.byref(ev)
                )
                vol = ctypes.c_float()
                mute = wintypes.BOOL()
                _vcall(ev, 9, ctypes.HRESULT, ctypes.POINTER(ctypes.c_float))(ev, ctypes.byref(vol))
                _vcall(ev, 15, ctypes.HRESULT, ctypes.POINTER(wintypes.BOOL))(ev, ctypes.byref(mute))
                return float(vol.value), bool(mute.value)
            except OSError:
                return None
            finally:
                _release(ev)
                _release(dev)
                _release(enum)

    def set_endpoint_volume_mute(self, endpoint_id: str, volume: float, mute: bool) -> None:
        if not endpoint_id:
            return
        with _com_scope() as ole32:
            enum = self._create_enumerator(ole32)
            dev = ctypes.c_void_p()
            ev = ctypes.c_void_p()
            try:
                _vcall(enum, 5, ctypes.HRESULT, ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_void_p))(
                    enum, endpoint_id, ctypes.byref(dev)
                )
                _vcall(dev, 3, ctypes.HRESULT, ctypes.POINTER(_GUID), wintypes.DWORD, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))(
                    dev, ctypes.byref(_IID_IAUDIO_ENDPOINT_VOLUME), _CLSCTX_ALL, None, ctypes.byref(ev)
                )
                clamped = max(0.0, min(1.0, float(volume)))
                _vcall(ev, 7, ctypes.HRESULT, ctypes.c_float, ctypes.c_void_p)(ev, clamped, None)
                _vcall(ev, 14, ctypes.HRESULT, wintypes.BOOL, ctypes.c_void_p)(ev, bool(mute), None)
            except OSError as exc:
                log.warning("Could not restore endpoint volume/mute for %s: %s", endpoint_id, exc)
            finally:
                _release(ev)
                _release(dev)
                _release(enum)


def get_process_creation_time(pid: int) -> int:
    """Return Windows FILETIME integer of process creation, or 0 if unavailable."""
    if os.name != "nt" or pid <= 0:
        return 0
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return 0
    try:
        c_ft, e_ft, k_ft, u_ft = _FILETIME(), _FILETIME(), _FILETIME(), _FILETIME()
        if not kernel32.GetProcessTimes(handle, ctypes.byref(c_ft), ctypes.byref(e_ft), ctypes.byref(k_ft), ctypes.byref(u_ft)):
            return 0
        return (int(c_ft.dwHighDateTime) << 32) | int(c_ft.dwLowDateTime)
    finally:
        kernel32.CloseHandle(handle)


def is_pid_alive(pid: int, expected_created: int | None = None) -> bool:
    """Return True if pid is alive and (when provided) matches its creation FILETIME."""
    if pid <= 0:
        return False
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return False
    try:
        code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return False
        if code.value != _STILL_ACTIVE:
            return False
        if expected_created:
            actual = get_process_creation_time(pid)
            if actual and actual != expected_created:
                return False
        return True
    finally:
        kernel32.CloseHandle(handle)


def _parse_saved_roles(data: dict) -> dict[int, Endpoint]:
    raw = data.get("roles", {}) if isinstance(data, dict) else {}
    parsed: dict[int, Endpoint] = {}
    for k, v in raw.items():
        try:
            role = int(k)
        except (TypeError, ValueError):
            continue
        if isinstance(v, dict):
            ep_id = str(v.get("id", ""))
            ep_name = str(v.get("name", ""))
        else:
            ep_id = str(v or "")
            ep_name = ""
        if ep_id:
            parsed[role] = Endpoint(ep_id, ep_name)
    return parsed


def safe_restore_from_state(backend, data: dict) -> RecoveryResult:
    """Restore only roles still set to the cable, with missing-device fallback and cable volume restore."""
    roles = _parse_saved_roles(data)
    cable_id = str(data.get("cable_id", "")) if isinstance(data, dict) else ""
    cable_audio = data.get("cable_audio") if isinstance(data, dict) else None

    if not roles:
        return RecoveryResult(False, [], False, "")

    active_list = backend.list_render_endpoints()
    active = {ep.id: ep for ep in active_list}
    current_defaults = backend.get_default_output_ids()
    fallback = next(
        (ep for ep in active_list if ep.id != cable_id and not is_cable_name(ep.name)),
        None,
    )

    to_restore: dict[int, str] = {}
    restored_names: list[str] = []
    fallback_used = False

    for role, saved_ep in roles.items():
        # Rule: only restore a role if its current default is still the cable.
        if cable_id and current_defaults.get(role) not in (None, cable_id):
            continue
        if saved_ep.id in active:
            to_restore[role] = saved_ep.id
            name = active[saved_ep.id].name or saved_ep.name or saved_ep.id
        elif fallback is not None:
            to_restore[role] = fallback.id
            name = fallback.name or fallback.id
            fallback_used = True
        else:
            continue
        if name and name not in restored_names:
            restored_names.append(name)

    if to_restore:
        backend.set_default_output_ids(to_restore)

    if isinstance(cable_audio, dict) and cable_audio.get("changed") and cable_id:
        vol = float(cable_audio.get("volume", 1.0))
        mute = bool(cable_audio.get("mute", False))
        backend.set_endpoint_volume_mute(cable_id, vol, mute)

    if not to_restore:
        return RecoveryResult(False, [], False, "")

    joined = ", ".join(restored_names)
    if fallback_used:
        msg = f"Your output was restored to: {joined} (original device unavailable)"
    else:
        msg = f"Your output was restored to: {joined}"
    return RecoveryResult(True, restored_names, fallback_used, msg)


def _restore_state_file(state_path: Path, backend) -> RecoveryResult:
    if not state_path.exists():
        return RecoveryResult(False, [], False, "")
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        return safe_restore_from_state(backend, data if isinstance(data, dict) else {})
    except Exception as exc:
        log.warning("Watchdog restore failed: %s", exc)
        return RecoveryResult(False, [], False, "")
    finally:
        try:
            state_path.unlink(missing_ok=True)
        except OSError:
            pass


def run_watchdog(
    parent_pid: int,
    state_path: Path,
    event_name: str = "",
    backend=None,
    poll_ms: int = 250,
) -> bool:
    """Wait for parent_pid to exit or stop_event to fire; restore defaults if state_path remains."""
    if not state_path.exists():
        return False

    backend = backend or WindowsRoutingBackend()
    kernel32 = ctypes.windll.kernel32
    proc_handle = kernel32.OpenProcess(_SYNCHRONIZE | _PROCESS_QUERY_LIMITED_INFORMATION, False, int(parent_pid))
    if not proc_handle:
        # Parent already gone; restore immediately if state file still exists.
        if state_path.exists():
            return _restore_state_file(state_path, backend).restored
        return False

    event_handle = None
    if event_name:
        event_handle = kernel32.OpenEventW(_SYNCHRONIZE, False, event_name)

    try:
        handles = (wintypes.HANDLE * (2 if event_handle else 1))(
            proc_handle, *([event_handle] if event_handle else [])
        )
        count = 2 if event_handle else 1
        while True:
            if not state_path.exists():
                return False
            res = kernel32.WaitForMultipleObjects(count, handles, False, int(poll_ms))
            if res == _WAIT_TIMEOUT:
                continue
            if res == _WAIT_OBJECT_0:
                # Parent process exited (normal, crash, or taskkill /F).
                if state_path.exists():
                    return _restore_state_file(state_path, backend).restored
                return False
            if event_handle and res == _WAIT_OBJECT_0 + 1:
                # Parent signaled normal stop.
                return False
            if res == _WAIT_FAILED:
                if state_path.exists() and not is_pid_alive(parent_pid):
                    return _restore_state_file(state_path, backend).restored
                time.sleep(poll_ms / 1000.0)
    finally:
        if event_handle:
            kernel32.CloseHandle(event_handle)
        kernel32.CloseHandle(proc_handle)


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) < 2:
        return 2
    parent_pid = int(args[0])
    state_path = Path(args[1])
    event_name = args[2] if len(args) > 2 else ""
    run_watchdog(parent_pid, state_path, event_name)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
