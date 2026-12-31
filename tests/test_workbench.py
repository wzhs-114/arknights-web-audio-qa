import ctypes
import csv
from dataclasses import replace
import json
from pathlib import Path
import queue
import tempfile
import unittest
from unittest.mock import Mock, patch
import xml.etree.ElementTree as ET

import audio_link as core
from audio_link import Level, Journal, Linker, Process
from qa.control import Trial, recover, select
from qa.evidence import new_run, Evidence
from qa.runner import fake_sessions, run
from qa.video import Recording, ObsError, align, probe
from qa.obs_control import OBS
from contextlib import nullcontext
from qa.windows import Portal


def tree(game, pid):
    root = Path.cwd() / game
    exe = core.GAMES[game]
    return [Process(pid, 0, exe, str(root/exe), 1),
            Process(pid+1, pid, "PlatformProcess.exe", str(root/"PlatformProcess.exe"), 2),
            Process(pid+2, pid+1, "QtWebEngineProcess.exe", str(root/"QtWebEngineProcess.exe"), 3,
                    ("--type=utility", "--utility-sub-type=audio.mojom.AudioService"))]


class Cases(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.rows = fake_sessions("arknights")
        self.source, self.qt = self.rows

    def trial(self, mode):
        return Trial(self.folder, mode, "arknights", lambda *a: None)

    def test_two_games_and_launcher(self):
        ef, ak = tree("endfield", 100), tree("arknights", 200)
        other = tree("arknights", 300)
        other[0] = replace(other[0], name="launcher.exe")
        inventory = ef + ak + other
        self.assertEqual(set(core.process_roles(inventory)), {100, 102})
        self.assertEqual(set(core.process_roles(inventory, profile="both")), {100, 102, 200, 202})
        self.assertEqual(set(core.process_roles(inventory, ak[0].exe, "both")), {200, 202})
        self.assertEqual(set(core.process_roles(inventory, ef[0].exe, "arknights")), set())

    def test_profiles_never_cross_even_with_same_group(self):
        ef = fake_sessions("endfield")
        ef[0].control.level = .09
        for s in ef:
            s.key = "ef/" + s.key
        self.assertIsNone(core.choose_source(self.qt, ef))
        link = Linker(Journal(self.folder / "journal.json"))
        link.tick(self.rows + ef)
        self.assertEqual([self.qt.read().volume, ef[1].read().volume], [.05, .09])
        link.restore(self.rows + ef, profile="arknights")
        self.assertEqual([self.qt.read().volume, ef[1].read().volume], [.8, .09])

    def test_explicit_recovery_vs_current_session_only(self):
        file = self.folder / "restore.json"
        Linker(Journal(file)).tick(self.rows)
        other = Linker(Journal(file))
        self.assertEqual(other.restore(self.rows, owned_only=True), [])
        self.assertEqual(self.qt.read().volume, .05)
        self.assertEqual(core.restore_code(other.restore(self.rows)), 0)
        self.assertEqual(self.qt.read().volume, .8)

    def test_shared_session_positive_hresult_rejected(self):
        obj = Mock()
        def raw(out):
            ctypes.cast(out, ctypes.POINTER(ctypes.c_ulong))[0] = 9
            return 0x889000D
        obj._IAudioSessionControl2__com_GetProcessId = raw
        self.assertFalse(core.single_owner(obj, 9))

    def test_retry_only_transient(self):
        b = Mock()
        b.scan.side_effect = [OSError(), self.rows]
        delay = Mock()
        with self.assertLogs("audio_link", level="WARNING"):
            self.assertEqual(core.discover(b, delay=delay), self.rows)
        delay.assert_called_once()
        b.scan.side_effect = ValueError("configuration")
        with self.assertRaises(ValueError):
            core.discover(b, delay=delay)

    def test_restore_codes(self):
        self.assertEqual([core.restore_code(x) for x in (
            [], [{"result":"restored"}], [{"result":"restored"}, {"result":"skipped_external_change"}],
            [{"result":"error"}, {"result":"session_gone_or_identity_changed"}])], [2, 0, 3, 1])

    def test_test_pair_aborts_on_replacement(self):
        pair = {s.role:s.describe() for s in self.rows}
        self.qt.created += 1
        link = Linker(Journal(self.folder / "journal.json"))
        with self.assertRaises(RuntimeError):
            core.guarded_tick(link, self.rows, pair)
        self.assertEqual(link.changes, 0)

    def test_main_with_no_web(self):
        trial = self.trial("main")
        trial.advance([self.source], 1)
        self.assertTrue(self.source.read().muted)
        trial.advance(self.rows, 2)
        self.assertEqual(self.source.read(), Level(.05, False))
        self.assertEqual(self.qt.read(), Level(.8, False))

    def test_mute_qt_then_cancel(self):
        self.trial("web").advance(self.rows, 1)
        self.assertEqual(self.qt.read(), Level(.8, True))
        self.assertFalse(self.source.read().muted)
        self.assertEqual(core.restore_code(recover(self.folder, self.rows)), 0)
        self.assertEqual(self.qt.read(), Level(.8, False))

    def test_ambiguous_and_wrong_output(self):
        with self.assertRaises(RuntimeError):
            select(self.rows + self.rows[1:], "arknights", "web")
        self.qt.device = "speakers"
        with self.assertRaises(RuntimeError):
            self.trial("auto").advance(self.rows, 1)
        self.assertEqual(self.source.read(), Level(.05, False))

    def test_full_auto_and_cleanup(self):
        trial = self.trial("auto")
        while trial.stage < len(trial.levels):
            trial.advance(self.rows, trial.stage * 2)
            self.assertEqual(self.qt.read(), self.source.read())
            self.assertLessEqual(self.qt.read().volume, .05)
        self.assertEqual(len(trial.checks), 4)
        self.assertEqual(core.restore_code(recover(self.folder, self.rows)), 0)
        self.assertEqual(self.qt.read(), Level(.8, False))

    def test_external_change_before_next_write(self):
        trial = self.trial("auto")
        trial.advance(self.rows, 0)
        self.source.control.level = .13
        with self.assertRaises(RuntimeError):
            trial.advance(self.rows, 2)
        self.assertEqual(core.restore_code(recover(self.folder, self.rows)), 3)
        self.assertEqual(self.source.read(), Level(.13, False))
        self.assertEqual(self.qt.read(), Level(.8, False))

    def test_replaced_source_safely_skipped(self):
        self.trial("main").advance(self.rows, 1)
        self.source.created += 1
        self.assertEqual(core.restore_code(recover(self.folder, self.rows)), 3)
        self.assertTrue(self.source.read().muted)

    def test_signal_missing_vs_zero_and_time_gaps(self):
        e = Evidence(self.folder, {"case":"AK-02"})
        e.sample(0, [(self.source,self.source.read(),0.), (self.qt,self.qt.read(),None)], "game")
        e.sample(.2, [(self.qt,self.qt.read(),.2)], "other")
        r = e.finish("saved", [], [], {})
        self.assertEqual(r["sessions"][1]["signal"], 0)
        self.assertEqual(r["sessions"][1]["n"], 1)
        self.assertEqual(r["sessions"][2]["missing"], 1)
        self.assertEqual(r["state"], "review")
        self.assertEqual(len(r["gaps"]), 1)
        ET.parse(self.folder / "timeline.svg")
        with (self.folder / "sessions.csv").open(encoding="utf-8-sig") as f:
            self.assertEqual(list(csv.reader(f))[-1][-1], "0")

    def test_unique_runs(self):
        a = new_run(self.folder, "AK-00")
        self.assertNotEqual(new_run(self.folder, "AK-00"), a)

    def test_portal_only_reads_complete_new_matching_lines(self):
        path = self.folder / "portal"
        line = "[12-31 00:11:11.568] [process 10] OpenWebPortal, target: communication_channel"
        path.write_bytes((line+"\n").encode())
        portal = Portal(path)
        with path.open("ab") as f:
            f.write((line.replace("process 10","process 11")+"\n"+line).encode())
        groups = {10:(1,2,"platform")}
        self.assertEqual(portal.poll(groups), [])
        with path.open("ab") as f:
            f.write(b"\n")
        self.assertEqual(len(portal.poll(groups)), 1)
        self.assertEqual(portal.poll(groups), [])

    def test_offline_run_no_hardware(self):
        cfg = dict(game="arknights", case="AK-05", mode="web", seconds=4, keys=True,
                   obs=True, demo=True, cap=5)
        queue_ = queue.Queue()
        for key in ["heard", "next", "silent", "next", "heard", "stop"]:
            queue_.put(key)
        with patch("qa.runner.Recording", side_effect=AssertionError), patch(
                "qa.runner.WindowsBackend", side_effect=AssertionError):
            folder, result = run(cfg, queue_, lambda *a: None, root=self.folder)
        self.assertTrue(all(x["passed"] for x in result["checks"]))
        self.assertEqual(len(result["checks"]), 2)
        self.assertIn("无声", (folder / "review.md").read_text("utf8"))

    def test_clock_mapping(self):
        offset = align([{"mid_us": 1200000, "obs_ms": 1000, "rtt_us": 400},
                        {"mid_us": 2200004, "obs_ms": 2000, "rtt_us": 300}])
        self.assertEqual(offset["video_zero_us"], 200002)
        with self.assertRaises(ObsError):
            align([])

    def test_obs_already_running_not_stopped(self):
        provider = Mock()
        provider.inspect.side_effect = ObsError("busy")
        provider.owned = provider.start_requested = False
        video = Recording(0, lambda: nullcontext(provider))
        with patch("qa.video.shutil.which", return_value="ffprobe"), self.assertRaises(ObsError):
            video.start()
        video.end()
        provider.start.assert_not_called()
        provider.finish.assert_not_called()

    def test_manual_recording_replacement(self):
        obs = OBS(None)
        obs.start_requested = obs.owned = True
        obs._event({"eventType":"RecordStateChanged",
                    "eventData":{"outputState":"OBS_WEBSOCKET_OUTPUT_STOPPED"}})
        with self.assertRaises(ObsError):
            obs.finish()

    def test_recording_lifecycle(self):
        obs = Mock()
        obs.inspect.return_value = {"scene":"private"}
        obs.sample.side_effect = [{"mid_us": 100000, "obs_ms": 40, "rtt_us":600},
                                  {"mid_us": 1100000, "obs_ms": 1040, "rtt_us":500}]
        obs.lost = obs.changed = False
        obs.owned = True
        obs.finish.return_value = "simulated.mp4"
        video = Recording(0, lambda: nullcontext(obs))
        with patch("qa.video.shutil.which", return_value="ffprobe"), patch(
                "qa.video.probe", return_value={"duration_s": 1.1}):
            video.start()
            video.poll(1)
            video.end()
        self.assertEqual(video.data["video_zero_us"], 60000)
        obs.finish.assert_called_once()

    def test_video_without_audio_rejected(self):
        p = self.folder / "fixture.mp4"
        p.write_bytes(b"not a real video")
        fake = Mock(returncode=0, stdout=b'{"format":{"duration":"1"},"streams":[{"codec_type":"video"}]}')
        with patch("qa.video.shutil.which",return_value="ffprobe"), patch("qa.video.time.sleep"), patch(
                "qa.video.subprocess.run", return_value=fake), self.assertRaises(ObsError):
            probe(p, 970)

    def test_default_cli_monitor_restores_both_profiles(self):
        other = fake_sessions("endfield")
        other[0].control.level = .12
        for s in other:
            s.key = "ef/" + s.key
        backend = Mock()
        backend.scan.return_value = self.rows + other
        backend.last_errors = []
        logger = Mock()
        monitored = []

        def stop(_):
            monitored.append((self.qt.read(), other[1].read()))
            raise KeyboardInterrupt

        with patch.object(core, "WindowsBackend", return_value=backend), patch.object(
                core, "make_logger", return_value=logger), patch.object(
                core, "SingleInstance", return_value=nullcontext()), patch.object(
                core, "RUNTIME", self.folder), patch.object(core.time, "sleep", side_effect=stop):
            code = core.main(["--game", "both"])
        self.assertEqual(code, 0)
        self.assertEqual(monitored, [(Level(.05, False), Level(.12, False))])
        self.assertEqual([self.qt.read(), other[1].read()], [Level(.8, False)] * 2)

    def test_live_interventions_reject_missing_or_disabled_shortcuts(self):
        for mode in ("main", "web", "auto"):
            for kwargs in ({}, {"keys": False}):
                with self.subTest(mode=mode, kwargs=kwargs):
                    cfg = {"mode": mode, "demo": False, **kwargs}
                    with self.assertRaisesRegex(ValueError, "快捷键"):
                        run(cfg, queue.Queue(), Mock(), root=self.folder)

    def test_watch_stays_read_only_through_focus_changes(self):
        from qa.windows import snapshot
        from qa.runner import record_loop
        from qa.evidence import Evidence
        sc = Mock()
        b = Mock()
        b.processes = {p.pid:p for p in tree("arknights",11)}
        b.last_errors = []
        b.roles = core.process_roles(list(b.processes.values()),profile="arknights")
        log = Evidence(self.folder, {"case":"AK-07"})
        settings = {"demo":False, "game":"arknights", "seconds":10}
        import time
        start = time.monotonic()
        clock = [start]
        def next_frame():
            clock[0] += .25
            return 11 if clock[0] < start+3 else (100 if start+4 < clock[0] < start+5 else 12)
        def inventory():
            return clock[0], *snapshot(b, self.rows)[1:]
        sc.latest.side_effect = inventory
        with patch("qa.runner.Portal", return_value=None), patch(
                "qa.runner.foreground", side_effect=next_frame), patch(
                "qa.runner.time.monotonic", side_effect=lambda:clock[0]), patch("qa.runner.time.sleep"):
            def poll():
                return "stop" if clock[0] >= start+6 else None
            updates = []
            try:
                record_loop(settings, queue.Queue(), lambda k, v: updates.append((k, v)),
                            log, None, sc, poll, [], None)
            finally:
                log.finish("saved", [], [], {})
        labels = [v for k, v in updates if k == "status"]
        self.assertTrue(any("面板" in msg for msg in labels))
        self.assertFalse(any("F9" in msg for msg in labels))
        self.assertEqual([x[2] for x in log.actions if x[1]=="前台"],["platform","other","platform"])
        self.assertEqual(self.qt.read(), Level(.8, False))
