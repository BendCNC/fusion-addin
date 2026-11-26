import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from test_export_geometry import EXPORTER


class SpanShapePrefetchTest(unittest.TestCase):
    def test_parallel_shape_checks_use_separate_model_outputs_and_keep_input_evidence(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "tools").mkdir()
            (root / "tools" / "verify_final_shape.mjs").touch()
            runner = Mock()
            runner.folded_shape_checks = {}
            runner.input_validation_checks = {}
            runner.wait.return_value = (0, "", "")
            merged = EXPORTER._spawn_final_shape(runner, "node", temp, "model", "ref", temp)
            independent = EXPORTER._spawn_final_shape(runner, "node", temp, "spans", "ref", temp, per_span=True)
            self.assertNotEqual(merged[1], independent[1])
            self.assertIn("--include-input-consistency", runner.spawn.call_args.args[0])
            shape = {"status": "MATCH", "pass": True, "finalStateSource": "allBendsComplete",
                     "finalStateComplete": True, "parts": ["detail"],
                     "inputValidation": {"status": "INPUT_CONSISTENT", "checked": True}}
            Path(independent[1]).write_text(json.dumps(shape), encoding="utf-8")
            key = (b"span-geometry", b"reference")
            result = EXPORTER._collect_final_shape(runner, independent, 120, key)
            self.assertNotIn("parts", result)
            self.assertNotIn("inputValidation", result)
            self.assertEqual(runner.folded_shape_checks, {key: result})
            self.assertEqual(runner.input_validation_checks, {key: shape["inputValidation"]})
            self.assertFalse(os.path.exists(merged[1]))
