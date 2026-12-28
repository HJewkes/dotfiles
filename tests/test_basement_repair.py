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
LISTED = "made-up-listed.service"
READ_ONLY = {"list-units", "show", "cat"}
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
    if (home / "runs-meanwhile").exists():
        units[names[0]]["ActiveState"] = "active"
        store.write_text(json.dumps(units))
elif verb == "reset-failed":
    if not (home / "reset-does-nothing").exists():
        del units[names[0]]
        store.write_text(json.dumps(units))
elif verb == "start":
    units[names[0]]["ActiveState"] = (home / "start-leads-to").read_text()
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
        (self.home / "units.json").write_text("{}")
        (self.home / "start-leads-to").write_text("activating")
        self.proc = self.home / "proc"
        self.proc.mkdir()

    def fail_unit(self, name, hours, transient="yes", cgroup="", state="failed"):
        store = self.home / "units.json"
        units = json.loads(store.read_text())
        units[name] = {"ActiveState": state, "Transient": transient, "ControlGroup": cgroup,
                       "StateChangeTimestamp": f"@{int(time.time() - hours * 3600)}"}
        store.write_text(json.dumps(units))

    def run_script(self, *args):
        env = {"HOME": str(self.home), "PATH": f"{self.home}/bin:{os.environ['PATH']}",
               "BASEMENT_REPAIR_CGROUP_ROOT": str(self.home / "cgroup"),
               "BASEMENT_REPAIR_PROC_ROOT": str(self.proc)}
        return subprocess.run([sys.executable, str(SCRIPT), *args], env=env,
                              capture_output=True, text=True)

    def repair(self, *args):
        result = self.run_script(*args)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def changes(self):
        """Every systemctl call that is not read-only, as (verb, unit)."""
        calls = self.home / "calls"
        words = [line.split() for line in calls.read_text().splitlines()] if calls.exists() else []
        return [(call[1], call[-1]) for call in words if call[1] not in READ_ONLY]

    def resets(self):
        return [unit for verb, unit in self.changes() if verb == "reset-failed"]

    def starts(self):
        return [unit for verb, unit in self.changes() if verb == "start"]

    def edit_recipes(self, old, new):
        recipes = self.config / "recipes.toml"
        text = recipes.read_text()
        self.assertIn(old, text)
        recipes.write_text(text.replace(old, new))

    def list_for_start(self, *names):
        self.edit_recipes("units = []", f"units = {json.dumps(names)}")

    def fail_listed_unit(self, hours=2, **details):
        self.list_for_start(LISTED)
        self.fail_unit(LISTED, hours, transient="no", **details)

    def age_last_start(self, hours):
        path = self.state / "starts.json"
        starts = json.loads(path.read_text())
        starts[LISTED]["at"] -= hours * 3600
        path.write_text(json.dumps(starts))

    def add_process(self, pid=500, owner="400", parent=1, cwd="/made/up (deleted)", home=None):
        process = self.proc / str(pid)
        process.mkdir()
        home = home or f"{self.home}/.cache/ac-test/run1"
        (process / "environ").write_text(
            f"TOKEN=made-up-secret\0AGENT_CHAT_EXIT_WITH_PID={owner}\0AGENT_CHAT_HOME={home}\0")
        (process / "status").write_text(f"Name:\tnode\nPPid:\t{parent}\n")
        (process / "cwd").symlink_to(cwd)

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

    def test_off_file_stops_every_recipe(self):
        self.fail_unit(AUTO, hours=25)
        self.fail_unit(SCOPE, hours=25)
        self.fail_listed_unit()
        self.add_process()
        (self.config / "off").touch()
        self.assertEqual(self.repair(), "off file present: nothing done\n")
        self.assertFalse((self.home / "calls").exists())
        self.assertFalse(self.state.exists())
        (self.config / "off").unlink()
        shown = self.repair()
        self.assertEqual(self.changes(), [("reset-failed", AUTO), ("reset-failed", SCOPE),
                                          ("start", LISTED)])
        self.assertIn("orphan-test-process: pid 500", shown)

    def test_running_units_are_never_touched(self):
        for state in ("active", "activating", "deactivating", "reloading"):
            self.fail_unit(AUTO, hours=48, state=state)
            self.fail_unit(SCOPE, hours=48, state=state)
            self.repair()
            self.assertEqual(self.changes(), [], state)

    def test_unit_that_starts_running_while_evidence_is_saved_is_left_alone(self):
        self.fail_unit(AUTO, hours=48)
        self.fail_listed_unit()
        (self.home / "runs-meanwhile").touch()
        self.repair()
        self.assertEqual(self.changes(), [])
        self.assertEqual({a["result"] for a in self.actions()}, {"no action: no longer failed"})

    def test_listed_unit_is_started_with_evidence_and_its_success_is_logged_later(self):
        self.fail_listed_unit()
        self.assertIn("start-again: started 1", self.repair())
        self.assertEqual(self.changes(), [("start", LISTED)])
        self.assertIn(" --no-block ", (self.home / "calls").read_text())
        self.assertTrue(pathlib.Path(self.actions()[0]["evidence"]).exists())
        self.repair()
        self.assertEqual(len(self.actions()), 1)
        self.fail_unit(LISTED, hours=0, transient="no", state="inactive")
        self.repair()
        self.repair()
        self.assertEqual([a["result"] for a in self.actions()], ["started", "success"])

    def test_second_start_inside_24_hours_is_refused_and_allowed_after(self):
        self.fail_listed_unit()
        self.repair()
        self.fail_unit(LISTED, hours=2, transient="no")
        self.age_last_start(hours=23)
        self.assertIn("already started in the last 24 h", self.repair())
        self.assertEqual(self.starts(), [LISTED])
        self.assertEqual(self.actions()[-1]["result"], "failed again")
        self.age_last_start(hours=2)
        self.repair()
        self.assertEqual(self.starts(), [LISTED, LISTED])

    def test_start_whose_record_cannot_be_written_does_not_happen(self):
        self.fail_listed_unit()
        (self.state / "starts.json.new").mkdir(parents=True)
        self.repair()
        self.assertEqual(self.starts(), [])

    def test_unreadable_start_record_blocks_starts_but_not_other_recipes(self):
        self.fail_listed_unit()
        self.fail_unit(AUTO, hours=25)
        self.state.mkdir(parents=True)
        (self.state / "starts.json").write_text("not json")
        self.repair()
        self.assertEqual(self.changes(), [("reset-failed", AUTO)])

    def test_listed_unit_that_failed_half_an_hour_ago_is_not_started(self):
        self.fail_listed_unit(hours=0.5)
        self.repair()
        self.assertEqual(self.changes(), [])

    def test_only_an_exactly_listed_unit_is_started(self):
        self.list_for_start(LISTED)
        for name in ("made-up-listed.timer", "x-" + LISTED, "made-up-listed-2.service"):
            self.fail_unit(name, hours=48, transient="no")
        self.repair()
        self.assertEqual(self.changes(), [])

    def test_excluded_unit_is_not_started_even_when_listed(self):
        self.list_for_start("agent-chat-x.service")
        self.fail_unit("agent-chat-x.service", hours=48, transient="no")
        self.repair()
        self.assertEqual(self.changes(), [])

    def test_shipped_recipes_start_nothing_yet(self):
        self.fail_unit("cache-evict-weekly.service", hours=48, transient="no")
        self.assertIn("left cache-evict-weekly.service (no recipe)", self.repair())
        self.assertEqual(self.changes(), [])

    def test_dry_run_starts_nothing_and_records_no_try(self):
        self.fail_listed_unit()
        self.assertIn("start-again: would start again 1", self.repair("--dry-run"))
        self.assertEqual(self.changes(), [])
        self.assertFalse((self.state / "starts.json").exists())

    def test_start_recipe_without_a_safe_list_or_limit_is_refused(self):
        self.fail_unit(LISTED, hours=48, transient="no")
        original = (self.config / "recipes.toml").read_text()
        for old, new in (("units = []", "pattern = 'made-up'"),
                         ("units = []", f"units = '{LISTED}'"),
                         ("min_hours_between = 24", "min_hours_between = 0"),
                         ("min_hours_between = 24", "")):
            (self.config / "recipes.toml").write_text(original)
            self.edit_recipes(old, new)
            self.assertNotEqual(self.run_script().returncode, 0, new or old)
        self.assertEqual(self.changes(), [])

    def test_orphan_is_reported_without_its_other_variables(self):
        self.add_process()
        self.assertIn("pid 500, owner 400 is gone (report only)", self.repair())
        [action] = self.actions()
        self.assertEqual((action["count"], action["result"]), (1, "report only"))
        self.assertNotIn("made-up-secret", json.dumps(action))

    def test_orphan_is_never_signalled(self):
        victim = subprocess.Popen(["sleep", "60"])
        self.addCleanup(victim.wait)
        self.addCleanup(victim.kill)
        self.add_process(pid=victim.pid)
        self.assertIn(f"pid {victim.pid}", self.repair())
        self.assertIsNone(victim.poll())
        self.assertEqual(self.changes(), [])

    def test_process_that_misses_one_orphan_condition_is_not_reported(self):
        (self.proc / "401").mkdir()
        test_homes = f"{self.home}/.cache/ac-test"
        for pid, details in enumerate((
                {"owner": "401"}, {"owner": ""}, {"parent": 77}, {"cwd": "/made/up"},
                {"home": "/made/up"}, {"home": test_homes},
                {"home": f"{test_homes}/../real"}), start=600):
            self.add_process(pid=pid, **details)
        self.assertEqual(self.repair(), "")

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
        self.edit_recipes('"reset-failed"', '"rm -rf"')
        result = self.run_script()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("unknown verb", result.stderr)
        self.assertEqual(self.resets(), [])

    def test_no_failed_units_is_a_clean_run(self):
        self.assertEqual(self.repair(), "")

    def test_service_acts(self):
        service = ROOT / "dot_config/systemd/user/basement-repair.service"
        self.assertIn("ExecStart=%h/.local/bin/basement-repair\n", service.read_text())


if __name__ == "__main__":
    unittest.main()
