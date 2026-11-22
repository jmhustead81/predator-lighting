"""Windows control panel for the Acer Predator PO5-655 lighting service."""

import ctypes
import json
import os
from pathlib import Path
from queue import Empty, Queue
import re
import socket
import struct
import subprocess
import sys
from threading import Event, Thread
from types import SimpleNamespace
import tkinter as tk
from tkinter import colorchooser, messagebox, ttk

from PIL import Image
from pystray import Icon, Menu, MenuItem

from predator_thermal_rgb import (
    AREAS, PORT, AcerLighting, LightingConflict, color_for, control, format_reading, lighting_session, read_temperatures,
)


TITLE = "Predator Temperature Lighting"
WINDOW_EVENTS = {
    "show": "Local\\PredatorPO5655LightingPanelShow",
    "exit": "Local\\PredatorPO5655LightingPanelExit",
}
ICON_PATH = Path(__file__).with_name("predator_lighting.ico")
PROGRAM = Path(sys.executable if getattr(sys, "frozen", False) else __file__).resolve()
SETTINGS = Path(os.environ["LOCALAPPDATA"]) / "PredatorLighting" / "settings.json"
LEGACY_SETTINGS = PROGRAM.parent.parent / "work" / "predator-lighting" / "settings.json"
SOURCES = ("GPU", "CPU", "System", "Whole PC")
SENSOR_PRESETS = {
    "gpu": ("GPU temperature", "GPU"),
    "cpu": ("CPU temperature", "CPU"),
    "system": ("System temperature", "System"),
}
PRESET_LABELS = {
    "devices": "By device",
    **{key: label for key, (label, _) in SENSOR_PRESETS.items()},
    "solid": "Solid color",
    "off": "Lights off",
    "restore": "PredatorSense",
    "custom": "Individual settings",
}
ACER_AREA_PROFILE = (
    ("CPU cooler fan", "CPU"),
    ("Top front fan", "CPU"),
    ("Bottom front fan", "GPU"),
    ("Rear fan", "GPU"),
    ("Motherboard", "Whole PC"),
)
OFF = "PredatorSense"
PREVIEW_SECONDS = 6
ERRORS = (OSError, RuntimeError, ValueError, struct.error, subprocess.SubprocessError)


def default_profile():
    return {
        "version": 3,
        "preset": "devices",
        "color": "3070FF",
        "layout": "areas",
        "global_source": "GPU",
        "areas": {
            key: {"name": name, "source": source}
            for key, (name, source) in zip(AREAS, ACER_AREA_PROFILE)
        },
    }


def load_profile():
    defaults = default_profile()
    try:
        settings = SETTINGS if SETTINGS.is_file() else LEGACY_SETTINGS
        saved = json.loads(settings.read_text(encoding="utf-8"))
        original_gpu_profile = {
            "layout": "global",
            "global_source": "GPU",
            "areas": {
                key: {"name": f"Area {index}", "source": "GPU"}
                for index, key in enumerate(AREAS, 1)
            },
        }
        if saved == original_gpu_profile:
            return defaults, ""
        saved.setdefault("preset", "custom")
        saved.setdefault("color", defaults["color"])
        if saved["preset"] not in PRESET_LABELS or not re.fullmatch(r"[0-9A-Fa-f]{6}", saved["color"]):
            raise ValueError("Invalid preset")
        if saved["global_source"] == "CPU Package":
            saved["global_source"] = "CPU"
        if saved["layout"] not in ("global", "areas") or saved["global_source"] not in SOURCES:
            raise ValueError("Invalid global profile")
        saved["areas"] = {key: saved["areas"][key] for key in AREAS}
        for key, old_name, new_name in (
            ("area2", "Front fan 1", "Top front fan"),
            ("area3", "Front fan 2", "Bottom front fan"),
        ):
            if saved["areas"][key]["name"] == old_name:
                saved["areas"][key]["name"] = new_name
        for area in saved["areas"].values():
            if area["source"] == "CPU Package":
                area["source"] = "CPU"
            if not isinstance(area["name"], str) or area["source"] not in (*SOURCES, OFF):
                raise ValueError("Invalid area profile")
        return saved, ""
    except FileNotFoundError:
        return defaults, ""
    except (OSError, KeyError, TypeError, ValueError):
        return defaults, "The saved settings could not be read."


