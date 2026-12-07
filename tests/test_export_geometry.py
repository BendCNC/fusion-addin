"""Pure-Python regressions for BendCNC Fusion export geometry helpers."""

from __future__ import annotations

import importlib.util
import sys
import types
import unittest
from pathlib import Path


MODULE_PATH = Path(__file__).resolve().parents[1] / "BendCNC.py"


def _install_adsk_stub() -> None:
    adsk = types.ModuleType("adsk")
    core = types.ModuleType("adsk.core")
    fusion = types.ModuleType("adsk.fusion")
    core.CommandCreatedEventHandler = type("CommandCreatedEventHandler", (), {})
    core.CommandEventHandler = type("CommandEventHandler", (), {})
    core.InputChangedEventHandler = type("InputChangedEventHandler", (), {})
    core.ValidateInputsEventHandler = type("ValidateInputsEventHandler", (), {})
    adsk.core = core
    adsk.fusion = fusion
    sys.modules.setdefault("adsk", adsk)
    sys.modules.setdefault("adsk.core", core)
    sys.modules.setdefault("adsk.fusion", fusion)


def _load_exporter():
    _install_adsk_stub()
    spec = importlib.util.spec_from_file_location("bend_control_export_test", MODULE_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load {MODULE_PATH}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


EXPORTER = _load_exporter()


def point(x: float, y: float) -> dict[str, float]:
    return {"x_in": x, "y_in": y}


def loop(points: list[tuple[float, float]], *, outer: bool) -> dict:
    return {"outer": outer, "points": [point(x, y) for x, y in points]}


class CoedgeContinuityTest(unittest.TestCase):
    def test_orients_sampled_coedges_by_previous_endpoint(self) -> None:
        coedges = [object(), object(), object(), object()]
        sampled = {
            id(coedges[0]): [point(0, 0), point(2, 0)],
            id(coedges[1]): [point(2, 1), point(2, 0)],
            id(coedges[2]): [point(0, 1), point(2, 1)],
            id(coedges[3]): [point(0, 0), point(0, 1)],
        }

        sequences = [sampled[id(coedge)] for coedge in coedges]
        oriented, diagnostics = EXPORTER._orient_sampled_loop_sequences(sequences, 0.0001)

        self.assertEqual(
            [(p["x_in"], p["y_in"]) for p in oriented],
            [(0, 0), (2, 0), (2, 1), (0, 1), (0, 0)],
        )
        self.assertEqual(diagnostics["discontinuityCount"], 0)
        self.assertAlmostEqual(diagnostics["closureGap_in"], 0.0)
        self.assertEqual(diagnostics["reversedSequenceCount"], 3)

    def test_orients_cycle_when_arbitrary_first_coedge_is_reversed(self) -> None:
        sequences = [
            [point(2, 0), point(0, 0)],
            [point(2, 0), point(2, 1)],
            [point(2, 1), point(0, 1)],
            [point(0, 1), point(0, 0)],
        ]

        oriented, diagnostics = EXPORTER._orient_sampled_loop_sequences(sequences, 0.0001)

        self.assertEqual(
            [(p["x_in"], p["y_in"]) for p in oriented],
            [(0, 0), (2, 0), (2, 1), (0, 1), (0, 0)],
        )
        self.assertEqual(diagnostics["discontinuityCount"], 0)
        self.assertAlmostEqual(diagnostics["maximumContinuityGap_in"], 0.0)
        self.assertAlmostEqual(diagnostics["closureGap_in"], 0.0)
        self.assertEqual(diagnostics["reversedSequenceCount"], 1)


class GeneratorMetadataTest(unittest.TestCase):
    def test_generator_metadata_identifies_exact_exporter_revision(self) -> None:
        metadata = EXPORTER._generator_metadata()

        self.assertEqual(metadata["id"], "com.bendcnc.export")
        # Importers (Qt/Java) pin generator.version to the geometry contract.
        self.assertEqual(metadata["version"], "1.1.0")
        self.assertEqual(metadata["addinVersion"], EXPORTER.ADDIN_VERSION)
        self.assertEqual(metadata["revision"], "2026-08-06-compound-operation-relations-v5")
        self.assertEqual(metadata["revision"], EXPORTER.GENERATOR_REVISION)
        self.assertEqual(metadata["topologySchemaVersion"], EXPORTER.TOPOLOGY_SCHEMA_VERSION)

    def test_export_guard_accepts_only_structurally_qualified_v5(self) -> None:
        qualified = {
            "sheetMetalGraph": {
                "schemaVersion": 5,
                "materialBoundary": {"outerLoop": [point(0, 0), point(1, 0), point(0, 1)]},
                "panels": [{"panelId": "ROOT"}],
                "bendEdges": [],
                "diagnostics": {"status": "qualified"},
            }
        }
        self.assertEqual(EXPORTER._schema_v5_export_failure_reason(qualified), "")

        fallback = {
            "sheetMetalGraph": {
                "schemaVersion": 4,
                "diagnostics": {"v5FailureReason": "partition-failed"},
            }
        }
        self.assertEqual(
            EXPORTER._schema_v5_export_failure_reason(fallback),
            "partition-failed",
        )

        malformed = qualified.copy()
        malformed["sheetMetalGraph"] = dict(qualified["sheetMetalGraph"])
        malformed["sheetMetalGraph"]["diagnostics"] = {"status": "fallback"}
        self.assertEqual(
            EXPORTER._schema_v5_export_failure_reason(malformed),
            "v5-diagnostics-not-qualified:fallback",
        )


class RootLoopClassificationTest(unittest.TestCase):
    def test_declared_outer_wins_when_first_loop_is_hole(self) -> None:
        preview_loops = [
            loop([(1, 1), (2, 1), (2, 2), (1, 2)], outer=False),
            loop([(0, 0), (8, 0), (8, 4), (0, 4)], outer=True),
        ]
        payload = {
            "flatPattern": {"width_in": 8, "length_in": 4, "preview2d": {"loops": preview_loops}},
            "material": {"thickness_in": 0.036, "kFactor": 0.44},
            "bends": [],
        }

        graph = EXPORTER._build_sheet_metal_graph_v4(payload)
        root = graph["panels"][0]
        diagnostics = graph["diagnostics"]

        self.assertEqual(root["outerLoop"], preview_loops[1]["points"])
        self.assertEqual(root["holeLoops"], [preview_loops[0]["points"]])
        self.assertEqual(diagnostics["rootLoopSourceIndex"], 1)
        self.assertEqual(diagnostics["rootLoopClassification"], "declared-outer")
        self.assertEqual(diagnostics["geometryAuthority"], "derived-preview-not-cad-panel-partition")

    def test_missing_outer_falls_back_to_largest_area_with_warning(self) -> None:
        preview_loops = [
            loop([(1, 1), (2, 1), (2, 2), (1, 2)], outer=False),
            loop([(0, 0), (6, 0), (6, 3), (0, 3)], outer=False),
        ]
        payload = {"flatPattern": {"preview2d": {"loops": preview_loops}}, "bends": []}

        graph = EXPORTER._build_sheet_metal_graph_v4(payload)
        diagnostics = graph["diagnostics"]

        self.assertEqual(graph["panels"][0]["outerLoop"], preview_loops[1]["points"])
        self.assertEqual(diagnostics["rootLoopClassification"], "largest-area-fallback")
        self.assertTrue(any(item.startswith("missing-declared-outer-loop") for item in diagnostics["warnings"]))


def v5_payload(outer_points, bends=None, holes=None, material=None):
    def closed(points):
        values = list(points)
        return values + [values[0]]

    loops = [loop(closed(outer_points), outer=True)]
    loops.extend(loop(closed(hole_points), outer=False) for hole_points in holes or [])
    loop_integrity = [
        {
            "loopIndex": index,
            "discontinuityCount": 0,
            "closureGap_in": 0.0,
        }
        for index in range(len(loops))
    ]
    return {
        "flatPattern": {"preview2d": {
            "surfaceType": "plane",
            "sourceFace": "topFace",
            "loops": loops,
            "loopIntegrity": loop_integrity,
        }},
        "material": material or {"thickness_in": 0.036, "kFactor": 0.44},
        "bends": bends or [],
    }


def vertical_bend(bend_id, x, y_start, y_end, sequence_hint=None):
    bend = {
        "id": bend_id,
        "isStraight": True,
        "curveType": "adsk::core::Line3D",
        "axis": "Y",
        "start_x_in": x,
        "end_x_in": x,
        "start_y_in": y_start,
        "end_y_in": y_end,
        "hinge_start_x_in": x,
        "hinge_start_y_in": y_start,
        "hinge_end_x_in": x,
        "hinge_end_y_in": y_end,
        "angle_deg": 90.0,
        "radius_in": 0.036,
        "direction": "UP",
    }
    if sequence_hint is not None:
        bend["sequenceHint"] = sequence_hint
    return bend


class PlanarSubdivisionV5Test(unittest.TestCase):
    def test_single_full_length_bend_is_a_qualified_two_face_graph(self) -> None:
        payload = v5_payload(
            [(0, 0), (10, 0), (10, 4), (0, 4)],
            [vertical_bend("B1", 4, 0, 4, 1)],
        )

        graph = EXPORTER._build_sheet_metal_graph(payload)

        self.assertEqual(graph["schemaVersion"], 5)
        self.assertEqual(graph["diagnostics"]["status"], "qualified")
        self.assertEqual(graph["materialBoundary"]["outerLoop"], payload["flatPattern"]["preview2d"]["loops"][0]["points"][:-1])
        self.assertEqual(graph["materialBoundary"]["holeLoops"], [])
        self.assertEqual(len(graph["panels"]), 2)
        self.assertEqual(len(graph["bendEdges"]), 1)
        self.assertEqual(graph["bendEdges"][0]["parentPanelId"], "ROOT")
        self.assertAlmostEqual(graph["diagnostics"]["partitionAreaError_in2"], 0.0)
        self.assertNotEqual(graph["panels"][0]["outerLoop"], graph["panels"][1]["outerLoop"])

    def test_hole_is_assigned_to_one_face_and_area_is_conserved(self) -> None:
        payload = v5_payload(
            [(0, 0), (10, 0), (10, 6), (0, 6)],
            [vertical_bend("B1", 5, 0, 6, 1)],
            holes=[[(1, 1), (2, 1), (2, 2), (1, 2)]],
        )

        graph = EXPORTER._build_sheet_metal_graph(payload)

        self.assertEqual(graph["schemaVersion"], 5)
        self.assertEqual(graph["materialBoundary"]["outerLoop"], payload["flatPattern"]["preview2d"]["loops"][0]["points"][:-1])
        self.assertEqual(graph["materialBoundary"]["holeLoops"], [
            payload["flatPattern"]["preview2d"]["loops"][1]["points"][:-1]
        ])
        self.assertEqual(sum(len(panel["holeLoops"]) for panel in graph["panels"]), 1)
        self.assertAlmostEqual(graph["diagnostics"]["expectedMaterialArea_in2"], 59.0)
        self.assertAlmostEqual(graph["diagnostics"]["partitionArea_in2"], 59.0)

    def test_concave_boundary_with_bend_stays_qualified(self) -> None:
        payload = v5_payload(
            [(0, 0), (8, 0), (8, 2), (4, 2), (4, 6), (0, 6)],
            [vertical_bend("B1", 2, 0, 6, 1)],
        )

        graph = EXPORTER._build_sheet_metal_graph(payload)

        self.assertEqual(graph["schemaVersion"], 5)
        self.assertEqual(graph["diagnostics"]["status"], "qualified")
        self.assertEqual(len(graph["panels"]), 2)
        self.assertEqual(graph["diagnostics"]["bendEdgeCount"], 1)

    def test_open_or_ambiguous_bend_falls_back_with_reason(self) -> None:
        payload = v5_payload(
            [(0, 0), (10, 0), (10, 4), (0, 4)],
            [vertical_bend("B1", 5, 1, 4, 1)],
        )

        graph = EXPORTER._build_sheet_metal_graph(payload)

        self.assertEqual(graph["schemaVersion"], 4)
        self.assertEqual(graph["diagnostics"]["v5Status"], "fallback")
        self.assertIn("unresolved-bend-adjacency", graph["diagnostics"]["v5FailureReason"])

    def test_gapped_hinge_segments_fall_back(self) -> None:
        bend = vertical_bend("B1", 5, 0, 4, 1)
        bend["hingeSegments"] = [
            [{"x_in": 5, "y_in": 0}, {"x_in": 5, "y_in": 1.5}],
            [{"x_in": 5, "y_in": 2.5}, {"x_in": 5, "y_in": 4}],
        ]

        graph = EXPORTER._build_sheet_metal_graph(
            v5_payload([(0, 0), (10, 0), (10, 4), (0, 4)], [bend]))

        self.assertEqual(graph["schemaVersion"], 4)
        self.assertIn("invalid-panel-loop",
                      graph["diagnostics"]["v5FailureReason"])

    def test_disjoint_same_operation_spans_create_compound_edges(self) -> None:
        bend = {
            "id": "B1", "sequenceHint": 1, "isStraight": True,
            "curveType": "adsk::core::Line3D", "axis": "X",
            "hinge_start_x_in": 0, "hinge_start_y_in": 1,
            "hinge_end_x_in": 6, "hinge_end_y_in": 1,
            "angle_deg": 90.0, "radius_in": 0.036, "direction": "UP",
            "hingeSegments": [
                [point(0, 1), point(2.9, 1)],
                [point(3.1, 1), point(6, 1)],
            ],
        }
        payload = v5_payload(
            [(0, 0), (2.9, 0), (2.9, 1), (3.1, 1), (3.1, 0),
             (6, 0), (6, 4), (3.1, 4), (3.1, 1.2), (2.9, 1.2),
             (2.9, 4), (0, 4)],
            [bend],
        )

        graph = EXPORTER._build_sheet_metal_graph(payload)

        self.assertEqual(graph["schemaVersion"], 5)
        self.assertEqual(len(graph["panels"]), 3)
        self.assertEqual(len(graph["bendEdges"]), 2)
        self.assertEqual([edge["sourceBendId"] for edge in graph["bendEdges"]], ["B1", "B1"])
        self.assertEqual([edge["operationRelationCount"] for edge in graph["bendEdges"]], [2, 2])
        self.assertEqual(sorted(edge["operationRelationIndex"] for edge in graph["bendEdges"]), [0, 1])

    def test_missing_loop_integrity_field_falls_back(self) -> None:
        payload = v5_payload(
            [(0, 0), (10, 0), (10, 4), (0, 4)],
            [vertical_bend("B1", 4, 0, 4, 1)],
        )
        del payload["flatPattern"]["preview2d"]["loopIntegrity"][0]["closureGap_in"]

        graph = EXPORTER._build_sheet_metal_graph(payload)

        self.assertEqual(graph["schemaVersion"], 4)
        self.assertIn("flat-pattern-loop-integrity-invalid:0",
                      graph["diagnostics"]["v5FailureReason"])

    def test_equal_largest_panels_require_declared_root(self) -> None:
        graph = EXPORTER._build_sheet_metal_graph(v5_payload(
            [(0, 0), (10, 0), (10, 4), (0, 4)],
            [vertical_bend("B1", 5, 0, 4, 1)],
        ))

        self.assertEqual(graph["schemaVersion"], 4)
        self.assertIn("ambiguous-root-panel-selection",
                      graph["diagnostics"]["v5FailureReason"])

    def test_panel_and_edge_ids_are_invariant_to_input_order(self) -> None:
        bends = [
            vertical_bend("B1", 3, 0, 4, 1),
            vertical_bend("B2", 8, 0, 4, 2),
        ]
        first = EXPORTER._build_sheet_metal_graph(v5_payload([(0, 0), (12, 0), (12, 4), (0, 4)], bends))
        second = EXPORTER._build_sheet_metal_graph(v5_payload(
            [(12, 4), (12, 0), (0, 0), (0, 4)], list(reversed(bends))))

        self.assertEqual(first["schemaVersion"], 5)
        self.assertEqual(second["schemaVersion"], 5)
        self.assertEqual(
            [(panel["panelId"], panel["parentPanelId"], panel["ownerBendId"]) for panel in first["panels"]],
            [(panel["panelId"], panel["parentPanelId"], panel["ownerBendId"]) for panel in second["panels"]],
        )
        self.assertEqual(
            [(edge["sourceBendId"], edge["parentPanelId"], edge["childPanelId"]) for edge in first["bendEdges"]],
            [(edge["sourceBendId"], edge["parentPanelId"], edge["childPanelId"]) for edge in second["bendEdges"]],
        )

    def test_tiny_sampled_boundary_gap_extends_hinge_to_form_partition(self) -> None:
        bend = vertical_bend("B1", 4, 0.008, 3.992, 1)
        bend["hingeSegments"] = [[point(4, 0.008), point(4, 3.992)]]

        graph = EXPORTER._build_sheet_metal_graph(
            v5_payload([(0, 0), (10, 0), (10, 4), (0, 4)], [bend]))

        self.assertEqual(graph["schemaVersion"], 5)
        self.assertEqual(len(graph["panels"]), 2)
        self.assertEqual(len(graph["diagnostics"]["hingeEndpointExtensions"]), 1)
        extension = graph["diagnostics"]["hingeEndpointExtensions"][0]
        self.assertEqual(extension["bendId"], "B1")
        self.assertAlmostEqual(extension["startExtension_in"], 0.008)
        self.assertAlmostEqual(extension["endExtension_in"], 0.008)


if __name__ == "__main__":
    unittest.main()

class IslandTabFixtureTest(unittest.TestCase):
    def test_island_tab_inside_slot_qualifies_v5(self):
        import json
        payload = json.loads((Path(__file__).parent / "fixtures" / "island-tab-gusset.json").read_text(encoding="utf-8"))
        graph = EXPORTER._build_sheet_metal_graph_v5(payload)
        self.assertEqual(graph["schemaVersion"], 5)
        self.assertEqual(len(graph["bendEdges"]) >= 6, True)

class EmbeddedStepTest(unittest.TestCase):
    def test_embed_and_extract_roundtrip(self):
        data = {"part": {}}
        step = b"ISO-10303-21;\nHEADER;ENDSEC;\nEND-ISO-10303-21;\n"
        model = EXPORTER.embed_step(data, step, "part.step")
        self.assertEqual(model["sizeBytes"], len(step))
        self.assertEqual(EXPORTER.extract_step(data), step)
        data["stepModel"]["sha256"] = "0" * 64
        with self.assertRaises(ValueError):
            EXPORTER.extract_step(data)

    def test_no_step_returns_none(self):
        self.assertIsNone(EXPORTER.extract_step({}))


class ShortSegmentIntersectionTest(unittest.TestCase):
    def test_short_perpendicular_segments_are_not_collinear(self):
        p = lambda x, y: {"x_in": x, "y_in": y}
        horizontal = {"start": p(-3.5658, 0.315), "end": p(-3.5608, 0.315)}
        far_vertical = {"start": p(-3.5658, 0.3327), "end": p(-3.5658, 0.3282)}
        self.assertEqual(EXPORTER._v5_segment_intersection_parameters(horizontal, far_vertical), [])
        touching = {"start": p(-3.5658, 0.3194), "end": p(-3.5658, 0.315)}
        self.assertTrue(EXPORTER._v5_segment_intersection_parameters(horizontal, touching))
