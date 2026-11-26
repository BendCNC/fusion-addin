"""Boundary intersection reuse within a single Fusion extraction."""

import unittest
from unittest.mock import patch

from test_export_geometry import EXPORTER, v5_payload, vertical_bend


class ExportIntersectionsTest(unittest.TestCase):
    def payload(self, radius=0.05, x=4.0, start=0.03, end=3.97, height=4.0, holes=None):
        bend = vertical_bend("B1", x, start, end, 1)
        bend["radius_in"] = radius
        return v5_payload([(0, 0), (10, 0), (10, height), (0, height)], [bend], holes=holes)

    def checked_build(self, payload, export_state, expected_scans):
        EXPORTER.clear_graph_cache()
        expected = EXPORTER._build_sheet_metal_graph(payload)
        EXPORTER.clear_graph_cache()
        with patch.object(EXPORTER, "_v5_boundary_intersections",
                          wraps=EXPORTER._v5_boundary_intersections) as crossings:
            actual = EXPORTER._build_sheet_metal_graph(payload, export_state)
        self.assertEqual(crossings.call_count, expected_scans)
        self.assertEqual(actual, expected)
        return actual

    def test_radius_change_rechecks_endpoint_reach_in_both_directions(self):
        export_state = {}
        short = self.checked_build(self.payload(radius=0.02), export_state, 1)
        self.assertEqual(short["schemaVersion"], 4)
        long = self.checked_build(self.payload(radius=0.05), export_state, 0)
        self.assertEqual(long["schemaVersion"], 5)
        extension = long["diagnostics"]["hingeEndpointExtensions"][0]
        self.assertAlmostEqual(extension["startExtension_in"], 0.03)
        self.assertAlmostEqual(extension["endExtension_in"], 0.03)
        short_again = self.checked_build(self.payload(radius=0.02), export_state, 0)
        self.assertEqual(short_again, short)

    def test_external_boundary_and_hole_change_rescan_the_same_axis(self):
        export_state = {}
        self.checked_build(self.payload(), export_state, 1)
        taller = self.checked_build(self.payload(height=4.01), export_state, 1)
        self.assertEqual(taller["schemaVersion"], 5)
        self.assertAlmostEqual(taller["diagnostics"]["hingeEndpointExtensions"][0]["endExtension_in"], 0.04)
        hole = [(1.1, 1.1), (1.1, 1.3), (1.4, 1.3), (1.4, 1.1)]
        perforated = self.checked_build(self.payload(height=4.01, holes=[hole]), export_state, 1)
        self.assertEqual(perforated["schemaVersion"], 5)
        self.assertEqual(perforated["diagnostics"]["sourceSegmentCount"], 9)

    def test_new_endpoints_direction_and_new_export_have_independent_intersections(self):
        export_state = {}
        self.checked_build(self.payload(), export_state, 1)
        moved = self.checked_build(self.payload(x=3.0, start=0.01), export_state, 1)
        self.assertAlmostEqual(moved["diagnostics"]["hingeEndpointExtensions"][0]["startExtension_in"], 0.01)
        reverse = self.payload(x=3.0, start=3.97, end=0.01)
        swapped = self.checked_build(reverse, export_state, 1)
        self.assertAlmostEqual(swapped["diagnostics"]["hingeEndpointExtensions"][0]["startExtension_in"], 0.03)
        self.checked_build(reverse, export_state, 0)
        self.checked_build(reverse, {}, 1)
