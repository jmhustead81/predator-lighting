# Predator Lighting

A Windows desktop app that changes the Acer Predator Orion 5000 PO5-655 case lighting with CPU, GPU, and system temperature. It uses the existing PredatorSense lighting service and NVIDIA's temperature reading.

## Lighting profile

| Area | Default source |
| --- | --- |
| CPU cooler fan | CPU |
| Top front fan | CPU |
| Bottom front fan | GPU |
| Rear fan | GPU |
| Motherboard LEDs | Whole PC |

Whole PC follows whichever of the CPU or GPU is farther through its configured temperature range. It treats the motherboard LEDs as a single area.

The temperature gradient runs from dim pure blue through cyan, green, and yellow to pure red at maximum brightness. The controller applies hardware changes in small steps. The app filters brief temperature spikes, limits the size of each step, and waits at least 12 seconds between update batches.

## Use the app

Keep PredatorSense and the NVIDIA driver installed and their services available. PredatorSense supplies CPU and system readings. If only the CPU reading is needed from Acer and it fails, the app also tries Libre Hardware Monitor on `127.0.0.1:8085`. This app has been verified on the PO5-655 with an NVIDIA RTX 4070 SUPER.

Download `Predator.Lighting.exe` and double-click it to run the app. A desktop shortcut is optional. [GitHub releases](https://github.com/jmhustead81/predator-lighting/releases/latest)

- Use **Presets** for per-device temperatures, a single sensor across the case, a solid color, or lights off.
- Use **Individual areas** to choose a source for each fan or the motherboard and preview each area.
- Minimize the window to keep the app running in the Windows system tray. Click its tray icon to reopen the window, or right-click it and choose **Exit and restore PredatorSense** to stop the app and return lighting control to Acer.

The app saves its profile in `%LOCALAPPDATA%\PredatorLighting\settings.json`. To start it in the tray at sign-in, create a Windows Startup shortcut to the executable with the `--startup` argument. PredatorSense continues to manage cooling.

## Build on Windows

Run these commands in PowerShell from the repository root. The build was verified with Python 3.14.

```powershell
py -3.14 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-build.txt
.\build.ps1 -Python .\.venv\Scripts\python.exe
```

Use a fresh environment when upgrading from a build that used Pillow and PyStray. The app now loads the bundled ICO file through Windows using pywin32. For source-only use, install `requirements.txt` instead of `requirements-build.txt`.

Run `.\.venv\Scripts\python.exe -m unittest discover -s tests` on Windows to check the tray integration without changing the lights.

The build produces `dist\Predator Lighting.exe`. The source GUI can also run directly with the virtual environment active using `pythonw.exe src\predator_lighting_panel.pyw`. For the command-line interface, activate the environment and run `python src\predator_thermal_rgb.py --help`.
