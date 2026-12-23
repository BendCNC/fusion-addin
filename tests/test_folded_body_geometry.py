"""Bend angle and direction read from the folded body (not Fusion's getBendInfo)."""
import json
import math
import os
import unittest

from test_export_geometry import EXPORTER

T = 0.06    # thickness, in
R = 0.03    # inner radius, in
K = 0.44
W = 2.0     # bend length (y), in
BASE = [(-3.0, 0.0), (0.0, 0.0), (0.0, W), (-3.0, W), (-3.0, 0.6), (-2.4, 0.6), (-2.4, 0.0)]


def _area(poly):
    return abs(sum(a[0] * b[1] - b[0] * a[1] for a, b in zip(poly, poly[1:] + poly[:1]))) / 2.0


def two_panel_part(turn_deg, direction):
    """Flat graph + folded faces of a base panel (notched, so not mirror-symmetric)
    with one child flange folded ``turn_deg`` toward flat +Z (UP) or -Z (DOWN)."""
    th = math.radians(turn_deg)
    ba = th * (R + K * T)
    child = [(ba, 0.0), (ba + 1.2, 0.0), (ba + 1.2, 0.5), (ba + 0.8, W), (ba, W)]
    graph = {"rootPanelId": "ROOT",
             "panels": [{"panelId": pid, "outerLoop": [{"x_in": x, "y_in": y} for x, y in poly], "holeLoops": []}
                        for pid, poly in (("ROOT", BASE), ("CHILD", child))],
             "bendEdges": [{"sourceBendId": "1", "parentPanelId": "ROOT", "childPanelId": "CHILD"}]}
    up = direction == "UP"
    cz = T + R if up else -R

    def fold(x, y, h):
        if x <= 0.0:
            return (x, y, h)
        u = x - ba
        rho = (R + T - h) if up else (R + h)
        if up:
            return (rho * math.sin(th) + u * math.cos(th), y, cz - rho * math.cos(th) + u * math.sin(th))
        return (rho * math.sin(th) + u * math.cos(th), y, cz + rho * math.cos(th) - u * math.sin(th))

    def plane(poly, h, normal):
        pts = [fold(x, y, h) for x, y in poly]
        c = tuple(sum(p[k] for p in pts) / len(pts) for k in range(3))
        return {"type": "plane", "normal": normal, "centroid": c, "area": _area(poly),
                "outline": [pts + pts[:1]]}

    s, c = math.sin(th), math.cos(th)
    child_top = (-s, 0.0, c) if up else (s, 0.0, c)
    faces = {
        "base_top": plane(BASE, T, (0.0, 0.0, 1.0)),
        "base_bot": plane(BASE, 0.0, (0.0, 0.0, -1.0)),
        "child_top": plane(child, T, child_top),
        "child_bot": plane(child, 0.0, tuple(-v for v in child_top)),
    }
    for name, radius in (("cyl_in", R), ("cyl_out", R + T)):
        faces[name] = {"type": "cylinder", "axis": (0.0, 1.0, 0.0), "origin": (0.0, 0.0, cz),
                       "radius": radius, "axialMin": 0.0, "axialMax": W}
    inner_side, outer_side = ("top", "bot") if up else ("bot", "top")
    neighbors = {
        "cyl_in": ["base_" + inner_side, "child_" + inner_side],
        "cyl_out": ["base_" + outer_side, "child_" + outer_side],
    }
    for n, cyl in (("base_top", None), ("base_bot", None), ("child_top", None), ("child_bot", None)):
        neighbors[n] = [k for k, v in neighbors.items() if k.startswith("cyl") and n in v]
    return graph, faces, neighbors


class FoldedBodyGeometryTest(unittest.TestCase):
    def test_partial_bend_angle_and_both_directions(self):
        for direction in ("UP", "DOWN"):
            graph, faces, nb = two_panel_part(38.6, direction)
            geo = EXPORTER._folded_body_bend_geometry(graph, faces, nb, T, K)
            rec = geo["bends"].get("1")
            self.assertIsNotNone(rec, geo["diag"])
            self.assertAlmostEqual(rec["turn_deg"], 38.6, places=1)
            self.assertAlmostEqual(rec["angle_deg"], 141.4, places=1)
            self.assertAlmostEqual(rec["radius_in"], R, places=4)
            self.assertEqual(rec["direction"], direction)

    def test_apply_overrides_flat_pattern_report(self):
        graph, faces, nb = two_panel_part(38.6, "UP")
        geo = EXPORTER._folded_body_bend_geometry(graph, faces, nb, T, K)
        bends = [{"id": 1, "angle_deg": 90.0, "direction": "DOWN", "radius_in": 0.1}]
        EXPORTER._apply_folded_body_geometry(bends, geo)
        b = bends[0]
        self.assertEqual((b["angle_deg"], b["direction"]), (141.4, "UP"))
        self.assertEqual((b["flatPatternAngle_deg"], b["reportedDirection"]), (90.0, "DOWN"))
        self.assertEqual((b["angleSource"], b["directionSource"]), ("foldedBody", "foldedBody"))

    def test_undetermined_side_keeps_direction(self):
        bends = [{"id": 1, "angle_deg": 90.0, "direction": "DOWN"}]
        EXPORTER._apply_folded_body_geometry(bends, {"bends": {"1": {
            "angle_deg": 135.0, "turn_deg": 45.0, "radius_in": 0.1, "direction": None}}})
        self.assertEqual((bends[0]["angle_deg"], bends[0]["direction"]), (135.0, "DOWN"))


