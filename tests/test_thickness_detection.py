import os
import re
import sys
import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_export_geometry import _install_adsk_stub  # noqa: E402

_install_adsk_stub()
import BendCNC  # noqa: E402


class DominantThicknessTests(unittest.TestCase):
    def test_solid_skin_normals_and_air_gap(self):
        def face(z, support_normal, reversed_face, area):
            plane = SimpleNamespace(objectType="Plane", normal=SimpleNamespace(x=0, y=0, z=support_normal),
                                    origin=SimpleNamespace(x=0, y=0, z=z))
            return SimpleNamespace(geometry=plane, area=area, isParamReversed=reversed_face)

        # The sheet occupies 0 to .15. Another return begins at .20, across .05 of air.
        lower = face(0, 1, True, 20)
        upper = face(.15, 1, False, 20)
        across_air = face(.20, -1, False, 20)
        faces = [lower, upper, across_air]
        body = SimpleNamespace(isSolid=True, faces=SimpleNamespace(count=len(faces), item=faces.__getitem__))
        distance = Mock(side_effect=lambda a,b: SimpleNamespace(
            value=abs(a.geometry.origin.z - b.geometry.origin.z)))
        app = SimpleNamespace(measureManager=SimpleNamespace(measureMinimumDistance=distance))
        plane_type = SimpleNamespace(classType=lambda: "Plane", cast=lambda geometry: geometry)
        with patch.object(BendCNC.adsk.core, "Plane", plane_type, create=True), patch.object(BendCNC, "_app", app):
            self.assertEqual(BendCNC._measure_sheet_thickness(body), (.15, "face-pair measurement (1 matches)"))
        self.assertEqual([c.args for c in distance.call_args_list], [(lower, upper)])

    def test_planar_pairs_read_once_and_still_measure_actual_faces(self):
        def plane(z, nz, area):
            return SimpleNamespace(geometry=SimpleNamespace(objectType="Plane",
                                   normal=SimpleNamespace(x=0, y=0, z=nz),
                                   origin=SimpleNamespace(x=0, y=0, z=z)), area=area, isParamReversed=False)

        faces = [plane(0, 1, 10), plane(0.15, -1, 10), plane(0.15, -1, 8),
                 plane(0.15, -1, 1), plane(4, -1, 10)]
        item = Mock(side_effect=faces.__getitem__)
        body = SimpleNamespace(faces=SimpleNamespace(count=len(faces), item=item))
        api_type = SimpleNamespace(classType=lambda: "Plane", cast=lambda geometry: geometry)
        # The second parallel face has the right infinite-plane gap, but its trimmed
        # BRep does not actually overlap. The physical distance must still decide.
        distance = Mock(side_effect=[SimpleNamespace(value=0.15), SimpleNamespace(value=0.4)])
        app = SimpleNamespace(measureManager=SimpleNamespace(measureMinimumDistance=distance))
        with patch.object(BendCNC.adsk.core, "Plane", api_type, create=True), patch.object(BendCNC, "_app", app):
            self.assertEqual(BendCNC._measure_sheet_thickness(body), (0.15, "face-pair measurement (1 matches)"))
        self.assertEqual(item.call_count, len(faces))
        self.assertEqual([c.args for c in distance.call_args_list], [(faces[0], faces[1]), (faces[0], faces[2])])

    def test_skin_area_wins_over_many_small_walls(self):
        # Two large skin pairs at 1.0 cm; many small walls 0.4 cm apart.
        samples = [(1.0, 76.0), (1.0, 57.0)] + [(0.40005, 0.5)] * 56
        thickness, count = BendCNC._dominant_thickness(samples)
        self.assertAlmostEqual(thickness, 1.0)
        self.assertEqual(count, 2)

    def test_single_spacing(self):
        thickness, count = BendCNC._dominant_thickness([(0.2, 3.0), (0.20001, 4.0)])
        self.assertAlmostEqual(thickness, 0.200005)
        self.assertEqual(count, 2)


class Vector:
    def __init__(self, x, y, z):
        self.x, self.y, self.z = x, y, z

    def dotProduct(self, other):
        return self.x * other.x + self.y * other.y + self.z * other.z

    def vectorTo(self, other):
        return Vector(other.x - self.x, other.y - self.y, other.z - self.z)


