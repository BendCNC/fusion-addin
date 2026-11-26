"""Build dist/BendCNC-<version>-mac.zip (Apple Silicon + Intel) from Windows.

The zip carries per-arch runtimes as archives; install.command (run on the Mac)
extracts the matching node + python-build-standalone, installs the bundled
shapely/numpy wheels offline and copies the add-in into Fusion's AddIns folder.
Archives are unpacked on the Mac so symlinks and exec bits survive.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# Same engine as package.ps1: UNFOLD_DIR, else unfold-v6 (no silent fallback).
UNFOLD = Path(os.environ.get("UNFOLD_DIR") or Path.home() / "Documents" / "VSCode" / "unfold-v6")

STAMP = UNFOLD / "tools" / "stamp_engine_revision.py"
NODE_VERSION = "24.14.1"
PY_MINOR = "3.13"
ARCHES = {  # name: (node suffix, python triple, wheel platform)
    "arm64": ("darwin-arm64", "aarch64-apple-darwin", "macosx_11_0_arm64"),
    "x86_64": ("darwin-x64", "x86_64-apple-darwin", "macosx_10_13_x86_64"),
}
CACHE = ROOT / "dist" / "cache" / "mac"
SKIP = re.compile(r"\.test\.(mjs|js|py)$|^test_|\.jpg$|\.png$")

INSTALL = r"""#!/bin/bash
# Installs the BendCNC add-in for Autodesk Fusion (current user, macOS).
set -e
cd "$(dirname "$0")"
HERE="$PWD"
DEST="$HOME/Library/Application Support/Autodesk/Autodesk Fusion 360/API/AddIns/BendCNC"
case "$(uname -m)" in
  arm64) A=arm64 ;;
  x86_64) A=x86_64 ;;
  *) echo "Unsupported CPU: $(uname -m)"; read -n 1 -s -r -p "Press any key to close"; exit 1 ;;
esac
echo "Installing BendCNC ($A)..."
rm -rf "$DEST"
mkdir -p "$DEST"
cp -R "$HERE/BendCNC/." "$DEST/"
RT="$DEST/planner/runtime"
mkdir -p "$RT/node" "$RT/python"
tar -xzf "$HERE/runtime-mac/$A/node.tar.gz" -C "$RT/node" --strip-components 1
tar -xzf "$HERE/runtime-mac/$A/python.tar.gz" -C "$RT/python" --strip-components 1
xattr -dr com.apple.quarantine "$DEST" 2>/dev/null || true
"$RT/python/bin/python3" -m pip install --quiet --disable-pip-version-check --no-index \
  --find-links "$HERE/runtime-mac/$A/wheels" shapely
