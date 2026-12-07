"""Offline diagnosis of a dumped v5 failure payload: python diag_v5_payload.py <json>."""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))
from test_export_geometry import EXPORTER as E  # noqa: E402

path = sys.argv[1] if len(sys.argv) > 1 else os.path.join(
    os.environ["TEMP"], "BendCNCExport", "last-v5-failure.json")
raw = open(path, "rb").read()
if raw[:4] == b"BCZ1":
    import zlib
    raw = zlib.decompress(raw[8:])
payload = json.loads(raw.decode("utf-8"))
print("bends:", len(payload.get("bends") or []))
for b in payload.get("bends") or []:
    print(" bend", b.get("id"), b.get("start") or b.get("line_start"), b.get("end") or b.get("line_end"))

captured = {}
orig = E._v5_validate_face_partition


def spy(faces, outer, holes):
    captured["faces"] = faces
    captured["outer"] = outer
    captured["holes"] = holes
    return orig(faces, outer, holes)


E._v5_validate_face_partition = spy
try:
    E._build_sheet_metal_graph_v5(payload)
    print("V5 OK")
except Exception as error:
    print("V5 FAIL:", error)
faces = captured.get("faces") or []
print("outer pts:", len(captured.get("outer") or []), "holes:", len(captured.get("holes") or []))
for i, f in enumerate(faces):
    pts = [(round(p["x_in"], 4), round(p["y_in"], 4)) for p in f["outerLoop"]]
    print(f"face {i}: n={len(pts)} area={E._loop_area(f['outerLoop']):.4f} sample=({f['sample']['x_in']:.4f},{f['sample']['y_in']:.4f})")
    if len(pts) <= 40:
        print("   ", pts)