class MeasuredRadiusTest(unittest.TestCase):
    def test_relief_cylinder_does_not_take_the_outer_skin(self):
        _, faces, nb = two_panel_part(90.0, "UP")
        # Coaxial relief cylinder smaller than the real inner skin, within the loose tolerance.
        faces["relief"] = dict(faces["cyl_in"], radius=R - 0.01, axialMax=0.2)
        nb["relief"] = list(nb["cyl_in"])
        spans = EXPORTER._folded_bend_spans(faces, nb, T)
        self.assertEqual([(s["inner"], s["outer"], s["thicknessMatched"]) for s in spans],
                         [("cyl_in", "cyl_out", True)])

    @staticmethod
    def _graph(lengths):
        return {"bendEdges": [
            {"sourceBendId": str(i + 1), "parentPanelId": "ROOT", "childPanelId": "P%d" % i,
             "signedSweepDegrees": 90.0, "childSideSign": 1,
             "hingeSegments": [[{"x_in": 0.0, "y_in": 0.0}, {"x_in": 0.0, "y_in": length}]]}
            for i, length in enumerate(lengths)]}

    @staticmethod
    def _span(length, radius=R, matched=True):
        return {"radius_in": radius, "length_in": length, "turn_deg": 90.0, "thicknessMatched": matched}

    def test_radius_recovered_only_with_full_unambiguous_coverage(self):
        recover = EXPORTER._measured_radii_without_panel_mapping
        graph = self._graph([2.0, 3.0])
        got = recover(graph, [self._span(3.0), self._span(2.0)])
        self.assertEqual(set(got), {"1", "2"})
        self.assertAlmostEqual(got["1"], R)
        for spans in ([], [self._span(2.0)],
                      [self._span(2.0), self._span(3.0, radius=0.06)],
                      [self._span(2.0), self._span(3.0, matched=False)],
                      [self._span(2.0), self._span(2.5)]):
            self.assertEqual(recover(graph, spans), {})

    def test_apply_keeps_reported_radius(self):
        graph, faces, nb = two_panel_part(38.6, "UP")
        geo = EXPORTER._folded_body_bend_geometry(graph, faces, nb, T, K)
        bends = [{"id": 1, "angle_deg": 90.0, "direction": "DOWN", "radius_in": 0.1}]
        EXPORTER._apply_folded_body_geometry(bends, geo)
        self.assertAlmostEqual(bends[0]["radius_in"], R, places=4)
        self.assertEqual((bends[0]["flatPatternRadius_in"], bends[0]["radiusSource"]), (0.1, "foldedCylinder"))


ASSETS = os.path.join(os.path.dirname(__file__), "..", "..", "assets", "bcbends")


@unittest.skipUnless(os.path.isdir(ASSETS), "bcbend assets not available")
class FoldedBodyMeshFixtureTest(unittest.TestCase):
    def _run(self, name):
        from mesh_faces import mesh_faces
        path = os.path.join(ASSETS, name)
        if not os.path.isfile(path):
            self.skipTest(name + " missing")
        d = EXPORTER.read_bend_file(path)
        faces, nb = mesh_faces(d["foldedReferenceMesh"])
        return EXPORTER._folded_body_bend_geometry(d["sheetMetalGraph"], faces, nb, d["material"]["thickness_in"],
                                                   d["material"].get("kFactor") or K)["bends"]

    def test_component_all_up_with_partial_b3(self):
        got = self._run("Component.bend")
        self.assertEqual({k: v["direction"] for k, v in got.items()},
                         {str(i): "UP" for i in range(1, 6)})
        self.assertAlmostEqual(got["3"]["turn_deg"], 40.0, delta=1.5)
        for sid in ("1", "2", "4", "5"):
            self.assertAlmostEqual(got[sid]["angle_deg"], 90.0, delta=1.0)

    def test_dp_bracket_matches_validated_body(self):
        got = self._run("DP Bracket.bend")
        self.assertEqual({k: (round(v["angle_deg"]), v["direction"]) for k, v in got.items()},
                         {"1": (141, "DOWN"), "2": (107, "UP"), "3": (90, "DOWN")})

    def test_battery_top_cover_symmetric_panels_resolved_by_hinges(self):
        # Every panel outline is mirror-symmetric; only where the bends attach tells
        # the sheet side. Fusion's flat pattern reported DOWN; the body is all UP.
        got = self._run("Battery Top Cover.bend")
        self.assertEqual({k: (round(v["angle_deg"]), v["direction"]) for k, v in got.items()},
                         {"1": (90, "UP"), "2": (90, "UP"), "3": (90, "UP")})


