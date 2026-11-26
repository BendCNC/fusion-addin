"""Pure-Python tests for .bend naming and direct press transfer (no network)."""

import hashlib
import os
import tempfile
import unittest

from test_export_geometry import EXPORTER


class ExtensionTests(unittest.TestCase):
    def test_bend_extension_is_enforced(self):
        self.assertEqual(EXPORTER._with_bend_extension("C:/a/part"), "C:/a/part.bend")
        self.assertEqual(EXPORTER._with_bend_extension("C:/a/part.BEND"), "C:/a/part.BEND")
        self.assertEqual(EXPORTER._with_bend_extension("C:/a/part.dxf"), "C:/a/part.dxf.bend")

    def test_safe_file_stem(self):
        self.assertEqual(EXPORTER._safe_file_stem('Bracket: v7/"A"'), "Bracket_ v7__A_")


class ResultHtmlTests(unittest.TestCase):
    def test_result_html_escapes_and_renders_blocks(self):
        page = EXPORTER._render_result_html({
            "kind": "error", "title": "Exported, but transfer failed", "subtitle": "<x>.bend",
            "rows": [("Part", "A & B")],
            "blocks": [{"kind": "error", "title": "Transfer to press failed", "lines": ["<script>"]}],
        })
        self.assertIn("A &amp; B", page)
        self.assertIn("&lt;script&gt;", page)
        self.assertNotIn("<script>", page)
        self.assertIn('class="badge error"', page)


class PressTargetTests(unittest.TestCase):
    def test_rejects_injection(self):
        for host in ("press;rm -rf /", "-oProxyCommand=x", "a b"):
            with self.assertRaises(Exception):
                EXPORTER.validate_press_target(host, "cnc", "/data/x", 22)
        with self.assertRaises(Exception):
            EXPORTER.validate_press_target("orangepi3b", "cnc", "/data/../etc", 22)
        with self.assertRaises(Exception):
            EXPORTER.validate_press_target("orangepi3b", "cnc", "/data/my dir", 22)

    def test_accepts_hostname_and_ip(self):
        self.assertEqual(EXPORTER.validate_press_target("orangepi3b.local", "cnc", "/data/imports/", 22)[2],
                         "/data/imports")
        EXPORTER.validate_press_target("10.0.0.50", "cnc", "/data/imports", 2222)


class SendToPressTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".bend")
        os.write(fd, b'{"bends": []}')
        os.close(fd)
        self.digest = hashlib.sha256(b'{"bends": []}').hexdigest()

    def tearDown(self):
        os.remove(self.path)

    def test_upload_verifies_hash_then_renames(self):
        calls = []

        def runner(args, timeout):
            calls.append(args)
            if args[0] == "ssh" and "sha256sum" in args[-1]:
                return 0, "OK\n", ""
            return 0, "", ""

        result = EXPORTER.send_to_press(self.path, "orangepi3b", "cnc", 22, "/data/imports",
                                        remote_name="Part A.bend", runner=runner)
        self.assertEqual(result["sha256"], self.digest)
        self.assertEqual(result["remotePath"], "/data/imports/Part A.bend")
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[1][0], "scp")
        self.assertTrue(calls[1][-1].endswith(f"/data/imports/.bcupload-{self.digest[:16]}.tmp"))
        self.assertIn(self.digest, calls[2][-1])
        self.assertIn("'Part A.bend'", calls[2][-1])
        self.assertIn("BatchMode=yes", calls[0])

    def test_hash_mismatch_raises(self):
        def runner(args, timeout):
            if args[0] == "ssh" and "sha256sum" in args[-1]:
                return 3, "MISMATCH\n", ""
            return 0, "", ""

        with self.assertRaises(Exception):
            EXPORTER.send_to_press(self.path, "orangepi3b", "cnc", runner=runner)

    def test_unreachable_host_raises(self):
        with self.assertRaises(Exception):
            EXPORTER.send_to_press(self.path, "orangepi3b", "cnc",
                                   runner=lambda a, t: (255, "", "Could not resolve hostname"))


if __name__ == "__main__":
    unittest.main()