def profile_args(profile):
    preset = profile["preset"]
    if preset == "restore":
        return None
    if preset in ("solid", "off"):
        color = "000000" if preset == "off" else profile["color"]
        return SimpleNamespace(action="solid", areas=["global"], color=color, interval=4, seconds=0)
    if preset == "devices":
        assignments = {key: source for key, (_, source) in zip(AREAS, ACER_AREA_PROFILE)}
    elif preset in SENSOR_PRESETS:
        assignments = {"global": SENSOR_PRESETS[preset][1]}
    elif profile["layout"] == "global":
        assignments = {"global": profile["global_source"]}
    else:
        assignments = {
            key: area["source"] for key, area in profile["areas"].items() if area["source"] != OFF
        }
    if not assignments:
        return None
    return SimpleNamespace(
        action="run",
        areas=list(assignments),
        cpu=[key for key, source in assignments.items() if source == "CPU"],
        system=[key for key, source in assignments.items() if source == "System"],
        whole_pc=[key for key, source in assignments.items() if source == "Whole PC"],
        interval=4,
        seconds=0,
    )


class LightingWorker:
    def __init__(self):
        self.jobs = Queue()
        self.updates = Queue()
        self.stop = Event()
        self.generation = 0
        self.thread = Thread(target=self.work, name="Predator lighting")
        self.thread.start()

    def submit(self, args, resume=None):
        self.stop.set()
        self.stop = Event()
        self.generation += 1
        self.jobs.put((self.generation, self.stop, args, resume))

    def work(self):
        while job := self.jobs.get():
            generation, stop, args, resume = job

            def report(message, state="progress"):
                self.updates.put((generation, state, message))

            if stop.is_set():
                continue
            if args is None:
                report("Lighting paused. PredatorSense can control it.", "idle")
                continue
            if not self.run(args, stop, report):
                continue
            if args.action == "preview" and not stop.is_set():
                if resume is None:
                    report("Preview finished. Enter the name of the lights you saw.", "idle")
                else:
                    self.run(resume, stop, report)

    def run(self, args, stop, report):
        while not stop.is_set():
            try:
                with lighting_session(), socket.create_connection(("127.0.0.1", PORT), timeout=3) as connection:
                    lighting = AcerLighting(connection)
                    control(lighting, lighting.discover(), args, stop=stop, report_status=report)
                return True
            except LightingConflict as error:
                report(str(error), "idle")
                return False
            except ERRORS as error:
                if args.action == "preview":
                    report(f"Preview unavailable. {error}", "idle")
                    return False
                report(f"Waiting for lighting or sensors. {error}")
                stop.wait(5)
        return False