class FlatPatternThicknessTests(unittest.TestCase):
    def setUp(self):
        self.body, self.flat_body = object(), object()
        # Deliberately orient the sheet normal along X and translate both planes.
        a = SimpleNamespace(normal=Vector(1, 0, 0), origin=Vector(8, 9, 1))
        b = SimpleNamespace(normal=Vector(-1, 0, 0), origin=Vector(8.15, 7, -3))
        self.top = SimpleNamespace(geometry=a, body=self.flat_body)
        self.bottom = SimpleNamespace(geometry=b, body=self.flat_body)
        self.flat = SimpleNamespace(topFace=self.top, bottomFace=self.bottom, foldedBody=self.body,
                                    flatBody=self.flat_body, healthState="healthy")
        self.component = SimpleNamespace(flatPattern=self.flat)
        self.distance = Mock(return_value=SimpleNamespace(value=.15))
        self.app = SimpleNamespace(measureManager=SimpleNamespace(measureMinimumDistance=self.distance))
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.object(BendCNC, "_app", self.app))
        self.stack.enter_context(patch.object(BendCNC.adsk.core, "Plane", SimpleNamespace(
            cast=lambda g: g if hasattr(g, "normal") else None), create=True))
        self.stack.enter_context(patch.object(BendCNC.adsk.fusion, "FeatureHealthStates", SimpleNamespace(
            HealthyFeatureHealthState="healthy"), create=True))

    def measure(self):
        return BendCNC._flat_pattern_thickness(self.component, self.body)

    def test_flat_skins_match_native_folded_body_through_occurrence_proxy(self):
        self.flat.foldedBody = SimpleNamespace(nativeObject=self.body)
        proxy = SimpleNamespace(nativeObject=self.body)
        self.assertAlmostEqual(BendCNC._flat_pattern_thickness(self.component, proxy), .15)
        self.distance.assert_called_once_with(self.top, self.bottom)

    def test_other_body_and_unhealthy_development_do_not_certify_gauge(self):
        for field, new_value in (("foldedBody", object()), ("foldedBody", None), ("healthState", "warning")):
            with self.subTest(field=field, value=new_value), patch.object(self.flat, field, new_value):
                self.assertIsNone(self.measure())
        with patch.object(self.component, "flatPattern", None):
            self.assertIsNone(self.measure())
        self.distance.assert_not_called()

    def test_faces_must_be_distinct_planar_parallel_and_belong_to_development(self):
        for entity, field, value in ((self.flat, "topFace", self.bottom),
                                     (self.top, "body", object()), (self.bottom, "body", object()),
                                     (self.top, "geometry", object()),
                                     (self.bottom.geometry, "normal", Vector(0, 0, 1))):
            with self.subTest(field=field), patch.object(entity, field, value):
                self.assertIsNone(self.measure())
        self.distance.assert_not_called()

    def test_missing_overlap_zero_and_nonfinite_measurements_are_inconclusive(self):
        for distance in (.25, 0, float("inf"), float("nan")):
            with self.subTest(distance=distance):
                self.distance.return_value = SimpleNamespace(value=distance)
                self.assertIsNone(self.measure())
        self.distance.side_effect = RuntimeError("Fusion measurement unavailable")
        self.assertIsNone(self.measure())

    def test_first_export_requires_agreement_with_folded_body_even_for_valid_flat_skins(self):
        class PastThickness(Exception):
            pass

        # Exercise the real confirmation decision, then stop before material extraction.
        design = SimpleNamespace()
        self.stack.enter_context(patch.object(BendCNC.adsk.core, "Application",
            SimpleNamespace(get=lambda: self.app), create=True))
        self.stack.enter_context(patch.object(BendCNC, "_collect_sheet_metal_candidates",
            return_value=[(self.body, self.component, "selected")]))
        self.stack.enter_context(patch.object(BendCNC, "_resolve_selected_sheet_metal_candidates", return_value=[]))
        self.stack.enter_context(patch.object(BendCNC, "_sheet_metal_bodies_in_component", return_value=[self.body]))
        self.stack.enter_context(patch.object(BendCNC, "_extract_rule_from_component_features", return_value=(None, None, None)))
        self.stack.enter_context(patch.object(BendCNC, "_extract_rule_from_timeline", return_value=(None, None, None)))
        cylinders = self.stack.enter_context(patch.object(BendCNC, "_infer_thickness_from_cylinders"))
        ui = self.stack.enter_context(patch.object(BendCNC, "_ui"))
        self.stack.enter_context(patch.object(BendCNC, "load_materials_db", side_effect=PastThickness))
        ui.inputBox.return_value = ("", True)
        cylinders.return_value = (.15, "coaxial-cylinder delta (8 matches)")
        with self.assertRaises(PastThickness):
            BendCNC.export_bend_data(design)
        ui.inputBox.assert_not_called()
        cylinders.return_value = (.12, "coaxial-cylinder delta (8 matches)")
        with self.assertRaises(BendCNC.ExportCancelled):
            BendCNC.export_bend_data(design)
        self.assertEqual(ui.inputBox.call_args.args[1], "Confirm Thickness")


