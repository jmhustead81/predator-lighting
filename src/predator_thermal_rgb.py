"""Temperature lighting for the Acer Predator PO5-655 OEM OpenRGB server."""

import argparse
from contextlib import contextmanager
import ctypes
from dataclasses import dataclass
import http.client
import io
import json
import math
import re
import socket
import struct
import subprocess
import sys
import time


HEADER = struct.Struct("<4sIII")
SDK_VERSION = 3
PORT = 6742
MONITOR_SERVICE_PORT = 46933
GET_MONITOR_DATA = 10
GET_UPDATED_DATA, SET_DEVICE_DATA = 20, 100
MONITOR_PORT = 8085
REQUEST_COUNT, REQUEST_DEVICE, REQUEST_VERSION = 0, 1, 40
DEVICE_LIST_UPDATED, UPDATE_LEDS, UPDATE_MODE = 100, 1050, 1101
AREAS = {f"area{number}": f"AcerDTArea{number} Device" for number in range(1, 6)}
CONTROLLERS = {"global": "AcerDTGlobal Device", **AREAS}
DEVICE_NUMBERS = {name: index for index, name in enumerate(CONTROLLERS.values())}
TEMPERATURE_RANGES = {"gpu": (35, 83), "cpu": (35, 92), "system": (28, 60), "whole_pc": (0, 100)}
HUE_STOPS = [
    (0, (0, 0, 255)),
    (0.25, (0, 255, 255)),
    (0.50, (0, 255, 0)),
    (0.75, (255, 255, 0)),
    (1, (255, 0, 0)),
]
LUMINANCE_WEIGHTS = (0.2126, 0.7152, 0.0722)
COOL_BLUE_INTENSITY = 0.25
SMOOTHING_SECONDS = 16
MINIMUM_UPDATE_SECONDS = 12
SUSTAINED_CHANGE_SECONDS = 6
MINIMUM_TEMPERATURE_CHANGE = {"gpu": 3, "cpu": 4, "system": 2, "whole_pc": 7}
MAXIMUM_STEP_FRACTION = 0.16
ACER_SENSOR_FIELDS = {"cpu": "CPU_TEMPERATURE", "system": "SYS_TEMPERATURE"}


@dataclass
class Mode:
    name: str
    data: bytes
    colors: bytes


@dataclass
class Controller:
    index: int
    name: str
    vendor: str
    active_mode: int
    modes: list[Mode]
    zones: list[str]
    colors: bytes


class LightingConflict(RuntimeError):
    pass


def parse_controller(index, payload):
    data = io.BytesIO(payload)

    def unpack(fmt):
        return struct.unpack(fmt, data.read(struct.calcsize(fmt)))[0]

    def string():
        return data.read(unpack("<H")).rstrip(b"\0").decode("utf-8")

    if unpack("<I") != len(payload):
        raise RuntimeError("The Acer SDK sent a controller record with an invalid size.")
    unpack("<i")  # Controller type.
    name, vendor = string(), string()
    for _ in range(4):
        string()  # Description, version, serial, location.
    mode_count, active_mode = unpack("<H"), unpack("<i")
    modes = []
    for _ in range(mode_count):
        start = data.tell()
        name_of_mode = string()
        data.read(48)  # Twelve four-byte fields in protocol 3.
        mode_colors = data.read(4 * unpack("<H"))
        modes.append(Mode(name_of_mode, payload[start:data.tell()], mode_colors))
    zones = []
    for _ in range(unpack("<H")):
        zones.append(string())
        data.read(16)  # Type and LED limits/count.
        data.read(unpack("<H"))  # Optional matrix map.
    for _ in range(unpack("<H")):
        string()
        data.read(4)
    colors = data.read(4 * unpack("<H"))
    if data.tell() != len(payload) or not 0 <= active_mode < len(modes):
        raise RuntimeError(f"{name} sent an unexpected controller record.")
    return Controller(index, name, vendor, active_mode, modes, zones, colors)