class Panel:
    def __init__(self, root, auto_apply, window_signals=None):
        self.root = root
        self.worker = LightingWorker()
        self.window_signals = window_signals
        self.tray_icon = None
        self.tray_ready = False
        self.tray_events = Queue()
        self.minimize_job = None
        self.poll_job = None
        self.apply_job = None
        self.running = None
        self.closing = False
        self.cpu_updates = Queue()
        profile, notice = load_profile()
        self.profile = profile
        self.preset_label = tk.StringVar()
        self.layout = tk.StringVar(value=profile["layout"])
        self.global_source = tk.StringVar(value=profile["global_source"])
        self.names = {key: tk.StringVar(value=area["name"]) for key, area in profile["areas"].items()}
        self.sources = {key: tk.StringVar(value=area["source"]) for key, area in profile["areas"].items()}
        self.status = tk.StringVar(value=notice or "Ready.")
        self.cpu_status = tk.StringVar(value="")
        self.build()
        self.configure_layout()
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self.root.bind("<Unmap>", self.minimize_window)
        self.start_tray_icon()
        self.poll_job = self.root.after(100, self.poll)
        if auto_apply:
            self.apply_job = self.root.after(200, self.apply_at_startup)
        self.show_selection()

    def apply_at_startup(self):
        self.apply_job = None
        self.apply_profile(self.profile)

    def build(self):
        self.root.title(TITLE)
        self.root.minsize(600, 480)
        if ICON_PATH.exists():
            self.root.iconbitmap(str(ICON_PATH))
        frame = ttk.Frame(self.root, padding=18)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text="Predator Lighting", font=("Segoe UI", 19, "bold")).pack(anchor="w")
        ttk.Label(frame, textvariable=self.preset_label).pack(anchor="w", pady=(2, 12))
        tabs = ttk.Notebook(frame)
        tabs.pack(fill="both", expand=True)
        presets = ttk.Frame(tabs, padding=14)
        content = ttk.Frame(tabs, padding=14)
        tabs.add(presets, text="Presets")
        tabs.add(content, text="Individual areas")
        content.columnconfigure(1, weight=1)

        style = ttk.Style(self.root)
        style.configure("Preset.TButton", padding=(10, 11))
        for column in range(2):
            presets.columnconfigure(column, weight=1, uniform="preset")
        choices = (
            ("By device", "devices"), ("GPU temperature", "gpu"),
            ("CPU temperature", "cpu"), ("System temperature", "system"),
            ("Choose solid color…", "choose"), ("Lights off", "off"),
        )
        self.preset_buttons = {}
        for index, (label, preset) in enumerate(choices):
            button = ttk.Button(
                presets, text=label, style="Preset.TButton", command=lambda key=preset: self.choose_preset(key),
            )
            button.grid(row=index // 2, column=index % 2, sticky="ew", padx=4, pady=4)
            self.preset_buttons[preset] = button
        ttk.Button(presets, text="Restore PredatorSense", command=lambda: self.choose_preset("restore")).grid(
            row=3, column=0, sticky="ew", padx=4, pady=(12, 4),
        )
        gradient = ttk.Frame(presets)
        gradient.grid(row=4, column=0, columnspan=2, sticky="ew", padx=4, pady=(12, 0))
        ramp = tk.Canvas(gradient, height=14, highlightthickness=0)
        ramp.pack(fill="x")

        def draw_ramp(event):
            ramp.delete("all")
            for step in range(60):
                color = color_for("gpu", 35 + 48 * step / 59)
                ramp.create_rectangle(event.width * step / 60, 0, event.width * (step + 1) / 60, 14,
                                      fill="#" + color, outline="")

        ramp.bind("<Configure>", draw_ramp)
        ttk.Label(gradient, text="Cool · dim").pack(side="left")
        ttk.Label(gradient, text="Hot · bright").pack(side="right")
        ttk.Radiobutton(content, text="All Acer lights", value="global", variable=self.layout,
                        command=self.configure_layout).grid(row=1, column=0, columnspan=2, sticky="w")
        self.global_picker = ttk.Combobox(content, values=SOURCES, textvariable=self.global_source,
                                          width=17, state="readonly")
        self.global_picker.grid(row=1, column=2, padx=6, sticky="ew")
        ttk.Radiobutton(content, text="Individual areas", value="areas", variable=self.layout,
                        command=self.configure_layout).grid(row=2, column=0, columnspan=2, sticky="w", pady=(8, 2))

        self.area_pickers = []
        ttk.Label(content, text="Name").grid(row=3, column=1, sticky="w")
        ttk.Label(content, text="Temperature source").grid(row=3, column=2, padx=6, sticky="w")
        for index, key in enumerate(AREAS, 1):
            row = index + 3
            ttk.Label(content, text=f"Area {index}").grid(row=row, column=0, padx=(0, 12), pady=3, sticky="w")
            ttk.Entry(content, textvariable=self.names[key], width=24).grid(row=row, column=1, sticky="ew")
            picker = ttk.Combobox(content, values=(*SOURCES, OFF), textvariable=self.sources[key],
                                  width=17, state="readonly")
            picker.grid(row=row, column=2, padx=6, sticky="ew")
            self.area_pickers.append(picker)
            ttk.Button(content, text="Preview", command=lambda area=key: self.preview(area)).grid(
                row=row, column=3, sticky="ew",
            )

        actions = ttk.Frame(content)
        actions.grid(row=9, column=0, columnspan=4, sticky="ew", pady=(13, 8))
        ttk.Button(actions, text="Save and apply", command=self.save_custom).pack(side="left")

        footer = ttk.Frame(frame)
        footer.pack(fill="x", pady=(10, 0))
        self.cpu_check = ttk.Button(footer, text="Check temperatures", command=self.check_cpu)
        self.cpu_check.pack(side="right", anchor="n", padx=(10, 0))
        ttk.Label(footer, textvariable=self.status, wraplength=400).pack(anchor="w")
        ttk.Label(footer, textvariable=self.cpu_status, wraplength=400).pack(anchor="w", pady=(4, 0))

    def configure_layout(self):
        whole_case = self.layout.get() == "global"
        self.global_picker.configure(state="readonly" if whole_case else "disabled")
        for picker in self.area_pickers:
            picker.configure(state="disabled" if whole_case else "readonly")

    def save_custom(self):
        profile = {
            **self.profile,
            "preset": "custom",
            "layout": self.layout.get(),
            "global_source": self.global_source.get(),
            "areas": {
                key: {"name": self.names[key].get().strip(), "source": self.sources[key].get()}
                for key in AREAS
            },
        }
        self.apply_profile(profile)

    def choose_preset(self, preset):
        profile = {**self.profile, "preset": preset}
        if preset == "choose":
            _, selected = colorchooser.askcolor(f"#{self.profile['color']}", parent=self.root, title="Case lighting color")
            if not selected:
                return
            profile.update(preset="solid", color=selected[1:].upper())
        self.apply_profile(profile)

    def show_selection(self):
        preset = self.profile["preset"]
        label = PRESET_LABELS[preset]
        if preset == "solid":
            label += f"  #{self.profile['color']}"
        self.preset_label.set(f"Selected preset   {label}")

    def apply_profile(self, profile):
        profile = {**profile, "version": 3}
        try:
            SETTINGS.parent.mkdir(parents=True, exist_ok=True)
            temporary = SETTINGS.with_suffix(".tmp")
            temporary.write_text(json.dumps(profile, indent=2) + "\n", encoding="utf-8")
            temporary.replace(SETTINGS)
        except OSError as error:
            self.status.set(f"Could not save settings. {error}")
            return
        self.profile = profile
        self.show_selection()
        self.running = profile_args(profile)
        if self.running is None:
            self.pause()
            return
        self.status.set("Connecting to Acer lighting…")
        self.worker.submit(self.running)

    def pause(self):
        self.running = None
        self.status.set("Restoring the previous lighting settings…")
        self.worker.submit(None)

    def preview(self, key):
        index = list(AREAS).index(key) + 1
        self.status.set(f"Look at the case. Area {index} will turn pink for {PREVIEW_SECONDS} seconds.")
        self.worker.submit(
            SimpleNamespace(action="preview", areas=[key], color="FF00B0", seconds=PREVIEW_SECONDS),
            resume=self.running,
        )

    def check_cpu(self):
        self.cpu_check.state(["disabled"])
        self.cpu_status.set("Reading temperatures…")

        def read():
            try:
                temperatures = read_temperatures({"cpu", "system", "gpu", "whole_pc"})
                self.cpu_updates.put(
                    "   ".join(format_reading(source, value) for source, value in temperatures.items())
                )
            except ERRORS as error:
                self.cpu_updates.put(str(error))

        Thread(target=read, daemon=True).start()

    def start_tray_icon(self):
        if ICON_PATH.is_file():
            with Image.open(ICON_PATH) as icon_file:
                artwork = icon_file.convert("RGBA")
        else:
            artwork = Image.new("RGBA", (32, 32), "#3070FF")
        menu = Menu(
            MenuItem("Open Predator Lighting", lambda icon, item: self.tray_events.put("show"), default=True),
            MenuItem("Exit and restore PredatorSense", lambda icon, item: self.tray_events.put("exit")),
        )
        self.tray_icon = Icon("PredatorLighting", artwork, "Predator Lighting", menu)

        def setup(icon):
            try:
                icon.visible = True
                self.tray_events.put("ready")
            except Exception:
                self.tray_events.put("unavailable")

        def run_tray():
            try:
                self.tray_icon.run(setup=setup)
            except Exception:
                self.tray_events.put("unavailable")

        Thread(target=run_tray, name="Predator lighting tray", daemon=True).start()

    def show_window(self):
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()

    def minimize_window(self, event):
        if event.widget is self.root and self.tray_ready and not self.closing and self.minimize_job is None:
            self.minimize_job = self.root.after_idle(self.finish_minimize)

    def finish_minimize(self):
        self.minimize_job = None
        self.hide_minimized_window()

    def hide_minimized_window(self):
        if not self.closing and self.root.state() == "iconic":
            self.root.withdraw()

    def poll_tray(self):
        if self.window_signals is not None:
            if self.window_signals.pending("exit"):
                self.close()
                return
            if self.window_signals.pending("show"):
                self.show_window()
        while True:
            try:
                event = self.tray_events.get_nowait()
            except Empty:
                return
            if event == "ready":
                self.tray_ready = True
                self.hide_minimized_window()
            elif event == "show":
                self.show_window()
            elif event == "exit":
                self.close()
                return
            elif event == "unavailable":
                self.tray_ready = False
                if self.root.state() == "withdrawn":
                    self.show_window()
                self.status.set("The Windows tray is unavailable. You can minimize to the taskbar.")

    def poll(self):
        self.poll_job = None
        self.poll_tray()
        if self.closing:
            return
        while True:
            try:
                generation, state, message = self.worker.updates.get_nowait()
            except Empty:
                break
            if generation != self.worker.generation:
                continue
            self.status.set(message)
            if state == "idle":
                self.running = None
        try:
            self.cpu_status.set(self.cpu_updates.get_nowait())
            self.cpu_check.state(["!disabled"])
        except Empty:
            pass
        if not self.closing:
            self.poll_job = self.root.after(100, self.poll)

    def close(self):
        if self.closing:
            return
        self.closing = True
        for job in (self.minimize_job, self.poll_job, self.apply_job):
            if job is not None:
                self.root.after_cancel(job)
        self.worker.stop.set()
        self.worker.jobs.put(None)
        self.root.withdraw()
        if self.tray_icon is not None:
            self.tray_icon.stop()
        self.wait_for_restore()

    def wait_for_restore(self):
        if self.worker.thread.is_alive():
            self.root.after(100, self.wait_for_restore)
        else:
            self.root.destroy()


def window_signal_api():
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateEventW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_wchar_p]
    kernel.CreateEventW.restype = ctypes.c_void_p
    kernel.OpenEventW.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_wchar_p]
    kernel.OpenEventW.restype = ctypes.c_void_p
    kernel.SetEvent.argtypes = [ctypes.c_void_p]
    kernel.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    kernel.WaitForSingleObject.restype = ctypes.c_uint32
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    return kernel


