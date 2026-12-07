import json
import os
import tempfile
import unittest
from unittest.mock import Mock, patch

from test_export_geometry import EXPORTER


class PlanSequenceTest(unittest.TestCase):
    def test_planner_mode_is_passed_to_search_and_defaults_to_lite(self):
        self.assertEqual(EXPORTER._default_settings()["plannerMode"], "lite")
        for saved, expected in [("full", "full"), ("lite", "lite"), (None, "lite")]:
            self.assertEqual(EXPORTER.unfold_plan_options({}, planner_mode=saved)["plannerMode"], expected)
        self.assertEqual(EXPORTER.unfold_plan_options({})["plannerMode"], "lite")

    def test_model_import_starts_step_once_across_python_fallback(self):
        runner = Mock()
        events = []
        job = Mock()
        runner.spawn.side_effect = lambda args: events.append("spawn") or job
        runner.wait.return_value = (1, "", "missing shapely")
        runner.side_effect = [(1, "", "missing shapely"), (0, "model", "")]
        with patch.object(EXPORTER, "_unfold_python_candidates", return_value=["py-a", "py-b"]):
            args, result = EXPORTER._import_with_unfold_python(
                {}, runner, ["importer"], lambda: events.append("step"))
        self.assertEqual(events, ["spawn", "step"])
        self.assertEqual(args, ["py-b", "importer"])
        self.assertEqual(result, (0, "model", ""))
        job.kill.assert_called_once()

    def test_cancel_during_step_releases_background_import(self):
        runner = Mock()
        with patch.object(EXPORTER, "_unfold_python_candidates", return_value=["py-a"]):
            with self.assertRaisesRegex(RuntimeError, "cancelled"):
                EXPORTER._import_with_unfold_python(
                    {}, runner, ["importer"], Mock(side_effect=RuntimeError("cancelled")))
        runner.spawn.return_value.kill.assert_called_once()
        runner.wait.assert_not_called()

    def test_accepted_rule_warning_keeps_the_measured_cad_discrepancy_visible(self):
        shape = {"status": "MISMATCH", "pass": True, "sizeDifferenceFromRule": True,
                 "maxDeviationMm": 1.2273, "toleranceMm": 0.7386}
        message = EXPORTER._shape_notes(shape)[0]
        self.assertIn("1.2273 mm", message)
        self.assertIn("tolerance 0.7386 mm", message)
        self.assertIn("WARNING", message)

    def test_only_structural_span_rejection_skips_identical_retry(self):
        code = "hinge-material-interval-mismatch"
        report = json.dumps({"status": "error", "code": code})
        self.assertTrue(EXPORTER._span_intervals_rejected("import diagnostics\n" + report))
        for other in ("", "timeout " + code, "null", "[]", '{"status":"ok"}',
                      json.dumps({"status": "error", "code": "temporary-read-failure"})):
            self.assertFalse(EXPORTER._span_intervals_rejected(other))

    def test_progress_runner_polls_and_cancels(self):
        import sys
        import types
        EXPORTER.adsk.doEvents = lambda: None

        class Progress(types.SimpleNamespace):
            pass

        p = Progress(wasCancelled=False, message="", progressValue=0)
        code, out, _ = EXPORTER._progress_runner(p)([sys.executable, "-c", "print('ok')"], 30)
        self.assertEqual((code, out.strip()), (0, "ok"))
        p.wasCancelled = True
        with self.assertRaises(Exception):
            EXPORTER._progress_runner(p)([sys.executable, "-c", "import time; time.sleep(30)"], 60)

    def test_rule_mismatch_warnings_are_separate(self):
        data = {"material": {"thickness_in": 0.0591, "kFactor": 0.44,
                             "sheetMetalRule": {"name": "R", "thickness_in": 0.0625, "radius_in": 0.0591, "kFactor": 0.33}},
                "bends": [{"id": 1, "radius_in": 0.029, "radiusSource": "foldedCylinder", "flatPatternRadius_in": 0.0591},
                          {"id": 2, "radius_in": 0.0591, "radiusSource": "foldedCylinder"}]}
        lines = EXPORTER.rule_mismatch_warnings(data)
        self.assertEqual(len(lines), 3)
        self.assertTrue(all(l.startswith("WARNING:") for l in lines))
        self.assertIn("(B1)", lines[1])
        data["material"]["sheetMetalRule"] = {"thickness_in": 0.0591, "radius_in": 0.0591, "kFactor": 0.44}
        data["bends"] = data["bends"][1:]
        self.assertEqual(EXPORTER.rule_mismatch_warnings(data), [])

    def test_options_carry_design_tooling_selection(self):
        opts = EXPORTER.unfold_plan_options({"material": {"tensile_psi": 60000}})
        self.assertEqual(opts["toolingSelection"]["maxPlans"], 3)
        self.assertAlmostEqual(opts["toolingSelection"]["tensileMpa"], 413.6856, places=3)
        self.assertNotIn("toolingSelection", EXPORTER.UNFOLD_PLAN_OPTIONS)

    def test_hmi_material_preference_sets_tooling_and_key(self):
        materials = EXPORTER._load_hmi_materials()
        self.assertTrue(materials)
        opts = EXPORTER.unfold_plan_options(
            {"material": {"name": "Steel", "thickness_in": 0.0598}}, materials)
        sel = opts["toolingSelection"]
        self.assertTrue(sel.get("preferredPunchId"))
        self.assertIn("radiusToOpeningRatio", sel)
        self.assertEqual(opts["_planRequestKey"],
                         "tooling-v1|" + sel["preferredPunchId"] + "|" + sel.get("preferredDieId", ""))
        stainless = EXPORTER.find_closest_material({"name": "Stainless 304"}, materials)
        self.assertIn("Stainless", stainless["name"])

    def test_fetch_press_tooling_merges_fingers_and_falls_back(self):
        work = tempfile.mkdtemp()

        def ok(args, timeout):
            dest = args[-1]
            data = {"tools": [{"id": "p", "kind": "punch"}]} if dest.endswith("tooling.json") \
                else {"definitions": [{"id": "f"}]}
            with open(dest, "w") as f:
                json.dump(data, f)
            return 0, "", ""

        settings = {"pressHost": "press.local", "pressUser": "cnc", "pressPort": 22}
        path = EXPORTER.fetch_press_tooling(settings, work, ok)
        self.assertTrue(path.endswith(".bct"))
        self.assertEqual([n for n in os.listdir(work) if n.endswith(".json")], [])
        with open(path, "rb") as f:
            blob = f.read()
        self.assertTrue(blob.startswith(b"BCTE1\n"))
        import hashlib, zlib
        key, nonce, body = EXPORTER._CATALOG_KEY, blob[6:22], blob[54:]
        plain = bytearray()
        for block, i in enumerate(range(0, len(body), 32)):
            ks = hashlib.sha256(key + nonce + block.to_bytes(4, "big")).digest()
            plain += bytes(a ^ b for a, b in zip(body[i:i + 32], ks))
        self.assertEqual(json.loads(zlib.decompress(bytes(plain)))["fingerDefinition"]["id"], "f")
        self.assertIsNone(EXPORTER.fetch_press_tooling(settings, tempfile.mkdtemp(),
                                                       lambda a, t: (1, "", "refused")))
        self.assertIsNone(EXPORTER.fetch_press_tooling({}, work, ok))

    def test_embeds_plan_and_retries_sign_convention(self):
        unfold = tempfile.mkdtemp()
        os.makedirs(os.path.join(unfold, "tools"))
        open(os.path.join(unfold, "tools", "plan_sequence.mjs"), "w").close()
        calls = []

        def runner(args, timeout):
            calls.append(args)
            if args[1:3] == ["-c", "import shapely"]:
                return 0, "", ""
            if args[1] == "-c":
                return 1, "", "unavailable"
            if args[1].endswith("import_bend_package.py"):
                if "--sign-convention" not in args:
                    return 1, "", "ambiguous-bend-sign"
                return 0, "", ""
            with open(args[args.index("--output") + 1], "w", encoding="utf-8") as f:
                json.dump({"status": "clear", "stages": [{}, {}, {}]}, f)
            return 0, "", ""

        data = {"bends": [], "stepModel": {"x": 1}}
        exe = os.path.abspath(__file__)
        result = EXPORTER.plan_bend_sequence(
            data, {"unfoldDir": unfold, "unfoldPython": exe}, runner)
        self.assertEqual(result["strokes"], 3)
        # A clear route without a CAD reference mesh is not a verified final shape.
        self.assertFalse(result["verified"])
        self.assertEqual(data["unfoldPlan"]["finalShapeCheck"]["status"], "NO_REFERENCE")
        self.assertEqual(data["unfoldPlan"]["status"], "clear")
        imports = [c for c in calls if c[1].endswith("import_bend_package.py")]
        self.assertIn("--sign-convention", imports[1])

    def test_final_shape_check_gates_verification(self):
        unfold = tempfile.mkdtemp()
        os.makedirs(os.path.join(unfold, "tools"))
        for name in ("plan_sequence.mjs", "verify_final_shape.mjs"):
            open(os.path.join(unfold, "tools", name), "w").close()
        for status, expected in (("MATCH", True), ("MISMATCH", False)):
            def runner(args, timeout, status=status):
                if args[1] == "-c":
                    return 0, "", ""
                if args[1].endswith("import_bend_package.py"):
                    return 0, "", ""
                out = args[args.index("--output") + 1]
                if args[1].endswith("verify_final_shape.mjs"):
                    self.assertIn("--reference", args)
                    with open(out, "w", encoding="utf-8") as f:
                        json.dump({"status": status, "pass": status == "MATCH", "maxDeviationMm": 0.1,
                                   "notes": ["Final shape differs from the CAD after: B5"]}, f)
                    return (0 if status == "MATCH" else 2), "", ""
                with open(out, "w", encoding="utf-8") as f:
                    json.dump({"status": "clear", "stages": [{}], "completeGeometricRouteSampleClear": True}, f)
                return 0, "", ""
            data = {"bends": [], "foldedReferenceMesh": {"units": "mm", "positions": [0, 0, 0], "triangles": [0, 0, 0]}}
            result = EXPORTER.plan_bend_sequence(
                data, {"unfoldDir": unfold, "unfoldPython": os.path.abspath(__file__)}, runner)
            self.assertIs(result["verified"], expected)
            self.assertEqual(data["unfoldPlan"]["finalShapeCheck"]["status"], status)
            self.assertIn("foldedReferenceMesh", data)  # kept in the .bend for Qt
            if not expected:
                self.assertTrue(any("B5" in n for n in result["shapeNotes"]))

    def test_input_mismatch_stops_and_explains(self):
        unfold = tempfile.mkdtemp()
        os.makedirs(os.path.join(unfold, "tools"))
        open(os.path.join(unfold, "tools", "plan_sequence.mjs"), "w").close()
        plans = []

        def runner(args, timeout):
            if args[1] == "-c" or args[1].endswith("import_bend_package.py"):
                return 0, "", ""
            plans.append(args)
            with open(args[args.index("--output") + 1], "w", encoding="utf-8") as f:
                json.dump({"status": "INPUT_MISMATCH", "stages": [], "inputValidation": {
                    "status": "INPUT_MISMATCH", "maxDeviationMm": 19.0,
                    "message": "The bend table does not match the 3D model: B1 is declared 90 deg"}}, f)
            return 3, "", ""

        data = {"bends": [], "foldedReferenceMesh": {"units": "mm", "positions": [0, 0, 0], "triangles": [0, 0, 0]}}
        result = EXPORTER.plan_bend_sequence(
            data, {"unfoldDir": unfold, "unfoldPython": os.path.abspath(__file__)}, runner)
        self.assertEqual(len(plans), 1)
        self.assertIn("--reference", plans[0])
        self.assertFalse(result["verified"])
        self.assertNotIn("unfoldPlan", data)
        self.assertIn("does not match", result["failure"]["reason"])
        self.assertIn("B1", result["failure"]["lines"][0])

    def _rebuild_case(self, rebuild_status, flat_pattern=None):
        unfold = tempfile.mkdtemp()
        os.makedirs(os.path.join(unfold, "tools"))
        for name in ("plan_sequence.mjs", "reconstruct_flat.mjs", "verify_final_shape.mjs"):
            open(os.path.join(unfold, "tools", name), "w").close()
        calls = {"plans": [], "rebuild": []}

        def runner(args, timeout):
            if args[1] == "-c" or args[1].endswith("import_bend_package.py"):
                return 0, "", ""
            if args[1].endswith("reconstruct_flat.mjs"):
                calls["rebuild"].append((args, timeout))
                report = {"status": rebuild_status, "changes": [], "maxDeviationMmBefore": 50.7}
                if rebuild_status == "RECONSTRUCTED":
                    report.update(summary="B2 angle 90 -> 88.5 deg", maxDeviationMmAfter=0.8)
                    with open(args[args.index("--output") + 1], "w", encoding="utf-8") as f:
                        json.dump({"rebuilt": True}, f)
                else:
                    report["reason"] = ("The flat pattern could not be rebuilt from the 3D model: "
                                        "no flat face of the 3D model matches the panel after B3.")
                with open(args[args.index("--report") + 1], "w", encoding="utf-8") as f:
                    json.dump(report, f)
                return (0 if rebuild_status == "RECONSTRUCTED" else 4), "", ""
            out = args[args.index("--output") + 1]
            if args[1].endswith("verify_final_shape.mjs"):
                with open(out, "w", encoding="utf-8") as f:
                    json.dump({"status": "MATCH", "pass": True, "maxDeviationMm": 0.8}, f)
                return 0, "", ""
            calls["plans"].append(args)
            model = args[args.index("--model") + 1]
            with open(out, "w", encoding="utf-8") as f:
                if model.endswith("model-rebuilt.json"):
                    json.dump({"status": "clear", "stages": [{}, {}], "completeGeometricRouteSampleClear": True}, f)
                    return 0, "", ""
                json.dump({"status": "INPUT_MISMATCH", "stages": [], "inputValidation": {
                    "status": "SHAPE_MISMATCH_UNEXPLAINED", "maxDeviationMm": 50.7,
                    "message": "The flat pattern folded with the declared angles does not match the 3D model."
                               " Recreate the flat pattern or check the bend lines."}}, f)
            return 3, "", ""

        data = {"bends": [], "foldedReferenceMesh": {"units": "mm", "positions": [0, 0, 0], "triangles": [0, 0, 0]}}
        if flat_pattern:
            data["flatPattern"] = flat_pattern
        result = EXPORTER.plan_bend_sequence(
            data, {"unfoldDir": unfold, "unfoldPython": os.path.abspath(__file__)}, runner)
        return result, data, calls

    def test_input_mismatch_with_fusion_flat_pattern_is_exporter_bug(self):
        result, data, calls = self._rebuild_case(
            "RECONSTRUCTED", {"bend_method": "flatPatternBendLines", "flat_body_source": "flatBody"})
        self.assertEqual(calls["rebuild"], [])
        self.assertEqual(len(calls["plans"]), 1)
        self.assertFalse(result["verified"])
        self.assertFalse(result["flatRebuilt"])
        self.assertNotIn("unfoldPlan", data)
        self.assertTrue(result["failure"]["exporterBug"])
        self.assertIn("Exporter bug", result["failure"]["lines"][-1])
        self.assertEqual(result["failure"]["fix"], "Report this part; the exported bend table is wrong.")
        self.assertFalse(any("Recreate the flat pattern" in line for line in result["failure"]["lines"]))

    def test_no_flat_pattern_still_rebuilds(self):
        self.assertFalse(EXPORTER._has_fusion_flat_pattern({"flatPattern": {"flat_body_source": "none",
                                                                            "bend_method": "cylindricalPairs"}}))
        result, _, calls = self._rebuild_case("RECONSTRUCTED", {"flat_body_source": "none"})
        self.assertEqual(len(calls["rebuild"]), 1)
        self.assertTrue(result["flatRebuilt"])

    def test_input_mismatch_rebuilds_flat_and_replans(self):
        result, data, calls = self._rebuild_case("RECONSTRUCTED")
        self.assertEqual(len(calls["rebuild"]), 1)
        self.assertEqual(calls["rebuild"][0][1], EXPORTER.RECONSTRUCT_RUN_TIMEOUT_S)
        self.assertEqual(len(calls["plans"]), 2)
        # The rebuilt model is re-checked against the 3D body by the planner.
        self.assertTrue(calls["plans"][1][calls["plans"][1].index("--model") + 1].endswith("model-rebuilt.json"))
        self.assertIn("--reference", calls["plans"][1])
        self.assertTrue(result["flatRebuilt"])
        self.assertTrue(result["verified"])
        self.assertEqual(result["shapeNotes"][0],
                         "Flat pattern rebuilt from the 3D model: B2 angle 90 -> 88.5 deg")
        self.assertEqual(data["unfoldPlan"]["flatReconstruction"]["status"], "RECONSTRUCTED")
        self.assertNotIn("model", data["unfoldPlan"]["flatReconstruction"])

    def test_input_mismatch_reports_why_rebuild_failed(self):
        result, data, calls = self._rebuild_case("FAILED")
        self.assertEqual(len(calls["plans"]), 1)
        self.assertFalse(result["flatRebuilt"])
        self.assertFalse(result["verified"])
        self.assertNotIn("unfoldPlan", data)
        self.assertIn("matches the panel after B3", result["failure"]["lines"][-1])
        self.assertTrue(all("FreeCAD" not in line for line in result["failure"]["lines"]))

    def test_failure_adds_preview_of_blamed_bend(self):
        unfold = tempfile.mkdtemp()
        os.makedirs(os.path.join(unfold, "tools"))
        for name in ("plan_sequence.mjs", "preview_operation.mjs"):
            open(os.path.join(unfold, "tools", name), "w").close()
        previews = []

        def runner(args, timeout):
            if args[1] == "-c" or args[1].endswith("import_bend_package.py"):
                return 0, "", ""
            out = args[args.index("--output") + 1]
            if args[1].endswith("preview_operation.mjs"):
                previews.append((args, timeout))
                with open(out, "w", encoding="utf-8") as f:
                    json.dump({"status": "INTERFERENCE", "bendId": "2:FACE:X", "bendLabel": "B2",
                               "collision": {"phase": "fold", "point": [12.34, -5.0, 40.06],
                                             "parts": ["punch", "flange B1"], "progress": 0.63}}, f)
                return 0, "", ""
            with open(out, "w", encoding="utf-8") as f:
                json.dump({"status": "NO_SEQUENCE_IN_SEARCHED_CANDIDATES", "stages": [], "diagnostics": {
                    "rejections": {"FOLD_INTERFERENCE": 3},
                    "collisionWitnesses": [{"bendId": "2:FACE:X", "phase": "fold"}]}}, f)
            return 2, "", ""

        result = EXPORTER.plan_bend_sequence(
            {"bends": []}, {"unfoldDir": unfold, "unfoldPython": os.path.abspath(__file__)}, runner)
        self.assertFalse(result["verified"])
        self.assertEqual(len(previews), 1)
        args, timeout = previews[0]
        self.assertEqual(args[args.index("--stage") + 1], "2:FACE:X")
        self.assertLessEqual(timeout, 120)
        self.assertIn("Preview of B2: punch hits flange B1 at X=12.3 Y=-5.0 Z=40.1 mm (at 63% of the stroke)",
                      result["failure"]["lines"])

    def test_shape_only_mismatch_has_no_stroke_preview(self):
        from unittest import mock
        unfold = tempfile.mkdtemp()
        os.makedirs(os.path.join(unfold, "tools"))
        for name in ("plan_sequence.mjs", "preview_operation.mjs"):
            open(os.path.join(unfold, "tools", name), "w").close()
        previews = []

        def runner(args, timeout):
            if args[1] == "-c" or args[1].endswith("import_bend_package.py"):
                return 0, "", ""
            if args[1].endswith("preview_operation.mjs"):
                previews.append(args)
                return 0, "", ""
            with open(args[args.index("--output") + 1], "w", encoding="utf-8") as f:
                # Clear route; a rejected alternative still left a collision witness.
                json.dump({"status": "SEQUENCE_FOUND", "completeGeometricRouteSampleClear": True,
                           "stages": [{"bendId": "1", "status": "SAMPLE_CLEAR", "to": {"1": 1}}],
                           "diagnostics": {"collisionWitnesses": [{"bendId": "2", "phase": "fold"}]}}, f)
            return 0, "", ""

        mismatch = {"status": "MISMATCH", "pass": False, "maxDeviationMm": 1.03, "toleranceMm": 0.38}
        with mock.patch.object(EXPORTER, "_verify_final_shape", return_value=mismatch):
            result = EXPORTER.plan_bend_sequence(
                {"bends": []}, {"unfoldDir": unfold, "unfoldPython": os.path.abspath(__file__)}, runner)
        self.assertFalse(result["verified"])
        self.assertEqual(previews, [])
        self.assertIn("different shape", result["failure"]["reason"])
        self.assertFalse(any(line.startswith("Preview of") for line in result["failure"]["lines"]))

    def test_preview_sentence_variants_and_failed_run(self):
        self.assertIn("alone is clear", EXPORTER._preview_sentence({"status": "CLEAR", "bendLabel": "B3"}))
        self.assertEqual(EXPORTER._preview_sentence({"status": "BLOCKED", "bendLabel": "B4",
                                                     "reason": "MAIN_BRANCH_NOT_FRONT"}),
                         "Preview of B4: stroke blocked (main branch not front)")
        self.assertIn("during retract", EXPORTER._preview_sentence(
            {"status": "INTERFERENCE", "bendLabel": "B1",
             "collision": {"phase": "retract", "point": [0, 0, 0], "parts": ["punch", "bend B2"]}}))
        unfold = tempfile.mkdtemp()
        os.makedirs(os.path.join(unfold, "tools"))
        open(os.path.join(unfold, "tools", "preview_operation.mjs"), "w").close()
        plan = {"stages": [{"bendId": "7", "status": "BLOCKED"}]}
        self.assertEqual(EXPORTER._blamed_bend(plan), "7")
        self.assertEqual(EXPORTER._preview_failure_lines(
            lambda a, t: (1, "", "timeout"), "node", unfold, "m", "p", None, plan, tempfile.mkdtemp()), [])
        self.assertIsNone(EXPORTER._blamed_bend({"stages": [], "diagnostics": {}}))

    def test_failure_explains_rejections_and_budget(self):
        plan = {"status": "NO_SEQUENCE_IN_SEARCHED_CANDIDATES", "stages": [], "diagnostics": {
            "statesExpanded": 5, "transitionsChecked": 528, "searchComplete": False,
            "rejections": {"FOLD_INTERFERENCE": 264, "MAIN_BRANCH_NOT_FRONT": 10}}}
        why = EXPORTER._plan_failure(plan, {})
        self.assertIn("No collision-free", why["reason"])
        self.assertIn("264 x part hits", " ".join(why["lines"]))
        plan["diagnostics"]["budgetReason"] = "time-budget"
        self.assertIn("time limit", EXPORTER._plan_failure(plan, {})["reason"])
        page = EXPORTER._render_result_html({"kind": "warn", "title": "t", "elapsedS": 12.3, "rows": [],
                                             "blocks": [{"kind": "warn", "title": "s", "lines": [],
                                                         "failure": {"reason": "<r>", "lines": ["a"], "fix": "f"}}]})
        self.assertIn("12.3 s", page)
        self.assertIn("Why: &lt;r&gt;", page)

    def test_side_correction_flips_blamed_bend_when_it_fits(self):
        work = tempfile.mkdtemp()
        model = os.path.join(work, "model.json")
        src = os.path.join(work, "part.bend")
        open(model, "w").close()
        os.makedirs(os.path.join(work, "tools"))
        open(os.path.join(work, "tools", "verify_final_shape.mjs"), "w").close()
        payload = {"bends": [{"id": 7, "direction": "UP", "flatPatternDirection": "UP"}],
                   "sheetMetalGraph": {"bendEdges": [
                       {"sourceBendId": "7", "signedSweepDegrees": -20.0, "direction": "UP"}]}}
        bend_data = json.loads(json.dumps(payload))

        def runner(args, timeout):
            out = args[args.index("--output") + 1]
            if args[1].endswith("import_bend_package.py"):
                sweep = EXPORTER.read_bend_file(args[args.index("--bend") + 1])[
                    "sheetMetalGraph"]["bendEdges"][0]["signedSweepDegrees"]
                with open(out, "w") as f:
                    json.dump({"sweep": sweep}, f)
                return 0, "", ""
            with open(args[args.index("--model") + 1]) as f:
                text = f.read()
            fixed = '"sweep": 20.0' in text
            with open(out, "w") as f:
                json.dump({"status": "MISMATCH", "pass": False, "maxDeviationMm": 0.8 if fixed else 15.6,
                           "suspectBends": [] if fixed else [{"id": "7:F", "sourceBendId": "7"}]}, f)
            return 2, "", ""

        flipped = EXPORTER._correct_bend_sides(runner, "node", work, "py", "import_bend_package.py",
                                               payload, bend_data, src, model, "ref.json", work)
        self.assertEqual(flipped, ["7"])
        self.assertEqual(bend_data["bends"][0]["direction"], "DOWN")
        self.assertEqual(bend_data["sheetMetalGraph"]["bendEdges"][0]["signedSweepDegrees"], 20.0)
        self.assertEqual(payload["bends"][0]["directionSource"], "referenceMesh")


if __name__ == "__main__":
    unittest.main()
