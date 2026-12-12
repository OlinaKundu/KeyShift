"""Use WASAPI render names across two independent PortAudio enumerations."""

from dataclasses import dataclass
import re

import pyaudiowpatch as pa
import sounddevice as sd

from .watchdog import WindowsRoutingBackend, is_cable_name


@dataclass(frozen=True)
class Device:
    index: int
    name: str
    rate: int
    channels: int
    default: bool = False
    endpoint_id: str = ""

    @property
    def key(self) -> str:
        return re.sub(r"\s*\[loopback\]\s*$", "", self.name, flags=re.I).strip().casefold()


def guard(source: Device, output: Device) -> None:
    """Reject the same render endpoint even when PortAudio indices differ."""
    same_id = bool(source.endpoint_id and output.endpoint_id and source.endpoint_id == output.endpoint_id)
    if not source.key or not output.key or source.key == output.key or same_id:
        raise ValueError(
            "Choose different endpoints to avoid feedback. In Windows Settings > System > "
            "Sound > Volume mixer, set Spotify’s output to CABLE Input. Select its loopback "
            "here and send KEYSHIFT to your speakers or headphones."
        )


def enumerate_devices(refresh: bool = False) -> tuple[list[Device], list[Device]]:
    """Refresh the PortAudio cache only when all app streams are closed."""
    if refresh:
        sd._terminate()
        sd._initialize()
    try:
        endpoint_by_name = {
            ep.name.casefold(): ep.id
            for ep in WindowsRoutingBackend().list_render_endpoints()
            if ep.name
        }
    except OSError:
        endpoint_by_name = {}

    with pa.PyAudio() as api:
        host = api.get_host_api_info_by_type(pa.paWASAPI)
        default = host["defaultOutputDevice"]
        default_name = api.get_device_info_by_index(default)["name"] if default >= 0 else ""
        sources = []
        for d in api.get_loopback_device_info_generator():
            base = re.sub(r"\s*\[loopback\]\s*$", "", d["name"], flags=re.I).strip().casefold()
            sources.append(Device(
                d["index"], d["name"], int(d["defaultSampleRate"]),
                d["maxInputChannels"], d["name"] == default_name + " [Loopback]",
                endpoint_by_name.get(base, ""),
            ))
    hosts = sd.query_hostapis()
    outputs = []
    for i, d in enumerate(sd.query_devices()):
        host = hosts[d["hostapi"]]
        if host["name"] == "Windows WASAPI" and d["max_output_channels"]:
            outputs.append(Device(
                i, d["name"], int(d["default_samplerate"]),
                min(2, d["max_output_channels"]), i == host["default_output_device"],
                endpoint_by_name.get(d["name"].strip().casefold(), ""),
            ))
    return sources, outputs
