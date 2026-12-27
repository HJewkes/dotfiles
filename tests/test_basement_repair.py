"""Runs basement-repair in a temp home with stubbed systemctl and journalctl.

Run: python3 -m unittest tests/test_basement_repair.py
"""
import fcntl
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "dot_local/bin/executable_basement-repair"
RECIPES = ROOT / "dot_config/basement-repair/recipes.toml"
SCOPE = "app-org.chromium.Chromium-1234.scope"
AUTO = "run-p1234-i5678.service"
RACE = "Couldn't move process 1234 to requested cgroup: No such process"

# Serves units.json, records every call, and drops a unit's failed state on reset-failed.
SYSTEMCTL = r"""
import json, pathlib, sys
home = pathlib.Path(__file__).resolve().parent.parent
store = home / "units.json"
units = json.loads(store.read_text())
args = sys.argv[1:]
with (home / "calls").open("a") as calls:
    calls.write(" ".join(args) + "\n")
verb, names = args[1], args[args.index("--") + 1:] if "--" in args else []
if verb == "list-units":
    print("\n".join(f"{n} loaded failed failed made up" for n in units))
elif names and names[0] in (home / "broken").read_text().split():
    sys.exit(1)
elif verb == "show":
    gone = {"ActiveState": "inactive"}
    print("\n\n".join("\n".join(f"{k}={v}" for k, v in {"Id": n, **units.get(n, gone)}.items())
                      for n in names))
elif verb == "cat":
    if (home / "cat-fails").exists():
        sys.exit(1)
    print(f"# definition of {names[0]}")
elif verb == "reset-failed":
    if not (home / "reset-does-nothing").exists():
        del units[names[0]]
        store.write_text(json.dumps(units))
else:
    sys.exit(f"unexpected verb {verb}")
"""
JOURNALCTL = r"""
import pathlib, sys
home = pathlib.Path(__file__).resolve().parent.parent
if sys.argv[sys.argv.index("--unit") + 1] in (home / "journal-broken").read_text().split():
    sys.exit(1)
print((home / "journal").read_text())
"""