class AcerLighting:
    def __init__(self, connection):
        self.connection = connection

    def send(self, kind, index=0, payload=b""):
        self.connection.sendall(HEADER.pack(b"ORGB", index, kind, len(payload)) + payload)

    def receive_exactly(self, size):
        result = bytearray()
        while len(result) < size:
            chunk = self.connection.recv(size - len(result))
            if not chunk:
                raise ConnectionError("The Acer lighting service closed the connection.")
            result.extend(chunk)
        return result

    def query(self, kind, index=0, payload=b""):
        self.send(kind, index, payload)
        for _ in range(16):
            magic, reply_index, reply_kind, size = HEADER.unpack(self.receive_exactly(HEADER.size))
            if magic != b"ORGB" or size > 1024 * 1024:
                raise RuntimeError("Unexpected reply from the Acer lighting service.")
            body = self.receive_exactly(size)
            if reply_kind == DEVICE_LIST_UPDATED and kind == REQUEST_DEVICE:
                raise RuntimeError("The Acer lighting controller list changed. Run the tool again.")
            if (reply_kind, reply_index) == (kind, index):
                return body
        raise RuntimeError("The Acer lighting service did not return the expected reply.")

    def discover(self):
        request_version = struct.pack("<I", SDK_VERSION)
        version, = struct.unpack("<I", self.query(REQUEST_VERSION, payload=request_version))
        if version != SDK_VERSION:
            raise RuntimeError(f"Expected Acer's OpenRGB SDK v3 on port {PORT}, received v{version}.")
        count, = struct.unpack("<I", self.query(REQUEST_COUNT))
        if count > 32:
            raise RuntimeError(f"Unexpected OpenRGB controller count ({count}).")
        devices = [self.read_device(index) for index in range(count)]
        by_name = {device.name: device for device in devices if device.vendor == "Acer"}
        if any(name not in by_name for name in CONTROLLERS.values()):
            raise RuntimeError("Acer's PO5-655 lighting controllers are unavailable.")
        return {label: by_name[name] for label, name in CONTROLLERS.items()}

    def read_device(self, index):
        request = struct.pack("<I", SDK_VERSION)
        return parse_controller(index, self.query(REQUEST_DEVICE, index, request))

    def mode(self, controller, index):
        mode = controller.modes[index]
        body = struct.pack("<Ii", 8 + len(mode.data), index) + mode.data
        self.send(UPDATE_MODE, controller.index, body)

    def colors(self, controller, colors):
        body = struct.pack("<IH", 6 + len(colors), len(colors) // 4) + colors
        self.send(UPDATE_LEDS, controller.index, body)

    def apply(self, controller, color):
        device = DEVICE_NUMBERS[controller.name]
        setting = {
            "device": device, "effect": "STATIC", "color": "#" + color,
            "colortype": 0, "brightness": 5, "direction": 1, "speed": 3, "duration": 3,
        }
        if device == 0:
            setting["subindex"] = {"0": "STATIC"}
        set_predator_lighting(setting)
        for attempt in range(8):
            state = self.read_device(controller.index)
            if static_color(state) == color:
                return state
            if attempt < 7:
                time.sleep(0.1)
        raise RuntimeError(f"Acer did not report #{color} for {controller.name}.")

    def restore(self, original, last_seen):
        current = self.read_device(original.index)
        if current.name != original.name:
            raise RuntimeError(f"Controller ID for {original.name} changed.")
        if last_seen and state_signature(current) != state_signature(last_seen):
            raise LightingConflict(f"Skipped restoring {original.name} because another app changed its lighting.")
        if original.modes[original.active_mode].name == "Direct":
            self.mode(original, original.active_mode)
            self.colors(original, original.colors)
        else:
            self.colors(original, original.colors)
            self.mode(original, original.active_mode)
        restored = self.read_device(original.index)
        if state_signature(restored) != state_signature(original):
            raise RuntimeError(f"Could not verify restoration of {original.name}.")


@contextmanager
def lighting_session(name="PredatorPO5655ThermalRGB"):
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create_mutex = kernel.CreateMutexW
    create_mutex.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
    create_mutex.restype = ctypes.c_void_p
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = create_mutex(None, False, "Local\\" + name)
    error = ctypes.get_last_error()
    if not handle:
        raise ctypes.WinError(error)
    try:
        if error == 183:
            raise LightingConflict("Another copy of the lighting tool is running.")
        yield
    finally:
        kernel.CloseHandle(handle)


def gpu_temperature():
    out = subprocess.check_output(
        ["nvidia-smi", "--id=0", "--query-gpu=temperature.gpu", "--format=csv,noheader,nounits"],
        text=True, timeout=4, creationflags=subprocess.CREATE_NO_WINDOW,
    )
    return float(out.strip())


def acer_request(operation, parameters, expected_reply):
    payload = json.dumps(parameters, separators=(",", ":")).encode("utf-8")
    request = b"ACER" + struct.pack("<I", operation) + payload
    decoder = json.JSONDecoder()
    response = bytearray()
    deadline = time.monotonic() + 2
    with socket.create_connection(("127.0.0.1", MONITOR_SERVICE_PORT), timeout=2) as connection:
        connection.sendall(request)
        while len(response) < 65536 and time.monotonic() < deadline:
            connection.settimeout(max(0.01, deadline - time.monotonic()))
            chunk = connection.recv(4096)
            if not chunk:
                break
            response.extend(chunk)
            try:
                message, _ = decoder.raw_decode(response.decode("utf-8").lstrip())
            except ValueError:
                continue
            if not isinstance(message, dict) or message.get("request") != expected_reply:
                break
            if str(message.get("result")) != "0":
                raise RuntimeError(f"PredatorSense rejected {expected_reply} ({message.get('result')}).")
            return message.get("data")
    raise RuntimeError(f"PredatorSense did not reply to {expected_reply}.")


def get_predator_lighting():
    saved = acer_request(GET_UPDATED_DATA, {"Function": "LIGHTING"}, "LIGHTING")
    if not isinstance(saved, dict) or saved.get("device") != 0 or not saved.get("effect"):
        raise RuntimeError("PredatorSense did not report its current global effect.")
    return saved


def set_predator_lighting(setting):
    acer_request(SET_DEVICE_DATA, {"Function": "LIGHTING", "Parameter": setting}, "LIGHTING")


def state_signature(controller):
    return controller.active_mode, controller.modes[controller.active_mode].data, controller.colors


def static_color(controller):
    mode = controller.modes[controller.active_mode]
    if mode.name == "STATIC" and len(mode.colors) >= 4:
        return mode.colors[:3].hex().upper()
    return None


def acer_temperatures(sources):
    readings = acer_request(GET_MONITOR_DATA, {}, "GET_MONITOR_DATA")
    if not isinstance(readings, dict):
        raise RuntimeError("PredatorSense did not send a temperature reading.")
    result = {}
    for source in sources:
        value = readings.get(ACER_SENSOR_FIELDS[source])
        if type(value) not in (int, float) or not 0 < value < 115:
            raise RuntimeError(f"PredatorSense did not report a valid {source} temperature.")
        result[source] = float(value)
    return result


def libre_cpu_temperature():
    connection = http.client.HTTPConnection("127.0.0.1", MONITOR_PORT, timeout=2)
    try:
        connection.request("GET", "/data.json")
        response = connection.getresponse()
        if response.status != 200:
            raise RuntimeError(f"Libre Hardware Monitor returned HTTP {response.status}.")
        readings = json.loads(response.read(2 * 1024 * 1024))
    except (OSError, http.client.HTTPException) as error:
        raise RuntimeError(
            "CPU temperature requires Libre Hardware Monitor's web server on 127.0.0.1:8085."
        ) from error
    finally:
        connection.close()

    pending = [readings]
    while pending:
        node = pending.pop()
        pending.extend(node.get("Children", []))
        if node.get("Text") == "CPU Package":
            reading = re.fullmatch(r"\s*(\d+(?:[.,]\d+)?)\s*°\s*C\s*", node.get("Value", ""))
            if reading:
                return float(reading[1].replace(",", "."))
    raise RuntimeError("Libre Hardware Monitor did not report the CPU Package temperature in Celsius.")


def read_temperatures(sources):
    whole_pc_requested = "whole_pc" in sources
    physical_sources = sources | {"cpu", "gpu"} if whole_pc_requested else sources
    readings = {"gpu": gpu_temperature()} if "gpu" in physical_sources else {}
    acer_sources = physical_sources.intersection(ACER_SENSOR_FIELDS)
    if acer_sources:
        try:
            readings.update(acer_temperatures(acer_sources))
        except (OSError, RuntimeError) as error:
            if acer_sources != {"cpu"}:
                raise RuntimeError(f"Could not read PredatorSense temperatures. {error}") from error
            try:
                readings["cpu"] = libre_cpu_temperature()
            except RuntimeError:
                raise RuntimeError(f"Could not read CPU temperature from PredatorSense. {error}") from error
    if whole_pc_requested:
        readings["whole_pc"] = 100 * max(temperature_progress(source, readings[source]) for source in ("cpu", "gpu"))
    return {source: value for source, value in readings.items() if source in sources}


def format_reading(source, value):
    if source == "whole_pc":
        return f"Whole PC {value:.0f}%"
    return f"{source.upper()} {value:.1f} °C"


def temperature_progress(source, temperature):
    valid = 0 <= temperature <= 100 if source == "whole_pc" else 0 < temperature < 115
    if not valid:
        raise RuntimeError(f"{source.upper()} returned an invalid temperature ({temperature}).")
    cool, hot = TEMPERATURE_RANGES[source]
    return max(0.0, min(1.0, (temperature - cool) / (hot - cool)))


def color_for(source, temperature):
    progress = temperature_progress(source, temperature)
    for (low, low_rgb), (high, high_rgb) in zip(HUE_STOPS, HUE_STOPS[1:]):
        if progress <= high:
            fraction = (progress - low) / (high - low)
            hue = [start + (end - start) * fraction for start, end in zip(low_rgb, high_rgb)]
            break

    # Scale RGB together to preserve hue while increasing estimated brightness
    # across colors, including green and yellow, which appear brighter than red at equal intensity.
    dimmest_blue = 255 * LUMINANCE_WEIGHTS[2] * COOL_BLUE_INTENSITY
    brightest_red = 255 * LUMINANCE_WEIGHTS[0]
    brightness = dimmest_blue + (brightest_red - dimmest_blue) * progress
    hue_luminance = sum(channel * weight for channel, weight in zip(hue, LUMINANCE_WEIGHTS))
    scale = min(1.0, brightness / hue_luminance)
    return bytes(round(channel * scale) for channel in hue).hex().upper()


class TemperatureColors:
    def __init__(self):
        self.last_sample = None
        self.last_update = 0.0
        self.filtered = {}
        self.applied_temperature = {}
        self.applied_color = {}
        self.pending_change = {}

    def sample(self, readings, now):
        alpha = 1.0 if self.last_sample is None else -math.expm1(
            -(now - self.last_sample) / SMOOTHING_SECONDS
        )
        self.last_sample = now
        eligible = not self.applied_color or now - self.last_update >= MINIMUM_UPDATE_SECONDS
        updated = False
        for source, reading in readings.items():
            color_for(source, reading)  # Reject invalid measurements before filtering them.
            previous = self.filtered.get(source, reading)
            temperature = previous + alpha * (reading - previous)
            self.filtered[source] = temperature
            cool, hot = TEMPERATURE_RANGES[source]
            target = max(cool, min(hot, temperature))
            if reading <= cool and target - cool <= 0.25:
                target = cool
            if reading >= hot and hot - target <= 0.25:
                target = hot

            sent_at = self.applied_temperature.get(source)
            next_temperature = target
            if sent_at is not None:
                raw_target = max(cool, min(hot, reading))
                raw_difference = raw_target - sent_at
                threshold = MINIMUM_TEMPERATURE_CHANGE[source]
                if raw_target in (cool, hot):
                    threshold = 0.25
                if abs(raw_difference) < threshold:
                    self.pending_change.pop(source, None)
                    continue
                direction = 1 if raw_difference > 0 else -1
                prior_direction, since = self.pending_change.get(source, (0, now))
                if direction != prior_direction:
                    since = now
                    self.pending_change[source] = (direction, since)
                if not eligible or now - since < SUSTAINED_CHANGE_SECONDS:
                    continue

                difference = target - sent_at
                if difference * direction <= 0:
                    continue
                if target not in (cool, hot) and abs(difference) < MINIMUM_TEMPERATURE_CHANGE[source]:
                    continue
                # Send a single smaller change per affected zone. Extra fade frames would
                # each restart the Acer static effect and can cause more visible blinking.
                step_limit = (hot - cool) * MAXIMUM_STEP_FRACTION
                next_temperature = sent_at + max(-step_limit, min(step_limit, difference))
            color = color_for(source, next_temperature)
            if color != self.applied_color.get(source):
                self.applied_temperature[source] = next_temperature
                self.applied_color[source] = color
                updated = True
        if updated:
            self.last_update = now
        return self.applied_color


def show_devices(devices):
    for label, device in devices.items():
        mode = device.modes[device.active_mode].name
        color_report = static_color(device) or ", ".join(
            device.colors[i:i + 3].hex().upper() for i in range(0, len(device.colors), 4)
        )
        print(f"{label:7} {device.name:22} {', '.join(device.zones):12} {mode:12} {color_report}")


def control(lighting, devices, args, stop=None, report_status=None):
    selected = {label: devices[label] for label in args.areas}
    for label, device in selected.items():
        if not any(mode.name == "STATIC" for mode in device.modes):
            raise RuntimeError(f"The Acer SDK does not expose static color control for {label}.")

    original_global = get_predator_lighting()
    changed = {}
    started = time.monotonic()
    previous_report = None
    thermal_colors = TemperatureColors()
    sources = {}
    if args.action == "run":
        sources = dict.fromkeys(selected, "gpu")
        sources.update(dict.fromkeys(args.cpu, "cpu"))
        sources.update(dict.fromkeys(args.system, "system"))
        sources.update(dict.fromkeys(getattr(args, "whole_pc", ()), "whole_pc"))
    if report_status is None:
        report_status = lambda message: print(message, flush=True)

    def wait(seconds):
        if stop is None:
            time.sleep(seconds)
            return False
        return stop.wait(seconds)

    try:
        while stop is None or not stop.is_set():
            if args.action == "run":
                temperatures = read_temperatures(set(sources.values()))
                by_source = thermal_colors.sample(temperatures, time.monotonic())
                colors = {label: by_source[source] for label, source in sources.items()}
                report = "; ".join(
                    f"{format_reading(source, temperature)} -> #{by_source[source]} on "
                    + ", ".join(label for label, assigned in sources.items() if assigned == source)
                    for source, temperature in temperatures.items()
                )
            else:
                colors = dict.fromkeys(selected, args.color.upper())
                report = f"#{args.color.upper()} on {', '.join(selected)}"

            for label, original in selected.items():
                state = lighting.read_device(original.index)
                if state.name != original.name:
                    raise RuntimeError(f"Controller ID for {original.name} changed.")
                prior = changed.get(label)
                if prior and state_signature(state) != state_signature(prior):
                    raise LightingConflict(f"Another app changed {label}. Close its lighting page and retry.")
                if prior and static_color(state) == colors[label]:
                    continue
                changed[label] = None
                changed[label] = lighting.apply(state, colors[label])

            if report != previous_report:
                report_status(report)
                previous_report = report
            if args.action == "preview":
                wait(args.seconds)
                break
            delay = args.interval
            if args.seconds:
                remaining = args.seconds - (time.monotonic() - started)
                if remaining <= delay:
                    wait(max(0, remaining))
                    break
            if wait(delay):
                break
    finally:
        conflict = False
        for label, last_seen in changed.items():
            if label == "global":
                continue
            try:
                lighting.restore(selected[label], last_seen)
            except (OSError, RuntimeError, struct.error) as error:
                conflict |= isinstance(error, LightingConflict)
                message = f"Could not restore {label}. Reapply your PredatorSense lighting preset. {error}"
                if stop is None:
                    print(message, file=sys.stderr)
                else:
                    report_status(message)
        if changed and not conflict:
            try:
                global_state = get_predator_lighting()
                if "global" in changed:
                    last_global = changed["global"]
                    owns_global = last_global is None or (
                        global_state.get("effect") == "STATIC"
                        and global_state.get("color", "").upper() == "#" + static_color(last_global)
                    )
                else:
                    owns_global = global_state == original_global
                if owns_global:
                    set_predator_lighting(original_global)
            except (OSError, RuntimeError, struct.error) as error:
                message = f"Could not restore the PredatorSense preset. {error}"
                if stop is None:
                    print(message, file=sys.stderr)
                else:
                    report_status(message)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    choices = tuple(CONTROLLERS)
    commands = parser.add_subparsers(dest="action", required=True)
    status = commands.add_parser("status", help="Show Acer lighting areas and the live GPU temperature.")
    status.add_argument("--cpu", action="store_true", help="Also read CPU and system temperatures from PredatorSense.")
    preview = commands.add_parser("preview", help="Show a temporary solid color on a lighting area.")
    preview.add_argument("areas", nargs="+", choices=choices)
    preview.add_argument("--color", default="FF00B0", help="Six-digit RGB hex color.")
    preview.add_argument("--seconds", type=float, default=5)
    run = commands.add_parser("run", help="Update LEDs from live temperatures until Ctrl+C.")
    run.add_argument("areas", nargs="*", metavar="AREA", help="Areas driven by GPU temperature. Defaults to global.")
    run.add_argument("--cpu", action="append", choices=choices, default=[], metavar="AREA",
                     help="Drive this area from the CPU temperature. Repeat to assign more areas.")
    run.add_argument("--system", action="append", choices=choices, default=[], metavar="AREA",
                     help="Drive this area from the system temperature. Repeat to assign more areas.")
    run.add_argument("--whole-pc", action="append", choices=choices, default=[], metavar="AREA",
                     help="Drive this area from the warmer component relative to its CPU or GPU range.")
    run.add_argument("--interval", type=float, default=3)
    run.add_argument("--seconds", type=float, default=0, help="Stop and restore after this many seconds.")
    args = parser.parse_args()
    if args.action == "run":
        if any(area not in choices for area in args.areas):
            parser.error(f"Area must be one of {', '.join(choices)}.")
        assignments = [set(areas) for areas in (args.areas, args.cpu, args.system, args.whole_pc)]
        if len(set().union(*assignments)) != sum(map(len, assignments)):
            parser.error("An area can follow one sensor.")
        args.areas = args.areas + args.cpu + args.system + args.whole_pc or ["global"]
    if args.action != "status":
        if "global" in args.areas and len(args.areas) > 1:
            parser.error("Choose either global lighting or individual areas.")
        if args.action == "preview" and (
            not re.fullmatch(r"[0-9a-fA-F]{6}", args.color) or not 1 <= args.seconds <= 30
        ):
            parser.error("Preview requires a 6-digit RGB color and a duration of 1 to 30 seconds.")
        if args.action == "run" and not (2 <= args.interval <= 60 and 0 <= args.seconds < float("inf")):
            parser.error("Use a 2- to 60-second interval and a nonnegative duration.")

    try:
        with socket.create_connection(("127.0.0.1", PORT), timeout=3) as connection:
            lighting = AcerLighting(connection)
            if args.action == "status":
                show_devices(lighting.discover())
                sources = ("gpu", "cpu", "system", "whole_pc") if args.cpu else ("gpu",)
                readings = read_temperatures(set(sources))
                for source in sources:
                    if source == "whole_pc":
                        print(format_reading(source, readings[source]))
                    else:
                        print(f"{source.upper()} temperature: {readings[source]:.1f} C")
            else:
                with lighting_session():
                    control(lighting, lighting.discover(), args)
    except KeyboardInterrupt:
        return 0
    except (OSError, RuntimeError, ValueError, struct.error, subprocess.SubprocessError) as error:
        print(f"Predator thermal lighting: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