class ResolveThicknessTests(unittest.TestCase):
    def setUp(self):
        self.design = SimpleNamespace()
        self.component = SimpleNamespace(flatPattern=None, activeSheetMetalRule=None)
        self.body = SimpleNamespace(isSheetMetal=True, isSolid=True, faces=[], parentComponent=self.component)
        self.ui = Mock()
        ui_patch = patch.object(BendCNC, "_ui", self.ui)
        ui_patch.start()
        self.addCleanup(ui_patch.stop)

    def assign_rule(self, cm):
        self.component.activeSheetMetalRule = SimpleNamespace(
            name="Bracket gauge", thickness=SimpleNamespace(value=cm),
            bendRadius=SimpleNamespace(value=0.8))

    def resolve(self, single_component=True, single_design=True):
        return BendCNC._resolve_export_thickness(
            self.design, self.component, self.body, single_component, single_design)

    def test_assigned_component_gauge_without_geometric_evidence(self):
        self.assign_rule(0.15)
        for single_design in (True, False):
            with self.subTest(single_design=single_design):
                cm, radius, method = self.resolve(single_design=single_design)
                self.assertEqual(cm, 0.15)
                self.assertIsNone(radius)
                self.assertIn("rule", method.lower())
        self.ui.inputBox.assert_not_called()

    def test_disagreement_names_both_sources_and_gauges(self):
        self.assign_rule(0.15)
        self.ui.inputBox.return_value = ("0.04725", False)
        with patch.object(BendCNC, "_infer_thickness_from_cylinders",
                          return_value=(0.12, "coaxial-cylinder delta (8 matches)")):
            cm, _, _ = self.resolve()
        self.ui.inputBox.assert_called_once()
        prompt = self.ui.inputBox.call_args.args[0].lower()
        for expected in ("rule", "cylind", "in"):
            self.assertIn(expected, prompt)
        reported = [float(x) for x in re.findall(r"\d+\.\d+", prompt)]
        for inches in (0.15 / 2.54, 0.12 / 2.54):
            self.assertTrue(any(abs(value - inches) <= 0.00005 for value in reported), prompt)
        self.assertAlmostEqual(cm, 0.04725 * 2.54)

    def test_unrelated_timeline_thickness_cannot_veto_assigned_and_measured_gauge(self):
        self.assign_rule(0.15)
        emboss = SimpleNamespace(parentComponent=self.component,
                                 thickness=SimpleNamespace(value=0.4))
        history = [SimpleNamespace(entity=None), SimpleNamespace(entity=None),
                   SimpleNamespace(entity=emboss)]
        self.design.timeline = SimpleNamespace(count=len(history), item=history.__getitem__)
        with patch.object(BendCNC, "_flat_pattern_thickness", return_value=0.15), \
             patch.object(BendCNC, "_infer_thickness_from_cylinders",
                          return_value=(0.15, "coaxial-cylinder delta (8 matches)")):
            cm, _, _ = self.resolve()
        self.assertEqual(cm, 0.15)
        self.ui.inputBox.assert_not_called()

    def test_manual_entry_is_used_at_full_precision_after_a_single_prompt(self):
        self.ui.inputBox.return_value = ("0.06251", False)
        cm, _, _ = self.resolve()
        self.ui.inputBox.assert_called_once()
        self.assertAlmostEqual(cm, 0.06251 * 2.54)

    def test_missing_thickness_can_be_cancelled(self):
        self.ui.inputBox.return_value = ("", True)
        with self.assertRaises(BendCNC.ExportCancelled):
            self.resolve()
        self.ui.inputBox.assert_called_once()

    def test_manual_entry_rejects_invalid_thickness(self):
        for value in ("", "bad", "0", "-0.01", "inf", "nan"):
            with self.subTest(value=value):
                self.ui.inputBox.reset_mock()
                self.ui.inputBox.return_value = (value, False)
                with self.assertRaises(ValueError):
                    self.resolve()
                self.ui.inputBox.assert_called_once()

    def test_invalid_assigned_rule_does_not_supply_gauge(self):
        for value in (0, -0.2, float("nan"), float("inf")):
            with self.subTest(value=value):
                self.assign_rule(value)
                self.ui.inputBox.reset_mock()
                self.ui.inputBox.return_value = ("0.03125", False)
                cm, _, _ = self.resolve()
                self.assertAlmostEqual(cm, 0.03125 * 2.54)
                self.ui.inputBox.assert_called_once()

    def test_multiple_sheet_bodies_do_not_inherit_any_component_rule(self):
        self.assign_rule(0.15)
        self.ui.inputBox.return_value = ("0.03125", False)
        cm, _, _ = self.resolve(single_component=False, single_design=False)
        self.ui.inputBox.assert_called_once()
        self.assertAlmostEqual(cm, 0.03125 * 2.54)


if __name__ == "__main__":
    unittest.main()
