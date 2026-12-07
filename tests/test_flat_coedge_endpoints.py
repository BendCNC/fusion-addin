"""Check the native UV endpoint shortcut against the diagnostic sampler."""
import math
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from test_export_geometry import EXPORTER


class FlatCoedgeEndpointsTest(unittest.TestCase):
    def setUp(self):
        for kind in ("Line3D", "Arc3D", "Circle3D"):
            geometry_class = Mock()
            geometry_class.classType.return_value = kind
            patcher = patch.object(EXPORTER.adsk.core, kind, geometry_class, create=True)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.curve, self.surface = Mock(), Mock()
        self.geom = SimpleNamespace(objectType="Line3D")
        self.coedge = SimpleNamespace(edge=SimpleNamespace(geometry=self.geom),
                                      evaluator=self.curve, isOpposedToEdge=False)
        self.face = SimpleNamespace(evaluator=self.surface)
        self.curve.getParameterExtents.return_value = (True, 0.0, 1.0)
        self.curve.getLengthAtParameter.return_value = (True, 1.0)
        self.curve.getPointsAtParameters.side_effect = lambda params: (True, list(params))
        self.curve.getEndPoints.return_value = (True, 0.0, 1.0)
        self.surface.getPointsAtParameters.side_effect = self.surface_points

    @staticmethod
    def surface_points(uvs):
        return True, [SimpleNamespace(x=0.2541 + 3.14159 * u, y=-7.1828 * u) for u in uvs]

    def sample(self):
        return EXPORTER._sample_loop_edge_points(self.face, self.coedge)

    def test_exact_vertices_use_edge_order_and_ambiguous_rounding_falls_back(self):
        def vertex(x):
            return SimpleNamespace(isTolerant=False, geometry=SimpleNamespace(x=x, y=0.0))

        plane = SimpleNamespace(classType=lambda: "plane")
        self.face.geometry = SimpleNamespace(objectType="plane")
        self.face.assemblyContext = None
        self.coedge.edge.isTolerant = False
        self.coedge.edge.startVertex, self.coedge.edge.endVertex = vertex(2.54), vertex(5.08)
        self.coedge.isOpposedToEdge = True
        with patch.object(EXPORTER.adsk.core, "Plane", plane, create=True), \
                patch.object(EXPORTER, "_app", SimpleNamespace(pointTolerance=1e-6)):
            self.assertEqual(self.sample(), [{"x_in": 1.0, "y_in": 0.0}, {"x_in": 2.0, "y_in": 0.0}])
            self.curve.getEndPoints.assert_not_called()
            for start in (vertex(2.54 * 1.00005), vertex(5.08)):
                self.coedge.edge.startVertex = start
                self.assertIsNone(EXPORTER._flat_line_vertices(self.face, self.coedge))
            self.coedge.edge.startVertex = vertex(2.54)
            self.coedge.edge.startVertex.isTolerant = True
            self.assertIsNone(EXPORTER._flat_line_vertices(self.face, self.coedge))

    def test_uv_endpoints_keep_rounding_and_opposed_orientation(self):
        self.coedge.isOpposedToEdge = True
        points = self.sample()
        self.assertEqual(points, [{"x_in": 1.3369, "y_in": -2.8279}, {"x_in": 0.1, "y_in": 0.0}])
        self.curve.getParameterExtents.assert_not_called()
        self.curve.getLengthAtParameter.assert_not_called()
        self.curve.getPointsAtParameters.assert_not_called()
        self.surface.getPointsAtParameters.assert_called_once_with([0.0, 1.0])
        diagnostic, info = EXPORTER._sample_loop_edge_points_debug(self.face, self.coedge)
        self.assertEqual(points, diagnostic)
        self.assertTrue(info["extents_ok"] and info["curve_eval_ok"] and info["surface_eval_ok"])
        self.assertEqual((info["sample_count"], info["point2d_hits"], info["point3d_hits"]), (2, 2, 2))
        self.curve.getEndPoints.assert_called_once()

    def test_short_edge_deduplicates_after_rounding(self):
        self.surface.getPointsAtParameters.side_effect = lambda uvs: (
            True, [SimpleNamespace(x=1.0 + u * 0.00001, y=0.0) for u in uvs])
        self.assertEqual(self.sample(), [{"x_in": 0.3937, "y_in": 0.0}])
        self.curve.getParameterExtents.assert_not_called()

    def test_missing_endpoint_uses_original_parameters(self):
        expected, _ = EXPORTER._sample_loop_edge_points_debug(self.face, self.coedge)
        for ends in ((False, 0.0, 1.0), (True, None, 1.0), (True,), RuntimeError("unavailable")):
            with self.subTest(ends=ends):
                self.curve.reset_mock()
                self.curve.getEndPoints.side_effect = [ends]
                self.assertEqual(self.sample(), expected)
                self.curve.getParameterExtents.assert_called_once()
                self.curve.getPointsAtParameters.assert_called_once_with([0.0, 1.0])

    def test_invalid_surface_results_retry_original_sampler(self):
        expected, _ = EXPORTER._sample_loop_edge_points_debug(self.face, self.coedge)
        for surface_result in ((False, []), (True, [None]), (True, [None, None]),
                               (True, [SimpleNamespace(x=math.nan, y=1.0)] * 2)):
            with self.subTest(surface_result=surface_result):
                self.surface.reset_mock()
                self.surface.getPointsAtParameters.side_effect = [surface_result,
                                                                  self.surface_points([0.0, 1.0])]
                self.assertEqual(self.sample(), expected)
                self.assertEqual(self.surface.getPointsAtParameters.call_count, 2)

    def test_nurbs_keeps_arc_length_parameters(self):
        self.geom.objectType = "NurbsCurve3D"
        self.curve.getParameterAtLength.side_effect = lambda start, length: (True, math.sqrt(length))
        points = self.sample()
        self.assertEqual(len(points), 18)
        self.assertEqual(self.curve.getParameterAtLength.call_count, 16)
        self.curve.getEndPoints.assert_not_called()
        self.assertEqual(points, EXPORTER._sample_loop_edge_points_debug(self.face, self.coedge)[0])


if __name__ == "__main__":
    unittest.main()
