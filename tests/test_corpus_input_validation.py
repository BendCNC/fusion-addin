"""Corpus gate: every .bend in assets/bcbends that carries a foldedReferenceMesh is
re-measured with the exporter's pure functions (angles + directions from the folded
body), its sheetMetalGraph rebuilt, then imported into the installed planner and run
through validateInputAgainstReference. Each must be INPUT_CONSISTENT. Parts without
a mesh are skipped with a reason (re-export them to bring them under the gate)."""
import glob
import json
import os
import time
import unittest

import planner_gate
from mesh_faces import mesh_faces
from test_export_geometry import EXPORTER

ASSETS = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "assets", "bcbends"))
COVERAGE = []


def recompute(data):
    t = float(data["material"]["thickness_in"])
    faces, nb = mesh_faces(data["foldedReferenceMesh"])
    anchor = (data.get("flatPattern") or {}).get("foldedTopAnchor")
    geo = EXPORTER._folded_body_bend_geometry(data["sheetMetalGraph"], faces, nb, t,
                                              data["material"].get("kFactor") or 0.44, anchor=anchor)
    EXPORTER._apply_folded_body_geometry(data["bends"], geo)
    data["sheetMetalGraph"] = EXPORTER._build_sheet_metal_graph(data)
    return geo


def _parts():
    return sorted(glob.glob(os.path.join(ASSETS, "*.bend")))


@unittest.skipUnless(os.path.isdir(ASSETS), "bcbend assets not available")
@unittest.skipUnless(planner_gate.planner_dir(), "planner not installed")
class CorpusInputValidationTest(unittest.TestCase):
    def test_corpus(self):
        started = time.time()
        for path in _parts():
            name = os.path.basename(path)
            data = EXPORTER.read_bend_file(path)
            if not data.get("foldedReferenceMesh"):
                COVERAGE.append((name, "SKIP", "no foldedReferenceMesh (re-export needed)", ""))
                continue
            with self.subTest(part=name):
                geo = recompute(data)
                methods = sorted(set((geo["diag"].get("directionMethods") or {}).values()) - {None})
                res = planner_gate.validate(data, {}, exporter=EXPORTER)
                COVERAGE.append((name, res.get("status"), "methods=" + ",".join(methods),
                                 "maxDev=%s" % res.get("maxDeviationMm", res.get("maxDevMm", "?"))))
                self.assertEqual(res.get("status"), "INPUT_CONSISTENT", res)
        # Parts with open bend sides search them against the CAD body (~1 min each).
        self.assertLess(time.time() - started, 600.0)

    @classmethod
    def tearDownClass(cls):
        gated = sum(1 for c in COVERAGE if c[1] != "SKIP")
        print("\nCorpus input gate: %d/%d parts gated" % (gated, len(COVERAGE)))
        for row in COVERAGE:
            print("  %-45s %-18s %s %s" % row)


if __name__ == "__main__":
    unittest.main()
