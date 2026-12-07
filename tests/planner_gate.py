"""Run the installed planner's input check (import_bend_package + validateInputAgainstReference)
on a .bend payload with a given bend-direction table. Used by the corpus gate."""
import copy
import json
import os
import subprocess
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ADDIN_PLANNER = os.path.join(os.environ.get("APPDATA", ""), "Autodesk", "Autodesk Fusion 360", "API",
                             "AddIns", "BendCNC", "planner")
SOURCE_PLANNER = os.environ.get("UNFOLD_DIR") or os.path.join(os.path.expanduser("~"), "Documents", "VSCode", "unfold-v6")
VENV_PYTHON = os.path.join(HERE, "..", "..", ".venv-1", "Scripts", "python.exe")


def planner_dir():
    for d in (ADDIN_PLANNER, SOURCE_PLANNER):
        if os.path.isfile(os.path.join(d, "viewer", "input-validation.mjs")) and \
                os.path.isfile(os.path.join(d, "engine", "import_bend_package.py")):
            return d
    return None


def node_exe():
    p = os.path.join(ADDIN_PLANNER, "runtime", "node.exe")
    return p if os.path.isfile(p) else "node"


def python_exe():
    p = os.path.join(ADDIN_PLANNER, "runtime", "python", "python.exe")
    return p if os.path.isfile(p) else os.path.abspath(VENV_PYTHON)


def with_directions(data, directions):
    """Copy of the payload with every listed source bend folded to directions[id]."""
    d = copy.deepcopy(data)
    d.pop("unfoldPlan", None)
    d.pop("stepModel", None)
    for b in d.get("bends") or []:
        want = directions.get(str(b.get("id")))
        if want:
            b["direction"] = b["flatPatternDirection"] = want
    for e in (d.get("sheetMetalGraph") or {}).get("bendEdges") or []:
        want = directions.get(str(e.get("sourceBendId")))
        if want:
            old = str(e.get("flatPatternDirection") or e.get("direction") or "").upper()
            if "signedSweepDegrees" in e and old in ("UP", "DOWN") and old != want:
                e["signedSweepDegrees"] = -float(e["signedSweepDegrees"] or 0.0)
            e["direction"] = e["flatPatternDirection"] = want
    return d


def validate(data, directions, timeout=120, exporter=None):
    """Returns the validator result dict (status INPUT_CONSISTENT / INPUT_MISMATCH / ...).
    With the exporter module, open bend sides and counter-tab readings are first
    resolved against the reference exactly as the add-in does before planning."""
    pdir = planner_dir()
    if not pdir:
        return {"status": "PLANNER_MISSING"}
    work = tempfile.mkdtemp(prefix="bendcnc-gate-")
    payload = with_directions(data, directions)
    reference = payload.pop("foldedReferenceMesh")
    src, model, ref = (os.path.join(work, n) for n in ("part.bend", "model.json", "reference.json"))
    with open(src, "w", encoding="utf-8") as f:
        json.dump(payload, f)
    with open(ref, "w", encoding="utf-8") as f:
        json.dump(reference, f)
    importer = os.path.join(pdir, "engine", "import_bend_package.py")
    base = [python_exe(), importer, "--bend", src, "--output", model]
    r = subprocess.run(base, capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0 and "ambiguous-bend-sign" in (r.stdout + r.stderr):
        r = subprocess.run(base + ["--sign-convention", "direction-child"], capture_output=True, text=True,
                           timeout=timeout)
    if r.returncode != 0:
        return {"status": "IMPORT_FAILED", "error": (r.stderr or r.stdout)[-400:]}
    resolved = []
    if exporter is not None:
        def runner(args, limit):
            p = subprocess.run(args, capture_output=True, text=True, timeout=limit)
            return p.returncode, p.stdout, p.stderr
        resolved = exporter._resolve_open_sides(runner, node_exe(), pdir, python_exe(), importer, payload,
                                                copy.deepcopy(payload), src, model, ref, work)
    r = subprocess.run([node_exe(), os.path.join(HERE, "tools", "validate_input.mjs"), pdir, model, ref],
                       capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        return {"status": "VALIDATOR_FAILED", "error": (r.stderr or r.stdout)[-400:]}
    result = json.loads(r.stdout)
    if resolved or (payload.get("sheetMetalGraph") or {}).get("counterTabs"):
        result["resolvedSides"] = resolved
        result["counterTabs"] = payload["sheetMetalGraph"].get("counterTabs")
    return result
