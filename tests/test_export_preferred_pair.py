import json
import sys
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from test_export_geometry import EXPORTER
from test_export_speed import _planner_dir


class PreferredPairSchedulingTests(unittest.TestCase):
    def run_export(self, eligible, probe_result):
        data = {"material": {"thickness_in": .06}, "flatPattern": {"bend_method": "flatPatternBendLines"},
                "bends": [{"id": "B1", "directionSource": "foldedBody"}],
                "foldedReferenceMesh": {"vertices": [], "triangles": []}}
        spawned = []
        clock = [0]

        def options(*args):
            return dict(EXPORTER.UNFOLD_PLAN_OPTIONS, preferredPunchId="p", preferredDieId="d",
                        toolingSelection={"preferredPunchId": "p", "preferredDieId": "d"},
                        _planRequestKey="fixture")

        def rules(runner, node, unfold, model, opts, catalog, work, decisions):
            decisions[model] = {"byBend": {"B1": {"punchIds": ["p", "other"] if eligible else ["other"],
                                                  "dieIds": ["d"]}}}

        def runner(args, timeout):
            if str(args[1]).endswith("import_bend_package.py"):
                Path(args[args.index("--output") + 1]).write_text(json.dumps({"bends": [{"id": "B1"}]}))
            return 0, "", ""

        class Job:
            def __init__(self, args):
                self.args, self.started = args, time.time()
                opt = Path(args[args.index("--options") + 1])
                spawned.append((opt.name, json.loads(opt.read_text())))
                preferred = opt.name == "options-preferred-pair.json"
                self.ready_at = 25 if preferred else clock[0]
                clear = not preferred or probe_result != "blocked"
                assigned = "p" if preferred and probe_result == "clear" else "other"
                plan = {"status": "SAMPLE_CLEAR" if clear else "SEARCH_BUDGET_EXHAUSTED",
                        "completeGeometricRouteSampleClear": clear, "toolingPreference": {"applied": preferred},
                        "stages": [{"to": {"B1": 1}, "config": {"punchId": assigned, "dieId": "d"}}] if clear else []}
                Path(args[args.index("--output") + 1]).write_text(json.dumps(plan))

            def poll(self):
                return 0 if clock[0] >= self.ready_at else None
            def collect(self):
                return 0, "", ""
            def kill(self):
                pass

        runner.spawn = Job
        runner.wait = lambda job, timeout: job.collect()
        runner.idle = lambda: clock.__setitem__(0, clock[0] + 5)
        with ExitStack() as stack:
            stack.enter_context(patch.object(EXPORTER.time, "monotonic", side_effect=lambda: clock[0]))
            stack.enter_context(patch.object(EXPORTER, "_preflight_tooling", side_effect=rules))
            stack.enter_context(patch.object(EXPORTER, "unfold_plan_options", side_effect=options))
            stack.enter_context(patch.object(EXPORTER, "_known_folded_shape", return_value={"status": "MATCH", "pass": True}))
            settings = {"unfoldDir": _planner_dir(), "unfoldPython": sys.executable}
            summary = EXPORTER.plan_bend_sequence(data, settings, runner)
        self.assertTrue(summary["verified"])
        if eligible:
            self.assertGreaterEqual(clock[0], 25)
        return spawned, data["unfoldPlan"]

    def test_legal_pair_finishes_before_any_competing_search_starts(self):
        runs, plan = self.run_export(True, "clear")
        self.assertEqual([name for name, _ in runs], ["options-preferred-pair.json"])
        probe = runs[0][1]
        self.assertTrue(probe["preferredPairOnly"])
        self.assertFalse(probe["experimentalFallback"])
        self.assertEqual((probe["punchId"], probe["dieId"]), ("p", "d"))
        self.assertLess(probe["maxTransitions"], EXPORTER.UNFOLD_PLAN_OPTIONS["maxTransitions"])
        self.assertGreater(probe["timeBudgetMs"], EXPORTER.QUICK_PASS_OPTIONS["timeBudgetMs"])
        self.assertEqual(plan["stages"][0]["config"]["punchId"], "p")

    def test_rules_skip_the_probe_and_unsuccessful_probes_preserve_the_fallback(self):
        for eligible, outcome in [(False, "blocked"), (True, "blocked"), (True, "wrong-punch")]:
            with self.subTest(eligible=eligible, outcome=outcome):
                runs, plan = self.run_export(eligible, outcome)
                names = [name for name, _ in runs]
                self.assertEqual(names.count("options-preferred-pair.json"), int(eligible))
                self.assertIn("options-full-advanced.json", names)
                self.assertEqual(plan["stages"][0]["config"]["punchId"], "other")
