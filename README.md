# BendCNC Fusion add-in

An add-in for **Autodesk Fusion** that exports sheet-metal parts as BendCNC bend programs
(`.bend`) for the [BendCNC](https://github.com/BendCNC/BendCNC) press-brake HMI. It reads the
folded and flat geometry of a sheet-metal body, optionally plans the bend sequence, and either
sends the program straight to the press over the network or saves it as a file. Supported on
**Windows** and **macOS** (Fusion's Python 3 runtime).

## Part of the BendCNC ecosystem

| Repository | Role |
|---|---|
| [BendCNC](https://github.com/BendCNC/BendCNC) | Qt/QML press-brake HMI that imports `.bend` files |
| [machine-firmware](https://github.com/BendCNC/machine-firmware) | Press controller firmware |
| [sequence-planner](https://github.com/BendCNC/sequence-planner) | Bend-sequence planner, optionally bundled in release packages |
| **[fusion-addin](https://github.com/BendCNC/fusion-addin)** (this repo) | Autodesk Fusion add-in |

## Table of contents

- [Features](#features)
- [Install](#install-from-source)
- [Usage](#usage)
- [Repository layout](#repository-layout)
- [Building a release package](#building-a-release-package)
- [Tests](#tests)
- [Versioning](#versioning)
- [Troubleshooting / FAQ](#troubleshooting--faq)
- [Contributing](#contributing)
- [License](#license)

---

## Features

- detects the thickness, material, bends, bend lines, angles, inner radii and flange lengths,
- measures the inner radius on the folded body when it can; the flat-pattern value is kept in
  `flatPatternRadius_in` if it differs,
- reads the folded and flat geometry, so the HMI can show the part in 3D at every bend,
- can plan the bend sequence, orientation and back-gauge positions (needs the optional planner),
- sends the program straight to the press over the network, or saves it as a file,
- material names, densities and K-factors come from `materials_db.json`.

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

`tools/package_mac.py` builds `dist/BendCNC-<version>-mac.zip` (Apple Silicon + Intel). You can run
it from Windows:

```sh
UNFOLD_DIR=/path/to/sequence-planner python tools/package_mac.py
```

Use `tools/verify_bundle.py` to check a built bundle.

Without the planner you can still install the add-in from source (see above). Export works, but
it doesn't plan the sequence automatically. The HMI can plan it instead.

---

## Tests

The tests use mocks/synthetic geometry and run with a normal Python 3.10+ (no Fusion needed):

```sh
python -m unittest discover tests -v
```

Some tests need the planner and are skipped when it isn't available.

## Versioning

BendCNC releases use calendar versions **`YY.MM.DD.N`**: `26.11.30.1` is the first release
published on 2026-11-30, and `N` increments for each additional release published the same day.
Releases before this scheme used `1.0.x`. The add-in's own package version is the `version` field
of `BendCNC.manifest`, which also names the release zip.

## Troubleshooting / FAQ

- **BendCNC does not appear in Scripts and Add-Ins** — the folder must be named `BendCNC` and
  contain `BendCNC.py` and `BendCNC.manifest`.
- **No automatic sequence** — the planner is not available; install a release package that
  bundles it, or let the HMI plan the sequence on import.
- **Sending to the press fails** — check that the PC can reach the press by host name
  (`bendcnc.local`) or use its IP address; otherwise save a `.bend` file and copy it.

## Contributing

Issues and pull requests are welcome. Please run the unit tests before submitting.

## License

Copyright (C) 2026 BendCNC — <support@bendcnc.com>

This program is free software: you can redistribute it and/or modify it under the terms of the
GNU General Public License as published by the Free Software Foundation, either version 3 of the
License, or (at your option) any later version. See [LICENSE](LICENSE).

Autodesk and Fusion are trademarks of Autodesk, Inc. This project is not affiliated with Autodesk.
