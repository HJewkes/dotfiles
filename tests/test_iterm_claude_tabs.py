"""Tests for iterm-claude-tabs. Run: python3 -m unittest tests/test_iterm_claude_tabs.py"""
import importlib.machinery
import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).parent.parent / "dot_local/bin/executable_iterm-claude-tabs"
PRE_BOOT = "2026-05-01T000000"
BOOT = "2026-06-01T000000"
POST_BOOT = "2026-07-01T000000"


def load_script():
    sys.dont_write_bytecode = True
    loader = importlib.machinery.SourceFileLoader("iterm_claude_tabs", str(SCRIPT))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


tabs = load_script()


def session(session_id):
    return {"kind": "claude", "sessionId": session_id, "cwd": "/a b/c", "name": session_id,
            "configDir": tabs.DEFAULT_CONFIG, "remoteControl": False}


class ItermClaudeTabsTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.replace("SNAPSHOTS", str(self.directory))
        self.replace("boot_stamp", lambda: BOOT)

    def replace(self, name, value):
        patcher = mock.patch.object(tabs, name, value)
        patcher.start()
        self.addCleanup(patcher.stop)

    def given_snapshot(self, stamp, *session_ids):
        entries = [session(i) for i in session_ids]
        (self.directory / f"{stamp}.json").write_text(json.dumps(entries))

    def given_open(self, *session_ids):
        self.replace("open_tabs", lambda: [session(i) for i in session_ids])

    def stamps(self):
        return [tabs.stamp(p) for p in tabs.snapshots()]

    def restored_script(self, *args):
        with mock.patch.object(tabs, "run") as run, mock.patch("builtins.print"):
            tabs.restore(*args)
        return run.call_args[0][2] if run.called else None

    def save(self):
        with mock.patch("builtins.print"):
            tabs.save()

    def test_save_keeps_last_snapshot_when_no_tabs_are_open(self):
        self.given_snapshot(PRE_BOOT, "a")
        self.given_open()
        self.save()
        self.assertEqual(self.stamps(), [PRE_BOOT])

    def test_save_writes_nothing_when_the_same_tabs_are_open(self):
        self.given_snapshot(PRE_BOOT, "a", "b")
        self.given_open("b", "a")
        self.save()
        self.assertEqual(self.stamps(), [PRE_BOOT])

    def test_save_adds_a_snapshot_when_tabs_change(self):
        self.given_snapshot(PRE_BOOT, "a")
        self.given_open("b")
        self.save()
        self.assertEqual(len(self.stamps()), 2)
        self.assertIn(PRE_BOOT, self.stamps())

    def test_prune_protects_the_last_snapshot_before_boot(self):
        self.given_snapshot("2026-04-01T000000", "a")
        self.given_snapshot(PRE_BOOT, "a")
        for second in range(tabs.KEEP + 10):
            self.given_snapshot(f"2026-07-01T0000{second:02}", "x")
        tabs.prune()
        self.assertEqual(len(self.stamps()), tabs.KEEP + 1)
        self.assertEqual(self.stamps()[-1], PRE_BOOT)

    def test_restore_reopens_pre_boot_tabs_that_are_not_already_open(self):
        self.given_snapshot(PRE_BOOT, "a", "b")
        self.given_snapshot(POST_BOOT, "c")
        self.given_open("a")
        script = self.restored_script()
        self.assertIn("cd '/a b/c' && claude --resume b", script)
        self.assertNotIn("--resume a", script)
        self.assertNotIn("--resume c", script)

    def test_restore_with_a_stamp_reopens_that_snapshot(self):
        self.given_snapshot(PRE_BOOT, "a")
        self.given_snapshot(POST_BOOT, "c")
        self.given_open()
        self.assertIn("--resume c", self.restored_script(POST_BOOT))

    def test_restore_opens_nothing_when_every_tab_is_open(self):
        self.given_snapshot(PRE_BOOT, "a")
        self.given_open("a")
        self.assertIsNone(self.restored_script())

    def test_only_processes_under_iterm_count_as_tabs(self):
        table = {10: (1, "??", "/x/iTerm2/iTermServer-3.7.11 /x"), 11: (10, "ttys001", "claude"),
                 20: (1, "??", "tmux"), 21: (20, "ttys002", "claude")}
        self.assertTrue(tabs.runs_in_iterm(11, table))
        self.assertFalse(tabs.runs_in_iterm(21, table))


if __name__ == "__main__":
    unittest.main()