class WindowSignals:
    def __init__(self):
        self.kernel = window_signal_api()
        self.handles = {}
        for action, name in WINDOW_EVENTS.items():
            handle = self.kernel.CreateEventW(None, False, False, name)
            if not handle:
                error = ctypes.WinError(ctypes.get_last_error())
                self.close()
                raise error
            self.handles[action] = handle

    def pending(self, action):
        return self.kernel.WaitForSingleObject(self.handles[action], 0) == 0

    def close(self):
        for handle in self.handles.values():
            self.kernel.CloseHandle(handle)


def signal_existing_window(close=False):
    kernel = window_signal_api()
    name = WINDOW_EVENTS["exit" if close else "show"]
    handle = kernel.OpenEventW(0x0002, False, name)  # EVENT_MODIFY_STATE
    if handle:
        try:
            return bool(kernel.SetEvent(handle))
        finally:
            kernel.CloseHandle(handle)

    user = ctypes.WinDLL("user32")
    user.FindWindowW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p]
    user.FindWindowW.restype = ctypes.c_void_p
    user.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
    user.SetForegroundWindow.argtypes = [ctypes.c_void_p]
    user.PostMessageW.argtypes = [
        ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t,
    ]
    if window := user.FindWindowW(None, TITLE):
        if close:
            return bool(user.PostMessageW(window, 0x0010, 0, 0))  # WM_CLOSE
        user.ShowWindow(window, 9)
        user.SetForegroundWindow(window)
        return True
    return False


def main():
    if "--close" in sys.argv:
        return 0 if signal_existing_window(close=True) else 1
    startup = "--startup" in sys.argv
    try:
        with lighting_session("PredatorPO5655LightingPanel"):
            window_signals = WindowSignals()
            try:
                root = tk.Tk()
                if startup:
                    root.withdraw()
                Panel(root, auto_apply=True, window_signals=window_signals)
                root.mainloop()
            finally:
                window_signals.close()
    except LightingConflict:
        if not startup:
            signal_existing_window()
    except (OSError, tk.TclError) as error:
        messagebox.showerror(TITLE, str(error))


if __name__ == "__main__":
    sys.exit(main())
