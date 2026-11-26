import json
import math
import os
import random
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from test_export_geometry import EXPORTER, v5_payload, vertical_bend


def _brute_pairs(boxes):
    return [(i, j) for i in range(len(boxes)) for j in range(i + 1, len(boxes))
            if boxes[i][0] <= boxes[j][2] and boxes[j][0] <= boxes[i][2]
            and boxes[i][1] <= boxes[j][3] and boxes[j][1] <= boxes[i][3]]


def _random_boxes(rng, n):
    boxes = []
    for _ in range(n):
        x, y = rng.uniform(0, 20), rng.uniform(0, 20)
        boxes.append((x, y, x + rng.uniform(0, 3), y + rng.uniform(0, 3)))
    return boxes


def _p(points):
    return [{"x_in": float(x), "y_in": float(y)} for x, y in points]


def _ray_cast(point, points):
    x, y = point
    inside = False
    n = len(points)
    for i in range(n):
        ax, ay = points[i]
        bx, by = points[(i + 1) % n]
        if (ay > y) != (by > y) and x < (bx - ax) * (y - ay) / (by - ay) + ax:
            inside = not inside
    return inside


class BoxPruningEqualityTest(unittest.TestCase):
    def test_hole_bounds_preserve_contact_and_containment_diagnostics(self):
        def square(x, y, side):
            return _p([(x, y), (x + side, y), (x + side, y + side), (x, y + side)])

        outer, first = square(-1, -1, 8), square(0, 0, 2)
        with patch.object(EXPORTER, "_v5_face_sample", wraps=EXPORTER._v5_face_sample) as sample:
            EXPORTER._v5_validate_material_loops(outer, [first, square(3, 0, 1), square(5, 0, 1)])
            sample.assert_not_called()
        # The tiny positive gap falls within the original intersection predicate's tolerance.
        for other in (square(2.00003, 0, 1), square(1.5, 1.5, 1)):
            with self.subTest(other=other), self.assertRaisesRegex(ValueError, "material-holes-intersect:0:1"):
                EXPORTER._v5_validate_material_loops(outer, [first, other])
        for holes in ([first, square(0.5, 0.5, 1)], [square(0.5, 0.5, 1), first]):
            with self.subTest(holes=holes), self.assertRaisesRegex(ValueError, "nested-material-holes-unsupported:0:1"):
                EXPORTER._v5_validate_material_loops(outer, holes)

    def test_box_pairs_match_brute_force(self):
        rng = random.Random(7)
        for n in (0, 1, 2, 10, 80):
            boxes = _random_boxes(rng, n)
            self.assertEqual(EXPORTER._v5_box_pairs(boxes), _brute_pairs(boxes))

    def test_cross_box_pairs_match_brute_force(self):
        rng = random.Random(11)
        left, right = _random_boxes(rng, 40), _random_boxes(rng, 35)
        brute = [(i, j) for i in range(len(left)) for j in range(len(right))
                 if left[i][0] <= right[j][2] and right[j][0] <= left[i][2]
                 and left[i][1] <= right[j][3] and right[j][1] <= left[i][3]]
        self.assertEqual(EXPORTER._v5_cross_box_pairs(left, right), brute)

    def test_segment_boxes_include_tolerant_endpoints_and_extrapolated_crossings(self):
        tolerance = EXPORTER._V5_TOPOLOGY_TOLERANCE_IN
        rng = random.Random(1905)
        hit_count = 0
        for length in (0.0, tolerance / 2, tolerance * 1.001, 0.003, 0.1, 1.0, 40.0, 600.0):
            for trial in range(80):
                x, y = rng.uniform(-60, 60), rng.uniform(-60, 60)
                direction = rng.uniform(-math.pi, math.pi)
                dx, dy = math.cos(direction), math.sin(direction)
                start, end = _p([(x, y), (x + dx * length, y + dy * length)])
                box = EXPORTER._v5_segment_box(start, end)
                # Beyond the end along the axis and offset on both sides of the segment.
                endpoint = _p([(end['x_in'] + tolerance * (0.7 * dx - 0.7 * dy),
                                end['y_in'] + tolerance * (0.7 * dy + 0.7 * dx))])[0]
                if EXPORTER._v5_point_on_segment(endpoint, start, end):
                    self.assertTrue(box[0] <= endpoint['x_in'] <= box[2] and box[1] <= endpoint['y_in'] <= box[3])
                # Include (near-)parallel endpoint pairs and parametric crossings beyond an endpoint.
                angle = (0.0, 0.5 * tolerance, math.pi / 2, rng.uniform(-math.pi, math.pi))[trial % 4]
                sx, sy = math.cos(direction + angle), math.sin(direction + angle)
                shift = rng.uniform(-1, 1) * tolerance * length
                px = end['x_in'] + shift * dx
                py = end['y_in'] + shift * dy
                other_length = rng.choice((tolerance / 2, 0.005, 1.0, 60.0))
                a, b = _p([(px - sx * other_length, py - sy * other_length),
                           (px + sx * other_length, py + sy * other_length)])
                other = EXPORTER._v5_segment_box(a, b)
                for left, right in ((dict(start=start, end=end), dict(start=a, end=b)),
                                    (dict(start=a, end=b), dict(start=start, end=end))):
                    if EXPORTER._v5_segment_intersection_parameters(left, right):
                        hit_count += 1
                        self.assertEqual(_brute_pairs([box, other]), [(0, 1)])
        self.assertGreater(hit_count, 500)

    def test_point_in_loop_matches_ray_cast_and_boundary(self):
        loop = [(0, 0), (6, 0), (6, 2), (3, 2), (3, 5), (0, 5)]
        rng = random.Random(3)
        for _ in range(400):
            p = (round(rng.uniform(-1, 7), 3) + 0.0005, round(rng.uniform(-1, 6), 3) + 0.0005)
            self.assertEqual(EXPORTER._v5_point_in_loop(_p([p])[0], _p(loop)), _ray_cast(p, loop), p)
        self.assertTrue(EXPORTER._v5_point_in_loop(_p([(3, 3)])[0], _p(loop)))
        self.assertFalse(EXPORTER._v5_point_in_loop(_p([(3, 3)])[0], _p(loop), include_boundary=False))

    def test_loop_intersection_checks(self):
        square = _p([(0, 0), (4, 0), (4, 4), (0, 4)])
        self.assertFalse(EXPORTER._v5_loop_self_intersects(square))
        self.assertTrue(EXPORTER._v5_loop_self_intersects(_p([(0, 0), (4, 4), (4, 0), (0, 4)])))
        self.assertTrue(EXPORTER._v5_loops_intersect(square, _p([(2, 2), (6, 2), (6, 6), (2, 6)])))
        self.assertFalse(EXPORTER._v5_loops_intersect(square, _p([(5, 5), (6, 5), (6, 6), (5, 6)])))

    def test_material_hole_bounds_match_individual_queries_at_edges_and_interiors(self):
        outer = _p([(-1, -1), (20, -1), (20, 3), (-1, 3)])
        holes = [_p([(x, 0), (x + 1, 0), (x, 1)]) for x in range(0, 18, 2)] + [[]]
        tiny = EXPORTER._V5_TOPOLOGY_TOLERANCE_IN / 2
        queries = _p([(x + dx, y) for x in range(0, 18, 2)
                      for dx, y in ((0, 0), (-tiny, 0), (tiny, 0), (0.5, 0.5),
                                    (0.2, 0.5), (0.8, 0.8), (1.5, 0.5))])
        def query():
            return [EXPORTER._v5_point_in_material(p, outer, holes, mode)
                    for p in queries for mode in (False, True)]
        with patch.object(EXPORTER, '_V5_LOOP_CACHE', None):
            expected = query()
        with patch.object(EXPORTER, '_V5_LOOP_CACHE', {}):
            self.assertEqual(query(), expected)

    def test_indexed_ray_and_tolerant_boundary_match_full_scan_at_every_vertex(self):
        loop = _p([(math.cos(k * math.pi / 40), math.sin(k * math.pi / 40)) for k in range(80)])
        tiny = EXPORTER._V5_TOPOLOGY_TOLERANCE_IN / 2
        points = [dict(x_in=v["x_in"] + dx, y_in=v["y_in"] + dy) for v in loop
                  for dx, dy in ((0, 0), (tiny, 0), (0, -tiny), (-1.5, 0))]
        with patch.object(EXPORTER, "_V5_LOOP_CACHE", None):
            dense = [EXPORTER._v5_point_in_loop(p, loop, boundary) for p in points for boundary in (False, True)]
        with patch.object(EXPORTER, "_V5_LOOP_CACHE", {}):
            self.assertIsNotNone(EXPORTER._v5_loop_data(loop)[4])
            self.assertEqual(dense, [EXPORTER._v5_point_in_loop(p, loop, boundary)
                                     for p in points for boundary in (False, True)])