class BasementRepair(unittest.TestCase):
    def setUp(self):
        self.home = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.home)
        self.config = self.home / ".config/basement-repair"
        self.config.mkdir(parents=True)
        shutil.copy(RECIPES, self.config)
        (self.home / "bin").mkdir()
        for name, source in (("systemctl", SYSTEMCTL), ("journalctl", JOURNALCTL)):
            stub = self.home / "bin" / name
            stub.write_text(f"#!{sys.executable}\n{source}")
            stub.chmod(0o755)
        self.state = self.home / ".local/state/basement-repair"
        (self.home / "journal").write_text(RACE)
        (self.home / "broken").touch()
        (self.home / "journal-broken").touch()

    def fail_unit(self, name, hours, transient="yes", cgroup=""):
        store = self.home / "units.json"
        units = json.loads(store.read_text()) if store.exists() else {}
        units[name] = {"ActiveState": "failed", "Transient": transient, "ControlGroup": cgroup,
                       "StateChangeTimestamp": f"@{int(time.time() - hours * 3600)}"}
        store.write_text(json.dumps(units))

    def run_script(self, *args):
        env = {"HOME": str(self.home), "PATH": f"{self.home}/bin:{os.environ['PATH']}",
               "BASEMENT_REPAIR_CGROUP_ROOT": str(self.home / "cgroup")}
        return subprocess.run([sys.executable, str(SCRIPT), *args], env=env,
                              capture_output=True, text=True)

    def repair(self, *args):
        result = self.run_script(*args)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def resets(self):
        calls = self.home / "calls"
        lines = calls.read_text().splitlines() if calls.exists() else []
        return [line.split()[-1] for line in lines if "reset-failed" in line]

    def actions(self):
        return [json.loads(line) for line in (self.state / "actions.jsonl").read_text().splitlines()]

    def test_old_transient_unit_is_cleared_with_private_evidence_and_a_log_line(self):
        self.fail_unit(AUTO, hours=25)
        self.repair()
        self.assertEqual(self.resets(), [AUTO])
        [action] = self.actions()
        self.assertEqual(action["result"], "cleared")
        evidence = pathlib.Path(action["evidence"])
        for part in ("Transient=yes", f"# definition of {AUTO}", RACE):
            self.assertIn(part, evidence.read_text())
        self.assertEqual(evidence.stat().st_mode & 0o077, 0)

    def test_transient_unit_failed_23_hours_ago_is_left_alone(self):
        self.fail_unit(AUTO, hours=23)
        self.repair()
        self.assertEqual(self.resets(), [])

    def test_unit_that_stays_failed_is_logged_as_still_failed(self):
        self.fail_unit(AUTO, hours=25)
        (self.home / "reset-does-nothing").touch()
        self.repair()
        self.assertEqual(self.actions()[0]["result"], "still failed")

    def test_chromium_scope_that_lost_the_race_is_cleared_after_an_hour(self):
        self.fail_unit(SCOPE, hours=2)
        self.repair()
        self.assertEqual(self.resets(), [SCOPE])

    def test_chromium_scope_that_failed_half_an_hour_ago_is_left_alone(self):
        self.fail_unit(SCOPE, hours=0.5)
        self.repair()
        self.assertEqual(self.resets(), [])

    def test_chromium_scope_with_another_error_is_left_alone(self):
        self.fail_unit(SCOPE, hours=48)
        (self.home / "journal").write_text("Failed with result 'oom-kill'.")
        self.repair()
        self.assertEqual(self.resets(), [])

    def test_unit_with_a_live_process_is_left_alone(self):
        self.fail_unit(AUTO, hours=25, cgroup="/app.slice/job")
        group = self.home / "cgroup/app.slice/job"
        group.mkdir(parents=True)
        (group / "cgroup.events").write_text("populated 1\nfrozen 0\n")
        self.repair()
        self.assertEqual(self.resets(), [])

    def test_failed_evidence_command_means_no_reset(self):
        self.fail_unit(AUTO, hours=25)
        (self.home / "cat-fails").touch()
        self.repair()
        self.assertEqual(self.resets(), [])
        self.assertIn("evidence not saved", self.actions()[0]["result"])

    def test_failed_evidence_write_means_no_reset(self):
        self.fail_unit(AUTO, hours=25)
        self.state.mkdir(parents=True)
        (self.state / "evidence").write_text("a file where the folder should be")
        self.repair()
        self.assertEqual(self.resets(), [])

    def test_excluded_units_are_never_acted_on(self):
        excluded = ("somebody-job.service", "agent-chat-x.service", "session-miner-refresh.service")
        for name in excluded:
            self.fail_unit(name, hours=48)
        shown = self.repair()
        self.assertEqual(self.resets(), [])
        for name in excluded:
            self.assertIn(f"left {name} (excluded: ", shown)

    def test_named_units_that_resemble_automatic_names_are_left_alone(self):
        named = ("run-house-batch.service", "run-tests.service", "Chromium-nightly.service",
                 "app-org.chromium.Chromium-nightly.service", "run-read.service",
                 "run-p1-i2-report.service")
        for name in named:
            self.fail_unit(name, hours=48)
        self.repair()
        self.assertEqual(self.resets(), [])

    def test_every_automatic_name_is_cleared(self):
        automatic = [AUTO, "run-p1-i2.scope", "run-u77.service", f"run-r{'0a' * 16}.service"]
        for name in automatic:
            self.fail_unit(name, hours=48)
        self.repair()
        self.assertEqual(self.resets(), automatic)

    def test_failing_command_skips_only_its_own_unit(self):
        for broken_file, broken in (("broken", "run-u1.service"), ("journal-broken", SCOPE)):
            self.fail_unit(broken, hours=48)
            (self.home / broken_file).write_text(broken)
        self.fail_unit(AUTO, hours=48)
        self.repair()
        self.assertEqual(self.resets(), [AUTO])
        skipped = [a["unit"] for a in self.actions() if a["result"].startswith("skipped")]
        self.assertEqual(skipped, ["run-u1.service", SCOPE])

    def test_evidence_without_journal_lines_means_no_reset(self):
        self.fail_unit(AUTO, hours=25)
        (self.home / "journal").write_text("")
        self.repair()
        self.assertEqual(self.resets(), [])
        self.assertIn("no journal lines", self.actions()[0]["result"])

    def test_full_action_log_is_rotated_and_one_old_copy_kept(self):
        self.fail_unit(AUTO, hours=25)
        self.state.mkdir(parents=True)
        (self.state / "actions.jsonl.1").write_text("oldest")
        (self.state / "actions.jsonl").write_text("x" * 1_000_000)
        self.repair("--dry-run")
        self.assertEqual(len(self.actions()), 1)
        self.assertEqual((self.state / "actions.jsonl.1").stat().st_size, 1_000_000)
        self.assertEqual(len(list(self.state.glob("actions*"))), 2)

    def test_installed_unit_without_a_recipe_is_left_alone(self):
        self.fail_unit("made-up.service", hours=48, transient="no")
        self.assertIn("left made-up.service (no recipe)", self.repair())
        self.assertEqual(self.resets(), [])

    def test_off_file_stops_every_action(self):
        self.fail_unit(AUTO, hours=25)
        (self.config / "off").touch()
        self.repair()
        self.assertEqual(self.resets(), [])

    def test_dry_run_logs_the_plan_and_changes_nothing(self):
        units = [f"run-u{number}.service" for number in range(7)]
        for name in units:
            self.fail_unit(name, hours=25)
        self.assertIn("old-transient: would clear 7", self.repair("--dry-run"))
        self.assertEqual(self.resets(), [])
        [action] = self.actions()
        self.assertEqual((action["count"], action["examples"], action["result"]),
                         (7, units[:5], "dry run"))

    def test_second_run_does_nothing_while_the_lock_is_held(self):
        self.fail_unit(AUTO, hours=25)
        self.state.mkdir(parents=True)
        with (self.state / "lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.repair()
        self.assertEqual(self.resets(), [])

    def test_recipe_with_an_unknown_verb_is_refused(self):
        self.fail_unit(AUTO, hours=25)
        recipes = self.config / "recipes.toml"
        recipes.write_text(recipes.read_text().replace('"reset-failed"', '"rm -rf"'))
        result = self.run_script()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("unknown verb", result.stderr)
        self.assertEqual(self.resets(), [])

    def test_no_failed_units_is_a_clean_run(self):
        (self.home / "units.json").write_text("{}")
        self.assertEqual(self.repair(), "")

    def test_service_runs_dry_until_slice_2(self):
        service = ROOT / "dot_config/systemd/user/basement-repair.service"
        self.assertIn("ExecStart=%h/.local/bin/basement-repair --dry-run\n", service.read_text())


if __name__ == "__main__":
    unittest.main()
