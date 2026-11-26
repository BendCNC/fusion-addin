"""Verify an extracted add-in zip plans a part with only its bundled runtimes.

Usage: python verify_bundle.py <extracted BendCNC dir> <part.bend>
Run with PATH stripped of node/python to prove self-containment.
"""
import importlib.util
import json
import sys
import types

addin_dir, part = sys.argv[1], sys.argv[2]
adsk = types.ModuleType("adsk")
for name in ("core", "fusion"):
    mod = types.ModuleType("adsk." + name)
    mod.__getattr__ = lambda attr: type(attr, (), {})
    setattr(adsk, name, mod)
    sys.modules["adsk." + name] = mod
sys.modules["adsk"] = adsk
spec = importlib.util.spec_from_file_location("bundle_under_test", addin_dir + "/BendCNC.py")
exporter = importlib.util.module_from_spec(spec)
spec.loader.exec_module(exporter)

data = exporter.read_bend_file(part)
data.pop("unfoldPlan", None)
settings = exporter._default_settings()
settings["unfoldDir"] = r"C:\does-not-exist"
settings["unfoldPython"] = ""
settings["pressHost"] = "0.0.0.0"
summary = exporter.plan_bend_sequence(data, settings)
plan = data.get("unfoldPlan") or {}
print("SUMMARY", json.dumps(summary)[:300])
print("PLANNED_DIR", exporter._resolve_unfold_dir(settings))
print("STAGES", len(plan.get("stages", plan.get("steps", []))) if isinstance(plan, dict) else "?")
sys.exit(0 if plan else 1)