class ProjectionBoundsTest(unittest.TestCase):
    def test_keeps_boundary_candidates_in_sorted_projection_index(self):
        tol = 2e-4
        loop = _p([(0, 0), (0, 1), (2, 1), (2, 0), (0, 0)])
        points = sorted([(-tol, .5), (-tol - 1e-10, .5), (tol, .6),
                         (1, -tol), (1, -tol - 1e-10), (0, .5), (0, 0), (4, .5)])
        got = EXPORTER._v5_outline_projections(loop, points, tol)
        self.assertEqual(got, {(-tol, .5): (0, .5), (tol, .6): (0, .6), (1, -tol): (1, 0)})

    def test_candidate_at_diagonal_requires_exact_projection(self):
        loop = _p([(-1, -1), (1, 1), (2, -1)])
        points = sorted([(0, .0002), (0, .001), (.25, .25), (-1.00001, -.99999)])
        got = EXPORTER._v5_outline_projections(loop, points)
        self.assertEqual(set(got), {(0, .0002)})
        self.assertAlmostEqual(got[(0, .0002)][0], .0001)
        self.assertAlmostEqual(got[(0, .0002)][1], .0001)


class SingleRootStepTest(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.path = os.path.join(self.folder.name, "single.step")
        self.manager = Mock()
        self.root = SimpleNamespace(bRepBodies=Mock(count=1), occurrences=Mock(count=0),
                                    meshBodies=Mock(count=0))
        self.root.parentDesign = SimpleNamespace(rootComponent=self.root, exportManager=self.manager)
        self.body = SimpleNamespace(parentComponent=self.root, isSolid=True, isVisible=True, assemblyContext=None)
        self.root.bRepBodies.item.return_value = self.body

    def test_accepts_one_solid_and_rejects_empty_assembly_surface_and_wire(self):
        solid = b"#21=MANIFOLD_SOLID_BREP('one',#20);\n"
        for stream, expected in [(solid, solid), (b"#42=PRODUCT('empty');", None), (solid + solid, None),
                                 (solid + b"#80=SHELL_BASED_SURFACE_MODEL('',(#70));", None),
                                 (solid + b"#81=GEOMETRIC_CURVE_SET('',(#71));", None)]:
            with self.subTest(stream=stream):
                with open(self.path, "wb") as out:
                    out.write(stream)
                self.assertEqual(EXPORTER._single_component_step_bytes(self.body, self.path), expected)

    def test_hidden_nested_other_bodies_and_assembly_proxies_require_isolation(self):
        for owner, name, value in [(self.body, "assemblyContext", object()), (self.body, "isVisible", False),
                                   (self.body, "isSolid", False), (self.root.occurrences, "count", 1),
                                   (self.root.bRepBodies, "count", 2), (self.root.meshBodies, "count", 1),
                                   (self.root.parentDesign, "rootComponent", object())]:
            with self.subTest(attribute=name, value=value), patch.object(owner, name, value):
                self.assertIsNone(EXPORTER._single_component_step_bytes(self.body, self.path))
        self.manager.execute.assert_not_called()

    def test_occurrence_requires_unique_visible_identity_transform(self):
        identity = (1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1)
        transform = Mock()
        transform.asArray.return_value = identity
        occurrence = SimpleNamespace(isVisible=True, transform2=transform)
        matches = Mock(count=1)
        matches.item.return_value = occurrence
        top = Mock()
        top.allOccurrencesByComponent.return_value = matches
        self.root.parentDesign.rootComponent = top
        with open(self.path, "wb") as stream:
            stream.write(b"#1=MANIFOLD_SOLID_BREP('one',#2);\n")
        self.assertIsNotNone(EXPORTER._single_component_step_bytes(self.body, self.path))
        self.manager.reset_mock()
        for owner, name, value in [(matches, "count", 2), (occurrence, "isVisible", False)]:
            with patch.object(owner, name, value):
                self.assertIsNone(EXPORTER._single_component_step_bytes(self.body, self.path))
        transform.asArray.return_value = (1, 0, 0, 10, *identity[4:])
        self.assertIsNone(EXPORTER._single_component_step_bytes(self.body, self.path))
        self.manager.execute.assert_not_called()


class CoedgeLengthInversionTest(unittest.TestCase):
    class Point:
        def __init__(self, x):
            self.x, self.y = x, 0.0

        def distanceTo(self, other):
            return abs(self.x - other.x)

    def evaluator(self):
        # A unit-length straight locus with a nonlinear UV parameter.
        evaluator = Mock()
        evaluator.getParameterExtents.return_value = True, 0.0, 1.0
        evaluator.getLengthAtParameter.return_value = True, 1.0
        evaluator.getParameterAtLength.side_effect = lambda _, length: (True, math.sqrt(length))
        evaluator.getPointsAtParameters.side_effect = lambda params: (
            True, [self.Point(t * t) for t in params])
        return evaluator

    def setUp(self):
        self.native, self.transient = self.evaluator(), self.evaluator()
        self.coedge = SimpleNamespace(geometry=SimpleNamespace(evaluator=self.transient),
                                      edge=SimpleNamespace(geometry=SimpleNamespace(objectType="NurbsCurve3D")),
                                      evaluator=self.native, isParamReversed=False, isOpposedToEdge=True)
        caster = SimpleNamespace(cast=lambda g: g)
        p = patch.object(EXPORTER.adsk.core, "NurbsCurve2D", caster, create=True)
        p.start()
        self.addCleanup(p.stop)
        self.face = SimpleNamespace(evaluator=SimpleNamespace(getPointsAtParameters=lambda pts: (True, pts)))

    def test_mismatch_in_trim_length_or_uv_orientation_uses_native(self):
        def select():
            return EXPORTER._validated_coedge_samples(self.coedge, self.native, self.face.evaluator,
                                                       0.0, 1.0, 1.0, 18)[0]
        self.assertEqual(len(select()), 18)
        with patch.object(self.coedge, "isParamReversed", True):
            self.assertEqual(len(select()), 18)
            with patch.object(self.transient, "getParameterAtLength", return_value=(True, 0.9)):
                self.assertIsNone(select())
        for evaluation, result in [("getParameterExtents", (True, .0001, 1.0)),
                                   ("getLengthAtParameter", (True, 1.01)),
                                   ("getPointsAtParameters", (True, [self.Point(1-t) for t in (0,.25,.75,1)])),
                                   ("getPointsAtParameters", (False, []))]:
            with self.subTest(evaluation=evaluation, result=result):
                with patch.object(self.transient, evaluation, return_value=result):
                    self.assertIsNone(select())
        with patch.object(self.transient, "getParameterExtents", side_effect=RuntimeError("unavailable")):
            self.assertIsNone(select())

    def test_arc_length_samples_keep_native_shape_order_rounding_and_fallback(self):
        with patch.object(EXPORTER, "_validated_coedge_samples", return_value=(None, None)):
            expected = EXPORTER._sample_loop_edge_points(self.face, self.coedge)
        self.assertGreater(len(expected), 2)
        self.assertGreater(expected[0]["x_in"], expected[-1]["x_in"])
        self.native.getParameterAtLength.reset_mock()
        self.assertEqual(EXPORTER._sample_loop_edge_points(self.face, self.coedge), expected)
        self.native.getParameterAtLength.assert_not_called()
        self.assertGreater(self.transient.getParameterAtLength.call_count, 0)
        self.transient.getParameterAtLength.side_effect = RuntimeError("transient inversion failed")
        self.assertEqual(EXPORTER._sample_loop_edge_points(self.face, self.coedge), expected)
        self.assertGreater(self.native.getParameterAtLength.call_count, 0)

    def test_unsupported_combined_uv_batch_retains_transient_parameters(self):
        expected = EXPORTER._sample_loop_edge_points(self.face, self.coedge)
        evaluate = self.native.getPointsAtParameters.side_effect
        self.native.getPointsAtParameters.side_effect = (
            lambda params: (False, []) if len(params) > 18 else evaluate(params))
        self.native.getParameterAtLength.reset_mock()
        self.assertEqual(EXPORTER._sample_loop_edge_points(self.face, self.coedge), expected)
        self.native.getParameterAtLength.assert_not_called()


class GraphCacheEqualityTest(unittest.TestCase):
    def _payload(self):
        return v5_payload([(0, 0), (10, 0), (10, 6), (0, 6)],
                          [vertical_bend("B1", 5, 0, 6, 1)],
                          holes=[[(1, 1), (2, 1), (2, 2), (1, 2)]])

    def test_cached_build_equals_fresh_build_and_tracks_bend_fields(self):
        EXPORTER.clear_graph_cache()
        fresh = json.dumps(EXPORTER._build_sheet_metal_graph(self._payload()), sort_keys=True)
        cached = json.dumps(EXPORTER._build_sheet_metal_graph(self._payload()), sort_keys=True)
        self.assertEqual(fresh, cached)
        changed = self._payload()
        changed["bends"][0]["direction"] = "DOWN"
        changed["bends"][0]["angle_deg"] = 45.0
        self.assertEqual(json.loads(fresh)["schemaVersion"], 5)
        hit = EXPORTER._build_sheet_metal_graph(changed)
        EXPORTER.clear_graph_cache()
        miss = EXPORTER._build_sheet_metal_graph(changed)
        self.assertEqual(json.dumps(hit, sort_keys=True), json.dumps(miss, sort_keys=True))
        self.assertNotEqual(json.dumps(hit, sort_keys=True), fresh)


def _planner_dir():
    unfold = tempfile.mkdtemp()
    os.makedirs(os.path.join(unfold, "tools"))
    open(os.path.join(unfold, "tools", "plan_sequence.mjs"), "w").close()
    return unfold


def _fake_runner(calls, quick_clear):
    def runner(args, timeout):
        calls.append(list(args))
        if args[1:3] == ["-c", "import shapely"]:
            return 0, "", ""
        if args[1] == "-c":
            return 1, "", "unavailable"
        if str(args[1]).endswith("import_bend_package.py"):
            return 0, "", ""
        if "--output" in args:
            out = args[args.index("--output") + 1]
            full = "options-full" in args[args.index("--options") + 1]
            clear = full or quick_clear
            with open(out, "w", encoding="utf-8") as f:
                json.dump({"status": "clear", "completeGeometricRouteSampleClear": clear,
                           "stages": [{}, {}] if full else [{}]}, f)
            return 0, "", ""
        return 0, json.dumps({"pass": True}), ""
    return runner


class PlannerFlowTest(unittest.TestCase):
    def test_plan_cache_invalidation_and_current_source_identity(self):
        from copy import deepcopy
        meta = {"sourceGenerator": {"build": "a"}, "sourceMetadata": {"exportDate": "today"},
                "sourceSha256": {"part.bend": "a"}, "validation": {"sourceSha256": "a"},
                "sourceHashes": {"bendSha256": "a", "embeddedStepSha256": "unchanged"}}
        model = {"metadata": meta, "bends": [{"id": "B1", "angle": 90}]}
        payload = {"exportDate": "today", "generator": {"build": "a"}, "material": {"t": 2}}
        args = [model, payload, {"positions": [0, 1]}, {"tooling.json": "A", "fingers.json": "F"},
                True, {"allowFlangeFallback": False}, "v6-sha256:abc"]
        key = EXPORTER._plan_cache_key(*args)
        newer = deepcopy(args)
        newer[0]["metadata"]["sourceMetadata"]["exportDate"] = newer[1]["exportDate"] = "tomorrow"
        newer[0]["metadata"]["sourceGenerator"]["build"] = newer[1]["generator"]["build"] = "b"
        newer[0]["metadata"]["sourceSha256"]["part.bend"] = "b"
        newer[0]["metadata"]["validation"]["sourceSha256"] = newer[0]["metadata"]["sourceHashes"]["bendSha256"] = "b"
        self.assertEqual(key, EXPORTER._plan_cache_key(*newer))
        for idx, field, changed in [(0, "bends", []), (1, "material", {}), (2, "positions", [1, 0]),
                                    (3, "tooling.json", "B"), (3, "fingers.json", "G"),
                                    (5, "allowFlangeFallback", True)]:
            trial = deepcopy(args)
            trial[idx][field] = changed
            self.assertNotEqual(key, EXPORTER._plan_cache_key(*trial))
        self.assertNotEqual(key, EXPORTER._plan_cache_key(*args[:-1], "v6-sha256:def"))

    def test_tooling_block_never_starts_search_when_model_is_authoritative(self):
        from unittest.mock import patch
        data = self._bend_data("foldedBody")
        calls = []
        blocked = {"status": "TOOLING_RULES_BLOCKED", "dieRuleDecision": {"thicknessMm": 2.5,
                   "blockedBend": {"label": "B3", "flangeMm": 8.15, "maxOpeningByFlangeMm": 11.53,
                                   "minOpeningMm": 12.5, "blockedBy": ["DIE_MIN_FLANGE_EXCEEDS_PART",
                                   "DIE_OPENING_BELOW_MIN_THICKNESS_RATIO"]}}, "stages": []}
        with patch.object(EXPORTER, "_preflight_tooling", return_value=blocked):
            result = self._plan(data, _fake_runner(calls, True))
        self.assertFalse(any("plan_sequence.mjs" in str(c) or "verify_final_shape.mjs" in str(c) for c in calls))
        self.assertFalse(result["verified"])
        self.assertIn("B3", result["failure"]["reason"])
        self.assertIn("12.50", " ".join(result["failure"]["lines"]))
        self.assertEqual(data["unfoldPlan"]["stages"], [])

    def _bend_data(self, source):
        return {"material": {"thickness_in": 0.06},
                "flatPattern": {"bend_method": "flatPatternBendLines"},
                "bends": [{"id": "B1", "directionSource": source}],
                "foldedReferenceMesh": {"vertices": [], "triangles": []}}

    def _plan(self, bend_data, runner):
        settings = {"unfoldDir": _planner_dir(), "unfoldPython": sys.executable}
        orig = EXPORTER._verify_final_shape
        EXPORTER._verify_final_shape = lambda *a, **k: {"pass": True}
        try:
            return EXPORTER.plan_bend_sequence(bend_data, settings, runner)
        finally:
            EXPORTER._verify_final_shape = orig

    def test_folded_body_directions_skip_reference_and_side_correction(self):
        self.assertTrue(EXPORTER._directions_from_folded_body(self._bend_data("foldedBody")))
        self.assertFalse(EXPORTER._directions_from_folded_body(self._bend_data("foldedSkin")))
        calls = []
        orig = EXPORTER._correct_bend_sides
        EXPORTER._correct_bend_sides = lambda *a, **k: self.fail("side correction must be skipped")
        try:
            self._plan(self._bend_data("foldedBody"), _fake_runner(calls, True))
        finally:
            EXPORTER._correct_bend_sides = orig
        self.assertFalse(any("--reference" in c for c in calls))

    def test_other_directions_still_validate_against_reference(self):
        calls = []
        orig = EXPORTER._correct_bend_sides
        EXPORTER._correct_bend_sides = lambda *a, **k: []
        try:
            self._plan(self._bend_data("foldedSkin"), _fake_runner(calls, True))
        finally:
            EXPORTER._correct_bend_sides = orig
        self.assertEqual(sum("--reference" in c for c in calls), 1)

    def test_parallel_full_pass_used_when_quick_pass_is_not_clear(self):
        calls, spawned, killed = [], [], []
        base = _fake_runner(calls, False)

        class Job:
            def __init__(self, args):
                self.args, self.started = args, 0.0
                spawned.append(args)
                self.result = base(args, 60)

            def poll(self):
                return 0

            def collect(self):
                return self.result

            def kill(self):
                killed.append(self.args)

        def runner(args, timeout):
            return base(args, timeout)
        runner.spawn = Job
        runner.wait = lambda job, timeout: job.collect()
        result = self._plan(self._bend_data("foldedBody"), runner)
        opts = [os.path.basename(a[a.index("--options") + 1]) for a in spawned]
        # Advanced starts with the quick pass and its verified route ends the
        # planning: the original/expanded full race never starts.
        self.assertEqual(opts, ["options-full-advanced.json", "options.json"])
        self.assertTrue(result["verified"])
        self.assertEqual(result["strokes"], 2)

    def test_raced_variants_keep_priority(self):
        work = tempfile.mkdtemp()
        out = os.path.join(work, "plan.json")
        states = {"original": (None, False), "expanded": (0, True), "advanced": (None, True)}

        class Job:
            def __init__(self, args):
                self.name = args[0]
                self.killed = False

            def poll(self):
                return states[self.name][0]

            def collect(self):
                return 0, self.name, ""

            def kill(self):
                self.killed = True

        variants = []
        for name in ("original", "expanded", "advanced"):
            path = os.path.join(work, name + ".json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"completeGeometricRouteSampleClear": states[name][1], "v": name}, f)
            variants.append((name, [name], path))
        job = EXPORTER._RacedPlanJob(Job, variants, out)
        self.assertIsNone(job.poll())  # original still running: expanded must wait
        states["original"] = (0, False)
        self.assertEqual(job.poll(), 0)
        self.assertEqual(job.collect()[1], "expanded")
        with open(out, encoding="utf-8") as f:
            self.assertEqual(json.load(f)["v"], "expanded")
        self.assertTrue(job.jobs[2][1].killed)

    def test_parallel_full_pass_dropped_when_quick_pass_clear(self):
        calls, waited = [], []
        base = _fake_runner(calls, True)

        class Job:
            def __init__(self, args):
                self.args, self.started = args, 0.0
                self.advanced = "options-full-advanced.json" in " ".join(args)

            def poll(self):
                return None if self.advanced else 0

            def collect(self):
                return base(self.args, 60)

            def kill(self):
                pass

        def runner(args, timeout):
            return base(args, timeout)
        runner.spawn = Job
        runner.wait = lambda job, timeout: waited.append(job) or job.collect()
        result = self._plan(self._bend_data("foldedBody"), runner)
        # Only the quick/advanced race is awaited; the full race never starts.
        self.assertEqual([type(j).__name__ for j in waited], ["_QuickOrAdvancedJob"])
        self.assertEqual(result["strokes"], 1)

    def _quick_race(self, quick_changes, advanced_changes, quick_code=None, reference=None,
                    quick_cost=None, advanced_cost=None, preferred=None):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        jobs = []
        paths = []
        for name, changes, code, details in (("quick", quick_changes, quick_code, quick_cost),
                                              ("advanced", advanced_changes, 0, advanced_cost)):
            path = os.path.join(work.name, name + ".json")
            job = Mock(args=[name], started=EXPORTER.time.time())
            job.poll.return_value = code
            job.collect.side_effect = lambda job=job, name=name: (job.poll.return_value, name, "")
            plan = {"completeGeometricRouteSampleClear": changes is not None, "toolChangeEvents": changes,
                    "toolingPreference": {"applied": preferred == name}}
            if details:
                plan["cost"] = dict(details, toolChangeEvents=changes)
            if name == "quick" and reference:
                job.args += ["--reference", "cad.json"]
                plan["inputValidation"] = {"status": reference}
            with open(path, "w", encoding="utf-8") as f:
                json.dump(plan, f)
            jobs.append(job)
            paths.append(path)
        return EXPORTER._QuickOrAdvancedJob(*jobs, paths[1], paths[0], timeout=30)

    def test_verified_zero_change_advanced_ends_quick_pass_early(self):
        race = self._quick_race(2, 0)
        self.assertEqual(race.poll(), 0)
        self.assertTrue(race.advanced_won)
        race.quick.kill.assert_called_once()
        self.assertEqual(race.collect()[1], "advanced")

    def test_zero_change_tie_preserves_design_rank_within_first_budget(self):
        race = self._quick_race(0, 0)
        race.ranked_until = race.started + 10
        self.assertIsNone(race.poll())
        race.quick.poll.return_value = 0
        self.assertEqual(race.collect()[1], "quick")

    def test_zero_change_does_not_wait_through_additional_design_searches(self):
        race = self._quick_race(None, 0)
        race.ranked_until = race.started - 1
        self.assertEqual(race.collect()[1], "advanced")

    def test_advanced_three_changes_waits_for_ranked_zero_under_any_completion_order(self):
        for quick_code in (None, 0):
            with self.subTest(quick_code=quick_code):
                race = self._quick_race(0, 3, quick_code)
                if quick_code is None:
                    self.assertIsNone(race.poll())
                    race.quick.kill.assert_not_called()
                    race.quick.poll.return_value = 0
                self.assertEqual(race.collect()[1], "quick")
                self.assertFalse(race.advanced_won)

    def test_two_completed_routes_compare_change_classes_then_tool_preference(self):
        edits = dict(fullChangeEvents=0, partialChangeEvents=0, segmentEditEvents=1)
        profile = dict(fullChangeEvents=0, partialChangeEvents=1, segmentEditEvents=0)
        for a, q, pref, want in ((edits, profile, "quick", "advanced"), (edits, edits, "quick", "quick"),
                                 (edits, edits, "advanced", "advanced"), (edits, edits, None, "quick")):
            with self.subTest(pref=pref, want=want):
                race = self._quick_race(1, 1, 0, quick_cost=q, advanced_cost=a, preferred=pref)
                self.assertEqual(race.collect()[1], want)
        both_profiles = dict(fullChangeEvents=1, partialChangeEvents=0, segmentEditEvents=0)
        two_edits = dict(fullChangeEvents=0, partialChangeEvents=0, segmentEditEvents=2)
        race = self._quick_race(1, 2, 0, quick_cost=both_profiles, advanced_cost=two_edits, preferred="quick")
        self.assertEqual(race.collect()[1], "advanced")

    def test_advanced_fallback_on_quick_search_budget_and_process_deadline(self):
        race = self._quick_race(None, 3, 2, reference="INPUT_CONSISTENT")
        self.assertEqual(race.collect()[1], "advanced")
        race = self._quick_race(None, 3)
        race.started -= 31
        self.assertEqual(EXPORTER._wait_background(race, 30)[1], "advanced")
        race.quick.kill.assert_called_once()

    def test_advanced_cannot_bypass_required_cad_validation(self):
        for status, code in (("INPUT_MISMATCH", EXPORTER.INPUT_MISMATCH_EXIT),
                             ("SHAPE_MISMATCH_UNEXPLAINED", 2)):
            race = self._quick_race(None, 0, reference=status)
            self.assertIsNone(race.poll())
            race.quick.poll.return_value = code
            self.assertEqual(race.collect()[0], EXPORTER.INPUT_MISMATCH_EXIT)
            self.assertFalse(race.advanced_won)
        race = self._quick_race(None, 0, 1, reference="NO_REFERENCE")
        with self.assertRaisesRegex(RuntimeError, "input CAD reference"):
            EXPORTER._wait_background(race, 30)
        race.advanced.kill.assert_called_once()
        with self.assertRaisesRegex(RuntimeError, "input CAD reference"):
            race.poll()

    def test_cancellation_and_timeout_terminate_both_jobs_while_waiting_for_reference(self):
        race = self._quick_race(None, 0, reference="INPUT_CONSISTENT")
        with self.assertRaisesRegex(RuntimeError, "user cancelled"):
            EXPORTER._wait_background(race, 30, Mock(side_effect=RuntimeError("user cancelled")))
        race.quick.kill.assert_called_once()
        race.advanced.kill.assert_called_once()
        race = self._quick_race(None, 0, reference="INPUT_CONSISTENT")
        race.started -= 31
        with self.assertRaisesRegex(Exception, "timed out"):
            EXPORTER._wait_background(race, 30)
        race.quick.kill.assert_called_once()
        race.advanced.kill.assert_called_once()


class PressDataTest(unittest.TestCase):
    def test_fetch_press_data_parallel_and_session_cache(self):
        calls = []

        def runner(args, timeout):
            calls.append(args)
            return 0, json.dumps({"ok": args[-1]}), ""
        runner.spawn = lambda args: type("J", (), {"args": args, "kill": lambda self: None})()
        runner.wait = lambda job, timeout: runner(job.args, timeout)
        settings = {"pressHost": "bendcnc.local", "pressUser": "bendimport", "pressPort": 22}
        EXPORTER._PRESS_DATA_CACHE.clear()
        data = EXPORTER.fetch_press_data(settings, tempfile.mkdtemp(), runner, use_cache=True,
                                         resolver=lambda host, port: [])
        self.assertEqual(sorted(data), ["fingers.json", "materials.json", "tooling.json"])
        self.assertTrue(all("ConnectTimeout=5" in " ".join(c) or "ConnectTimeout" in " ".join(c) for c in calls))
        count = len(calls)
        EXPORTER.fetch_press_data(settings, tempfile.mkdtemp(), runner, use_cache=True,
                                  resolver=lambda host, port: [])
        self.assertEqual(len(calls), count)
        EXPORTER._PRESS_DATA_CACHE.clear()

    def test_unresolvable_host_makes_no_ssh_call(self):
        import time

        def slow(host, port):
            time.sleep(5)
        calls = []
        start = time.time()
        data = EXPORTER.fetch_press_data({"pressHost": "press.invalid", "pressUser": "cnc"}, tempfile.mkdtemp(),
                                         lambda a, t: calls.append(a) or (0, "", ""), connect_timeout=0.3,
                                         resolver=slow)
        self.assertLess(time.time() - start, 2)
        self.assertEqual(calls, [])
        self.assertTrue(all(v is None for v in data.values()))


class TimingReportTest(unittest.TestCase):
    def test_writes_json_and_log(self):
        EXPORTER.timing_reset()
        EXPORTER.timing_step("graph build", 0.25)
        out = tempfile.mkdtemp()
        log = EXPORTER.write_timing_report(out, 1.5)
        with open(os.path.join(out, "export-timing.json"), encoding="utf-8") as f:
            data = json.load(f)
        self.assertEqual(data["steps"], [{"step": "graph build", "seconds": 0.25}])
        with open(log, encoding="utf-8") as f:
            text = f.read()
        self.assertIn("graph build", text)
        self.assertIn("TOTAL", text)


if __name__ == "__main__":
    unittest.main()
