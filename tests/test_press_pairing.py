import base64
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import BendCNC  # noqa: E402

HOST_KEY = "ssh-ed25519 " + "A" * 68


class PairingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        patches = {
            "PAIRING_DIR": self.tmp,
            "PAIRED_PRESS_KEY": os.path.join(self.tmp, "k"),
            "PAIRED_KNOWN_HOSTS": os.path.join(self.tmp, "known_hosts"),
        }
        for name, value in patches.items():
            p = mock.patch.object(BendCNC, name, value)
            p.start()
            self.addCleanup(p.stop)

    def _keygen_runner(self, calls):
        def run(args, timeout, stdin_path=None):
            calls.append((args, stdin_path))
            if args[0] == "ssh-keygen":
                with open(BendCNC.PAIRED_PRESS_KEY + ".pub", "w") as f:
                    f.write("ssh-ed25519 " + "B" * 68 + " bendcnc-cad\n")
            return 0, "OK\n", ""
        return run

    def test_pair_sends_public_key_and_pins_host_key(self):
        calls, posted = [], {}

        def post(url, body):
            posted["url"], posted["body"] = url, json.loads(body)
            return 200, json.dumps({"ok": True, "hostKey": HOST_KEY, "hostname": "bendcnc"})

        result = BendCNC.pair_with_press("bendcnc.local", "PC 1", self._keygen_runner(calls), post)
        self.assertEqual(posted["url"], "http://bendcnc.local:8765/v1/pair")
        self.assertNotIn("code", posted["body"])
        self.assertTrue(posted["body"]["publicKey"].startswith("ssh-ed25519 B"))
        self.assertEqual(posted["body"]["label"], "PC_1")
        self.assertEqual(result["pressUser"], "bendimport")
        with open(BendCNC.PAIRED_KNOWN_HOSTS) as f:
            self.assertEqual(f.read(), f"bendcnc-press {HOST_KEY}\n")

    def test_pair_rejected_on_press_does_not_pin(self):
        with self.assertRaisesRegex(Exception, "rejected"):
            BendCNC.pair_with_press("bendcnc.local", runner=self._keygen_runner([]),
                                    http_post=lambda u, b: (403, '{"error":"Request rejected on the press."}'))
        self.assertFalse(os.path.exists(BendCNC.PAIRED_KNOWN_HOSTS))

    def test_paired_upload_uses_forced_put_with_pinned_host(self):
        with open(BendCNC.PAIRED_KNOWN_HOSTS, "w") as f:
            f.write(f"bendcnc-press {HOST_KEY}\n")
        key = BendCNC.PAIRED_PRESS_KEY
        open(key, "w").close()
        part = os.path.join(self.tmp, "My part.bend")
        with open(part, "wb") as f:
            f.write(b"{}")
        calls = []
        sent = BendCNC.send_to_press(part, "bendcnc.local", "bendimport", key_path=key,
                                     runner=self._keygen_runner(calls))
        args, stdin_path = calls[-1]
        self.assertEqual(stdin_path, part)
        self.assertIn("StrictHostKeyChecking=yes", args)
        verb, b64 = args[-1].split()[:2]
        self.assertEqual(verb, "putx")
        self.assertEqual(base64.urlsafe_b64decode(b64 + "=" * (-len(b64) % 4)).decode(), "My part.bend")
        self.assertTrue(sent["remotePath"].endswith("/My part.bend"))

    def test_paired_upload_falls_back_to_legacy_put_on_old_press(self):
        with open(BendCNC.PAIRED_KNOWN_HOSTS, "w") as f:
            f.write(f"bendcnc-press {HOST_KEY}\n")
        key = BendCNC.PAIRED_PRESS_KEY
        open(key, "w").close()
        part = os.path.join(self.tmp, "My part.bend")
        with open(part, "wb") as f:
            f.write(b"{}")
        calls = []

        def old_press(args, timeout, stdin_path=None):
            calls.append(args)
            if args[-1].startswith("putx "):
                return 2, "", "DENIED: upload-only account\n"
            return 0, "OK\n", ""
        sent = BendCNC.send_to_press(part, "bendcnc.local", "bendimport", key_path=key, runner=old_press)
        self.assertTrue(calls[-1][-1].startswith("put My_part.bend "))
        self.assertTrue(sent["remotePath"].endswith("/My_part.bend"))

    def test_paired_user_without_pairing_is_refused(self):
        with self.assertRaisesRegex(Exception, "not paired"):
            BendCNC._ssh_common_options("", user="bendimport")


if __name__ == "__main__":
    unittest.main()