"$RT/python/bin/python3" -c "import shapely"
"$RT/node/bin/node" -v >/dev/null
echo "BendCNC installed. Restart Fusion: UTILITIES > BendCNC > BendCNC Export."
read -n 1 -s -r -p "Press any key to close"
"""


def fetch(url, dest):
    if not dest.exists():
        print("download", url)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(".part")
        urllib.request.urlretrieve(url, tmp)
        tmp.rename(dest)
    return dest


def python_assets():
    cached = {}
    for arch, (_, triple, _) in ARCHES.items():
        hits = sorted(CACHE.glob(f"cpython-{PY_MINOR}.*-{triple}-install_only.tar.gz")) if CACHE.exists() else []
        if hits:
            cached[arch] = {"name": hits[-1].name, "browser_download_url": ""}
    if len(cached) == len(ARCHES):
        return cached
    req = urllib.request.Request(
        "https://api.github.com/repos/astral-sh/python-build-standalone/releases/latest",
        headers={"Accept": "application/vnd.github+json"})
    rel = json.load(urllib.request.urlopen(req))
    found = {}
    for arch, (_, triple, _) in ARCHES.items():
        pat = re.compile(rf"^cpython-{re.escape(PY_MINOR)}\.\d+\+\d+-{triple}-install_only\.tar\.gz$")
        names = [a for a in rel["assets"] if pat.match(a["name"])]
        if not names:
            raise SystemExit(f"no python-build-standalone {PY_MINOR} asset for {triple}")
        found[arch] = names[0]
    return found


def main():
    manifest = (ROOT / "BendCNC.manifest").read_text(encoding="utf-8")
    version = re.search(r'"version"\s*:\s*"([^"]+)"', manifest).group(1)
    stage = ROOT / "dist" / "stage-mac"
    shutil.rmtree(stage, ignore_errors=True)
    addin = stage / "BendCNC"
    addin.mkdir(parents=True)
    for name in ("BendCNC.py", "materials_db.json", "README.md"):
        shutil.copy2(ROOT / name, addin / name)
    shutil.copytree(ROOT / "resources_v2", addin / "resources_v2")
    (addin / "BendCNC.manifest").write_text(
        re.sub(r'"runOnStartup"\s*:\s*false', '"runOnStartup": true', manifest), encoding="ascii")
    planner = addin / "planner"
    if not (UNFOLD / "tools" / "plan_sequence.mjs").is_file():
        sys.exit(f"unfold planner not found at {UNFOLD}")
    if not STAMP.is_file():
        sys.exit(f"stamp_engine_revision.py not found at {UNFOLD}")
    for d in ("tools", "engine", "viewer"):
        (planner / d).mkdir(parents=True)
        for f in (UNFOLD / d).iterdir():
            if f.is_file() and not SKIP.search(f.name):
                shutil.copy2(f, planner / d / f.name)
    # Tooling ships only as protected derived catalogs (.bct); the source DXFs stay out of the package.
    for c in ("tooling.json", "fingers.json"):
        plain = planner / "viewer" / c
        subprocess.run([sys.executable, "-B", str(UNFOLD / "tools/protect_catalog.py"), str(plain),
                        str(plain) + ".bct"], check=True)
        plain.unlink()
    shutil.copy2(ROOT.parent / "qt/qml/data/current/materials.json", planner / "hmi_materials.json")
    # ENGINE_REVISION + ENGINE_MANIFEST.json over the copied bytes (shown as "Planner: ...").
    subprocess.run([sys.executable, "-B", str(STAMP), "--source", str(UNFOLD), "--package", str(planner)], check=True)

    py_assets = python_assets()
    for arch, (node_suffix, _, wheel_plat) in ARCHES.items():
        out = stage / "runtime-mac" / arch
        out.mkdir(parents=True)
        node = fetch(f"https://nodejs.org/dist/v{NODE_VERSION}/node-v{NODE_VERSION}-{node_suffix}.tar.gz",
                     CACHE / f"node-v{NODE_VERSION}-{node_suffix}.tar.gz")
        shutil.copy2(node, out / "node.tar.gz")
        asset = py_assets[arch]
        py = fetch(asset["browser_download_url"], CACHE / asset["name"])
        shutil.copy2(py, out / "python.tar.gz")
        subprocess.run([sys.executable, "-m", "pip", "download", "--quiet", "--disable-pip-version-check",
                        "--only-binary=:all:", "--platform", wheel_plat, "--python-version", PY_MINOR,
                        "--implementation", "cp", "-d", str(out / "wheels"), "shapely"], check=True)
        print(arch, asset["name"], sorted(p.name for p in (out / "wheels").iterdir()))

    zip_path = ROOT / "dist" / f"BendCNC-{version}-mac.zip"
    zip_path.unlink(missing_ok=True)
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
        info = zipfile.ZipInfo("install.command")
        info.create_system = 3  # Unix, so macOS honours the exec bit
        info.external_attr = (0o100755 << 16)
        info.compress_type = zipfile.ZIP_DEFLATED
        z.writestr(info, INSTALL.replace("\r\n", "\n"))
        for path in sorted(stage.rglob("*")):
            if path.is_file():
                rel = path.relative_to(stage).as_posix()
                info = zipfile.ZipInfo.from_file(path, rel)
                info.create_system = 3
                info.external_attr = (0o100644 << 16)
                info.compress_type = zipfile.ZIP_STORED if rel.endswith((".gz", ".whl")) else zipfile.ZIP_DEFLATED
                with open(path, "rb") as f:
                    z.writestr(info, f.read())
    shutil.rmtree(stage)
    print(zip_path, f"{zip_path.stat().st_size / 1048576:.1f} MB")


if __name__ == "__main__":
    main()
