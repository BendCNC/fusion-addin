import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_export_geometry import _install_adsk_stub  # noqa: E402

_install_adsk_stub()
import BendCNC  # noqa: E402


def _planner_dir(root, revision=None):
    os.makedirs(os.path.join(root, "tools"))
    open(os.path.join(root, "tools", "plan_sequence.mjs"), "w").close()
    if revision:
        with open(os.path.join(root, "ENGINE_REVISION"), "w") as f:
            f.write(revision + "\n")
    return root


class EngineSelectionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.bundled = _planner_dir(os.path.join(self.tmp.name, "bundled"), "v5bundle")
        self.external = _planner_dir(os.path.join(self.tmp.name, "v6"), "v6rev")
        env = {k: v for k, v in os.environ.items() if k != "BENDCNC_UNFOLD_DIR"}
        self.patches = [mock.patch.object(BendCNC, "BUNDLED_PLANNER_DIR", self.bundled),
                        mock.patch.dict(os.environ, env, clear=True)]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def test_default_keeps_bundled(self):
        self.assertEqual(BendCNC._unfold_engine({"unfoldDir": self.external}), (self.bundled, "bundled"))
        self.assertIn("bundled @ v5bundle", BendCNC._unfold_engine_label({}))

    def test_external_setting_wins_without_bundled_fallback(self):
        settings = {"unfoldDir": self.external, "unfoldEngine": "external"}
        self.assertEqual(BendCNC._resolve_unfold_dir(settings), self.external)
        self.assertIn("external @ v6rev", BendCNC._unfold_engine_label(settings))
        missing = {"unfoldDir": os.path.join(self.tmp.name, "nope"), "unfoldEngine": "external"}
        self.assertEqual(BendCNC._resolve_unfold_dir(missing), missing["unfoldDir"])

    def test_env_overrides_everything(self):
        os.environ["BENDCNC_UNFOLD_DIR"] = self.external
        self.assertEqual(BendCNC._unfold_engine({}), (self.external, "env"))

    def test_git_head_revision(self):
        repo = os.path.join(self.tmp.name, "repo")
        os.makedirs(os.path.join(repo, ".git", "refs", "heads"))
        with open(os.path.join(repo, ".git", "HEAD"), "w") as f:
            f.write("ref: refs/heads/v6\n")
        with open(os.path.join(repo, ".git", "refs", "heads", "v6"), "w") as f:
            f.write("1d3a0732331b9fc22de136f7982e5d08772c05b4\n")
        self.assertEqual(BendCNC._unfold_engine_revision(repo), "1d3a0732331b")


if __name__ == "__main__":
    unittest.main()
