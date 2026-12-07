import threading
import time
import unittest
import os
import tempfile
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import Mock, patch

from test_export_geometry import EXPORTER


class ExportPressSnapshotTests(unittest.TestCase):
    phases = ["Press reader started (since request)", "Resolving press host",
              "First press transfer launched (since request)", "Last press transfer launched (since request)",
              "Reading press data (parallel total)", "Waiting for press data after geometry"]

    def setUp(self):
        self.mocks = ExitStack()
        self.addCleanup(self.mocks.close)
        self.release = threading.Event()
        self.all_started = threading.Event()
        self.commands = []
        self.killed = []
        self.revision = 1
        self.settings = {"pressHost": "press.test", "pressUser": EXPORTER.PAIRED_PRESS_USER}
        self.progress = SimpleNamespace(wasCancelled=False)
        self.mocks.enter_context(patch.object(EXPORTER, "_press_host_resolves", return_value=True))
        self.mocks.enter_context(patch.object(EXPORTER, "_ssh_common_options", return_value=["-i", "private-fixture"]))
        self.mocks.enter_context(patch.object(EXPORTER, "_find_openssh_tool", side_effect=lambda name: name))
        self.mocks.enter_context(patch.object(EXPORTER, "_BackgroundProcess", side_effect=self.process))
        self.mocks.enter_context(patch.object(EXPORTER.adsk, "doEvents", create=True,
                                              side_effect=lambda: self.assertIs(threading.current_thread(),
                                                                                threading.main_thread())))
        EXPORTER.timing_reset()
        self.addCleanup(EXPORTER.timing_reset)

    def process(self, args):
        self.assertIsNot(threading.current_thread(), threading.main_thread())
        self.commands.append(args[-1])
        if len(self.commands) % 4 == 0:
            self.all_started.set()
        return SimpleNamespace(args=args, started=time.time(), poll=lambda: 0 if self.release.is_set() else None,
                               collect=lambda: (0, str(self.revision), ""), kill=lambda: self.killed.append(args[-1]))

    def snapshot(self):
        snapshot = EXPORTER._ExportPressData(self.settings)
        self.addCleanup(snapshot.close)
        self.assertTrue(self.all_started.wait(2))
        return snapshot

    def test_fresh_each_export_same_data_on_retry_and_separate_safe_timings(self):
        first = self.snapshot()
        original_report = EXPORTER._TIMINGS
        EXPORTER.timing_reset()
        self.release.set()
        old = first.collect(self.progress)
        self.assertEqual(old, dict.fromkeys(EXPORTER._PRESS_PLAN_FILES, "1"))
        self.assertIs(first.collect(self.progress), old)
        labels = ["Reading press data (" + name + ") (parallel)" for name in EXPORTER._PRESS_PLAN_FILES]
        self.assertCountEqual([label for label, _ in original_report], labels + self.phases)
        times = dict(original_report)
        started, _, first, last, total, _ = (times[name] for name in self.phases)
        self.assertLessEqual(started, first)
        self.assertLessEqual(first, last)
        self.assertLessEqual(last, total)
        self.assertEqual(EXPORTER._TIMINGS, [])
        self.revision = 2
        self.all_started.clear()
        self.assertEqual(self.snapshot().collect(self.progress), dict.fromkeys(EXPORTER._PRESS_PLAN_FILES, "2"))
        self.assertEqual(len(self.commands), 8)
        self.assertEqual(len(EXPORTER._TIMINGS), len(labels) + len(self.phases))

    def test_cancel_reaps_every_transfer_and_does_not_read_again(self):
        snapshot = self.snapshot()
        self.progress.wasCancelled = True
        with self.assertRaises(EXPORTER.ExportCancelled):
            snapshot.collect(self.progress)
        self.assertFalse(snapshot.thread.is_alive())
        self.assertCountEqual(self.killed, self.commands)
        self.assertEqual(len(EXPORTER._TIMINGS), len(self.commands) + len(self.phases))

    def test_failed_resolution_logs_dns_and_critical_wait_without_launching_transfers(self):
        with patch.object(EXPORTER, "_press_host_resolves", return_value=False):
            snapshot = EXPORTER._ExportPressData(self.settings)
            try:
                self.assertEqual(snapshot.collect(self.progress), dict.fromkeys(EXPORTER._PRESS_PLAN_FILES))
            finally:
                snapshot.close()
        self.assertFalse(self.commands)
        self.assertCountEqual([label for label, _ in EXPORTER._TIMINGS], [
            "Press reader started (since request)", "Resolving press host", "Reading press data (parallel total)",
            "Waiting for press data after geometry"])

    def test_partial_press_failure_keeps_the_available_files(self):
        def partial(args):
            job = self.process(args)
            if args[-1] == "get fingers.json":
                job.collect = lambda: (1, "", "read failed")
            return job

        with patch.object(EXPORTER, "_BackgroundProcess", side_effect=partial):
            captured = self.snapshot()
            self.release.set()
            data = captured.collect(self.progress)
        self.assertIsNone(data["fingers.json"])
        self.assertEqual(data["tooling.json"], "1")

    def test_paired_default_address_uses_known_fixed_address_with_same_ssh_identity(self):
        settings = dict(self.settings, pressHost="bendcnc.local", pressPort=2222)
        commands = []

        def read(batch, timeout):
            commands.extend(batch)
            return [(0, "live", "") for _ in batch]

        with patch.object(EXPORTER, "_press_host_resolves", return_value=False), \
                patch.object(EXPORTER, "_ssh_common_options", return_value=["-o", "StrictHostKeyChecking=yes"]) as ssh:
            data = EXPORTER.fetch_press_data(settings, None, None, resolver=True, run_commands=read)
        self.assertTrue(all(value == "live" for value in data.values()))
        ssh.assert_called_once_with("", connect_timeout=5, user=EXPORTER.PAIRED_PRESS_USER)
        for command in commands:
            self.assertIn("StrictHostKeyChecking=yes", command)
            self.assertIn("2222", command)
            self.assertEqual(command[-2], EXPORTER.PAIRED_PRESS_USER + "@" + EXPORTER.FALLBACK_PRESS_ADDRESSES[-1])

    def test_unresolved_custom_host_or_unpaired_user_never_uses_fixed_address(self):
        for settings in (self.settings, dict(self.settings, pressHost="bendcnc.local", pressUser="cnc")):
            with self.subTest(settings=settings), patch.object(EXPORTER, "_press_host_resolves", return_value=False):
                data = EXPORTER.fetch_press_data(settings, None, None, resolver=True,
                                                 run_commands=lambda *args: self.fail("unexpected connection"))
                self.assertTrue(all(value is None for value in data.values()))

    def test_late_dns_recovers_after_fixed_address_fails(self):
        hosts = []

        def read(batch, timeout):
            hosts.append(batch[0][-2])
            return [(1, "", "") if len(hosts) == 1 else (0, "recovered", "") for _ in batch]

        with patch.object(EXPORTER, "_press_host_resolves", side_effect=[False, True]):
            data = EXPORTER.fetch_press_data(dict(self.settings, pressHost="bendcnc"), None, None,
                                             resolver=True, run_commands=read)
        self.assertTrue(all(value == "recovered" for value in data.values()))
        self.assertEqual(hosts, [EXPORTER.PAIRED_PRESS_USER + "@" + host
                                 for host in (EXPORTER.FALLBACK_PRESS_ADDRESSES[-1], "bendcnc")])

    def test_native_handler_starts_before_extraction_and_shares_snapshot_after_regeneration(self):
        events = []
        press = {"tooling.json": "current fixture"}
        snapshot = Mock()
        snapshot.collect.return_value = press
        opts = dict(self.settings, pressPort=22, pressDir="", pressKey="", fileName="test", overwriteRemote=False,
                    openFolder=False, embedStep=False, planSequence=True, destination=EXPORTER.DEST_SAVE)
        ui = Mock()
        root = self.mocks.enter_context(tempfile.TemporaryDirectory())
        ui.createFileDialog.return_value.showSave.return_value = 1
        ui.createFileDialog.return_value.filename = os.path.join(root, "test.bend")
        adsk = EXPORTER.adsk
        for module, name, value in ((adsk.core, "Application", Mock()), (adsk.fusion, "Design", Mock()),
                                    (adsk.core, "DialogResults", SimpleNamespace(DialogOK=1))):
            self.mocks.enter_context(patch.object(module, name, value, create=True))
        def extract(*args):
            events.append("extract")
            return {"part": {"name": "demo"}, "flatPattern": {"width_in": 1, "length_in": 1}, "bends": [],
                    "material": {"name": "steel", "thickness_in": 0.1}}
        def plan(*args, press_data=None, **kwargs):
            self.assertIs(press_data, press)
            events.append("plan")
            return {"failure": {"exporterBug": True} if events.count("plan") == 1 else {},
                    "verified": False, "strokes": 0}
        for name, value in (
                ("_read_dialog", Mock(return_value=opts)), ("load_settings", Mock(return_value={})),
                ("_ui", ui), ("save_settings", Mock()), ("write_timing_report", Mock()), ("_show_result", Mock()),
                ("_dialog_state", {"candidates": [(object(), object(), None)]}),
                ("_schema_v5_export_failure_reason", Mock(return_value=None)), ("plan_bend_sequence", plan),
                ("regenerate_flat_pattern", Mock(return_value=(True, None))), ("export_bend_data", extract),
                ("_ExportPressData", Mock(side_effect=lambda settings: events.append("start") or snapshot))):
            self.mocks.enter_context(patch.object(EXPORTER, name, value))
        EXPORTER.BendCNCExportCommandExecuteHandler().notify(Mock())
        self.assertEqual(events, ["start", "extract", "plan", "extract", "plan"])
        ui.messageBox.assert_not_called()
        snapshot.collect.assert_called_once()
        snapshot.close.assert_called_once()

    def test_legacy_transfers_use_only_the_public_file_name_in_labels(self):
        for name, command in (("materials.json", "cat " + EXPORTER._PRESS_MATERIALS_PATH),
                              ("local-settings.json", "cat " + EXPORTER._PRESS_LOCAL_SETTINGS_PATH)):
            self.assertEqual(EXPORTER._plan_step_label(["ssh", "-i", "secret", "user@host", command]),
                             "Reading press data (" + name + ")")
        self.assertEqual(EXPORTER._plan_step_label(["scp", "user@host:private", "/private/press-tooling.json"]),
                         "Reading press data (tooling.json)")


if __name__ == "__main__":
    unittest.main()