class OutlineChiralityTest(unittest.TestCase):
    def test_dense_index_returns_the_same_witness_and_distance_as_ring_order(self):
        points = [(0.01 + k * 0.0003, 0.02 + (k % 5) * 0.0002) for k in range(80)]
        # Signed zero distinguishes two coincident witnesses that compare equal.
        points.extend([(-0.0, 0.0), (0.0, 0.0), (-0.25, 1.0), (0.25, 1.0)])
        grid = EXPORTER._FbGrid(iter(points))
        self.assertIsNotNone(grid.tree)
        queries = [(0.0, 0.0), (0.0, 1.0), (-0.25, 1.0), (0.25, -0.25), (101.0, 1.0)]
        queries.extend((x * .00057, y * .00421) for x in range(72) for y in (0, 1, 6))
        for point in queries:
            old_q, old_distance = grid._nearest_in_rings(point)
            q, distance = grid.nearest(point)
            self.assertIs(q, old_q)
            self.assertEqual(distance, old_distance)

    def test_coarse_bound_keeps_equal_scores_and_rejects_only_losers(self):
        flat = [(0.0, 0.0), (1.25, -0.5), (1.25, 0.5), (0.0, 2.0)]
        placed = [(x + 0.1, y - 0.05) for x, y in flat]
        grid = EXPORTER._FbGrid(flat)
        exact = EXPORTER._fb_dense_chamfer(flat, grid, placed, EXPORTER._FbGrid(placed))
        for cutoff in (None, exact, math.nextafter(exact, 0.0), exact * 2):
            self.assertEqual(EXPORTER._fb_coarse_score(flat, grid, placed, cutoff), exact)
        self.assertIsNone(EXPORTER._fb_coarse_score(flat, grid, placed, exact / 4))

    def test_stationary_refinement_keeps_all_transforms_for_hinge_marks(self):
        outline = [(0.0, 0.0), (2.0, 0.0), (0.0, 2.0), (2.0, 2.0)]
        moved, steps = EXPORTER._fb_icp(outline, EXPORTER._FbGrid(outline), iterations=7)
        self.assertEqual(moved, outline)
        self.assertEqual(steps, [(0.0, (1.0, 1.0), (1.0, 1.0))] * 7)

    def test_nearest_covers_cell_boundaries_empty_rings_and_ties(self):
        points = [(-4.0, -2.0), (-0.001, 0.25), (0.249, 0.249),
                  (0.251, 0.249), (4.0, 5.0)]
        grid = EXPORTER._FbGrid(points)
        for x in (-4, -0.001, 0, 0.125, 0.249, 0.25, 0.251, 0.37, 4, 10):
            for y in (-2.0, 0, 0.249, 1, 5):
                nearest, distance = grid.nearest((x, y))
                self.assertIn(nearest, points)
                self.assertEqual(distance, min(math.hypot(x - px, y - py) for px, py in points))
        self.assertEqual(grid.nearest((0.25, 0.249))[0], (0.251, 0.249))

    def test_hinge_markers_break_symmetric_outline(self):
        rect = [[(0.0, 0.0), (10.0, 0.0), (10.0, 4.0), (0.0, 4.0), (0.0, 0.0)]]
        hinge = [(3.0, 4.0)]  # one off-centre bend on the top edge only
        # Folded face seen from its normal: same rectangle, hinge kept (direct pose).
        fit = EXPORTER._outline_chirality(rect, rect, hinge, hinge)
        self.assertEqual(len(fit), 4)
        self.assertAlmostEqual(fit[0], fit[1], delta=0.01)  # outline alone cannot tell
        self.assertLess(fit[2], 0.05)
        self.assertGreater(fit[3], 3.0)
        mirrored = [[(x, -y) for x, y in rect[0]]]
        fit = EXPORTER._outline_chirality(rect, mirrored, hinge, [(3.0, -4.0)])
        self.assertGreater(fit[2], 3.0)
        self.assertLess(fit[3], 0.05)


if __name__ == "__main__":
    unittest.main()
