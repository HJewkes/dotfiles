"""Runs restic-nightly with the real restic against a scratch repository in a temp home.

Run: python3 -m unittest tests/test_restic_nightly.py
"""
import base64
import datetime
import hashlib
import json
import os
import pathlib
import shutil
import subprocess
import tempfile
import time
import unittest

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.poly1305 import Poly1305

ROOT = pathlib.Path(__file__).resolve().parent.parent
TEMPLATE = ROOT / "dot_local/bin/executable_restic-nightly.tmpl"
REAL_MOUNT = "/mnt/unas-backups"
RESTIC = shutil.which("restic")
LOCKED = 11
SOURCES = (".cache/dc-rounds", ".agent-chat", ".claude-profiles", ".claude/projects",
           ".local/state/titan-factory", "aw-data", "active-work-pilot", "projects")


def write_command(path, body):
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)


@unittest.skipUnless(RESTIC and shutil.which("chezmoi"), "needs restic and chezmoi")
class ResticNightlyTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = pathlib.Path(temp.name)
        self.repo = self.home / "unas/restic"
        self.bin = self.home / "bin"
        self.bin.mkdir()
        write_command(self.bin / "mountpoint", "exit 0")
        for source in SOURCES:
            (self.home / source).mkdir(parents=True)
            (self.home / source / "file").write_text(source)
        password = self.home / ".config/restic/unas.pass"
        password.parent.mkdir(parents=True)
        password.write_text("made-up\n")
        self.env = {"HOME": str(self.home), "PATH": f"{self.bin}:{os.environ['PATH']}",
                    "RESTIC_REPOSITORY": str(self.repo), "RESTIC_PASSWORD_FILE": str(password)}
        self.script = self.render()
        self.restic("init")
        # The policy keeps the oldest and the newest snapshot of a day, so a third one shows a prune.
        for _ in range(2):
            self.assertEqual(self.nightly().returncode, 0)
        self.assertEqual(self.snapshot_count(), 2)
        self.stamp = self.home / ".local/state/restic/last-success-basement"
        self.stamp.unlink()

    def render(self):
        config = self.home / "chezmoi.toml"
        config.write_text(f'[data]\n    machine = "server"\n    awDataDir = "{self.home}/aw-data"\n')
        text = subprocess.run(
            ["chezmoi", "--config", config, "--source", ROOT, "execute-template"],
            input=TEMPLATE.read_text(), capture_output=True, text=True, check=True).stdout
        text = text.replace(REAL_MOUNT, str(self.home / "unas"))
        self.assertIn(f"RESTIC_REPOSITORY={self.repo}\n", text)
        script = self.home / "restic-nightly"
        script.write_text(text)
        return script

    def restic(self, *args):
        return subprocess.run([RESTIC, *args], env=self.env, capture_output=True, text=True,
                              check=True).stdout

    def nightly(self):
        return subprocess.run(["bash", self.script], env=self.env, capture_output=True, text=True)

    def locks(self):
        """Finished lock files only: restic writes each one under a longer temporary name first."""
        return {path.name for path in (self.repo / "locks").iterdir() if len(path.name) == 64}

    def snapshot_count(self):
        return len(json.loads(self.restic("snapshots", "--no-lock", "--tag", "nightly", "--json")))

    def start_backup(self):
        """A real backup that holds its lock until its stdin closes."""
        process = subprocess.Popen([RESTIC, "backup", "--stdin"], env=self.env,
                                   stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL)
        self.addCleanup(process.communicate)
        self.addCleanup(process.kill)
        deadline = time.monotonic() + 30
        while not self.locks():
            self.assertLess(time.monotonic(), deadline, "the backup never took its lock")
            time.sleep(0.05)
        return process

    def lock_from_other_host(self, age_minutes):
        """Writes a lock as restic's design document describes it: IV || AES-256-CTR || Poly1305-AES."""
        key = json.loads(self.restic("cat", "masterkey", "--no-lock"))
        encrypt, mac_k, mac_r = (base64.b64decode(k) for k in
                                 (key["encrypt"], key["mac"]["k"], key["mac"]["r"]))
        taken = datetime.datetime.now().astimezone() - datetime.timedelta(minutes=age_minutes)
        lock = json.dumps({"time": taken.isoformat(), "exclusive": False, "pid": 1,
                           "hostname": "other-host.example", "username": "someone"}).encode()
        iv = os.urandom(16)
        sealed = Cipher(algorithms.AES(encrypt), modes.CTR(iv)).encryptor().update(lock)
        pad = Cipher(algorithms.AES(mac_k), modes.ECB()).encryptor().update(iv)
        blob = iv + sealed + Poly1305.generate_tag(mac_r + pad, sealed)
        name = hashlib.sha256(blob).hexdigest()
        (self.repo / "locks" / name).write_bytes(blob)
        self.assertIn("other-host.example", self.restic("cat", "lock", name, "--no-lock"))
        return name

    def assert_pruned(self, result):
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.locks(), set())
        self.assertEqual(self.snapshot_count(), 2)
        self.assertTrue(self.stamp.exists())

    def assert_prune_blocked(self, result, lock):
        self.assertEqual(result.returncode, LOCKED, result.stderr)
        self.assertIn("already locked", result.stderr)
        self.assertEqual(self.locks(), lock)
        self.assertEqual(self.snapshot_count(), 3)
        self.assertFalse(self.stamp.exists())

    def test_lock_of_a_killed_restic_is_cleared_and_the_prune_runs(self):
        process = self.start_backup()
        process.kill()
        process.wait()
        self.assertEqual(len(self.locks()), 1)
        result = self.nightly()
        self.assert_pruned(result)
        self.assertIn("removed 1 locks", result.stdout)

    def test_old_lock_from_another_host_is_cleared_and_the_prune_runs(self):
        self.lock_from_other_host(age_minutes=31)
        self.assert_pruned(self.nightly())

    def test_lock_of_a_running_backup_stays_and_the_run_fails(self):
        process = self.start_backup()
        lock = self.locks()
        self.assert_prune_blocked(self.nightly(), lock)
        self.assertIsNone(process.poll())

    def test_fresh_lock_from_another_host_stays_and_the_run_fails(self):
        lock = {self.lock_from_other_host(age_minutes=29)}
        self.assert_prune_blocked(self.nightly(), lock)

    def test_failing_unlock_fails_the_run_before_the_prune(self):
        write_command(self.bin / "restic",
                      f'[ "$1" = unlock ] && {{ echo "made-up unlock error" >&2; exit 1; }}\n'
                      f'exec {RESTIC} "$@"')
        result = self.nightly()
        self.assertEqual(result.returncode, 1)
        self.assertIn("made-up unlock error", result.stderr)
        self.assertEqual(self.snapshot_count(), 3)
        self.assertFalse(self.stamp.exists())


if __name__ == "__main__":
    unittest.main()
