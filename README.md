# BendCNC Fusion add-in

An add-in for **Autodesk Fusion** that exports sheet-metal parts as BendCNC bend programs
(`.bend`) for the [BendCNC](https://github.com/BendCNC/BendCNC) press-brake HMI.

From a sheet-metal body, it:

- detects the thickness, material, bends, bend lines, angles, inner radii and flange lengths,
- reads the folded and flat geometry, so the HMI can show the part in 3D at every bend,
- can plan the bend sequence, orientation and back-gauge positions (needs the optional planner),
- sends the program straight to the press over the network, or saves it as a file.

Supported on **Windows** and **macOS** (Fusion's Python 3 runtime).

---

## Install (from source)

1. Clone or download this repository:
   ```sh
   git clone https://github.com/BendCNC/fusion-addin.git BendCNC
   ```
   The folder must be named `BendCNC`, the same as `BendCNC.py` and `BendCNC.manifest`.
2. Copy (or symlink) the folder into Fusion's add-ins folder:
   - Windows: `%APPDATA%\Autodesk\Autodesk Fusion 360\API\AddIns\`
   - macOS: `~/Library/Application Support/Autodesk/Autodesk Fusion 360/API/AddIns/`
3. In Fusion, open **Utilities → Add-Ins → Scripts and Add-Ins** (Shift+S). Select **BendCNC** on
   the **Add-Ins** tab and click **Run**. Tick *Run on Startup* to load it automatically.

The add-in adds a **BendCNC** panel to the *Utilities* toolbar tab.

You can also add the cloned folder in development mode without copying it: in **Scripts and Add-Ins**,
click **+** and pick the folder.

## Usage

1. Open a sheet-metal design and run the **BendCNC** command.
2. Select the sheet-metal body, then check the detected material and thickness.
3. Either **send** the part to the press (the press address can be its host name, e.g.
   `bendcnc.local`, or an IP address), or **save** it as a `.bend` file and open it in the
   HMI's *CAD import* screen.

## Repository layout

| Path | Contents |
|---|---|
| `BendCNC.py` | The add-in (UI command, geometry extraction, export, press transfer) |
| `BendCNC.manifest` | Fusion add-in manifest (version, supported OS) |
| `materials_db.json` | Material names, densities and K-factors |
| `resources_v2/` | Toolbar icons |
| `package.ps1` | Windows release packager |
| `tools/package_mac.py`, `tools/verify_bundle.py` | macOS packager and bundle checker |
| `tests/` | Unit tests that run outside Fusion |

---

## Building a release package

The packagers bundle the add-in and, optionally, the bend-sequence planner with an embedded
Python runtime into a zip file that you can install.

### Windows

Requirements: PowerShell 5.1+, Python 3.13 (`py -3.13`), Node.js 18+, and a checkout of
[BendCNC/sequence-planner](https://github.com/BendCNC/sequence-planner).

```powershell
$env:UNFOLD_DIR = 'C:\path\to\sequence-planner'
.\package.ps1
```

Output: `dist\BendCNC-<version>.zip` (the version is read from `BendCNC.manifest`). The script
downloads the official Python embeddable runtime into `dist\cache\`, then installs the planner's
dependencies (e.g. `shapely`) into it.

### macOS bundle

`tools/package_mac.py` builds `dist/BendCNC-<version>-mac.zip` (Apple Silicon + Intel). You can run it from Windows:

```sh
UNFOLD_DIR=/path/to/sequence-planner python tools/package_mac.py
```

Without the planner you can still install the add-in from source (see above). Export works, but
it doesn't plan the sequence automatically. The HMI can plan it instead.

---

## Tests

The tests use mocks/synthetic geometry and run with a normal Python 3.10+ (no Fusion needed):

```sh
python -m unittest discover tests -v
```

Some tests need the planner and are skipped when it isn't available.

## Related projects

- [BendCNC](https://github.com/BendCNC/BendCNC) — Qt/QML press-brake HMI that imports `.bend` files
- [machine-firmware](https://github.com/BendCNC/machine-firmware) — press controller firmware

## License

Copyright (C) 2026 BendCNC — <support@bendcnc.com>

This program is free software: you can redistribute it and/or modify it under the terms of the
GNU General Public License as published by the Free Software Foundation, either version 3 of the
License, or (at your option) any later version. See [LICENSE](LICENSE).

Autodesk and Fusion are trademarks of Autodesk, Inc. This project is not affiliated with Autodesk.
