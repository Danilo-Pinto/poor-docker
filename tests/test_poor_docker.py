"""Tests for the poor-docker prototype CLI (subprocess level)."""

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

CLI = Path(__file__).resolve().parent.parent / "poor_docker.py"
SLEEP = [sys.executable, "-c", "import time; time.sleep(30)"]


class MiniDockerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = {**os.environ, "POOR_DOCKER_HOME": self.tmp.name}
        self.created = []

    def tearDown(self):
        for name in self.created:
            self.cli("stop", name)  # ignore failures; cleanup only
        self.tmp.cleanup()

    def cli(self, *args):
        return subprocess.run(
            [sys.executable, str(CLI), *args],
            env=self.env, capture_output=True, text=True, timeout=30,
        )

    def create(self, name="demo", *extra):
        result = self.cli("create", name, *extra)
        if result.returncode == 0:
            self.created.append(name)
        return result

    def state(self, name="demo"):
        path = Path(self.tmp.name) / "containers" / name / "state.json"
        return json.loads(path.read_text(encoding="utf-8"))

    # -------------------------------------------------------------- create

    def test_create_makes_rootfs_and_state(self):
        result = self.create()
        self.assertEqual(result.returncode, 0, result.stderr)
        rootfs = Path(self.tmp.name) / "containers" / "demo" / "rootfs"
        self.assertTrue((rootfs / "etc").is_dir())
        state = self.state()
        self.assertEqual(state["name"], "demo")
        self.assertEqual(state["image"], "alpine")
        self.assertEqual(state["status"], "created")
        self.assertIsNone(state["pid"])

    def test_create_duplicate_fails(self):
        self.assertEqual(self.create().returncode, 0)
        result = self.create()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("already exists", result.stderr)

    def test_create_invalid_name_fails(self):
        result = self.cli("create", "../evil")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("invalid container name", result.stderr)

    def test_create_with_existing_rootfs(self):
        rootfs = Path(self.tmp.name) / "my-rootfs"
        (rootfs / "bin").mkdir(parents=True)
        result = self.create("custom", "--rootfs", str(rootfs))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.state("custom")["rootfs"], str(rootfs.resolve()))

    def test_create_missing_rootfs_fails(self):
        result = self.cli("create", "demo", "--rootfs", "/nonexistent/rootfs")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("does not exist", result.stderr)

    # ------------------------------------------------------------------ ps

    def test_ps_empty_lists_only_header(self):
        result = self.cli("ps")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(result.stdout.strip().splitlines()), 1)
        self.assertIn("NAME", result.stdout)

    def test_ps_hides_created_until_all(self):
        self.create()
        self.assertNotIn("demo", self.cli("ps").stdout)
        ps_all = self.cli("ps", "-a")
        self.assertIn("demo", ps_all.stdout)
        self.assertIn("created", ps_all.stdout)

    # ------------------------------------------------------------- run/stop

    def test_run_unknown_container_fails(self):
        result = self.cli("run", "ghost", "--no-proot", "--", *SLEEP)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("no such container", result.stderr)

    def test_run_without_command_fails(self):
        self.create()
        result = self.cli("run", "demo")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("needs a command", result.stderr)

    def test_run_ps_stop_cycle(self):
        self.create()
        result = self.cli("run", "demo", "--no-proot", "--", *SLEEP)
        self.assertEqual(result.returncode, 0, result.stderr)
        pid = int(result.stdout.strip())
        self.assertGreater(pid, 0)
        os.kill(pid, 0)  # process is alive

        state = self.state()
        self.assertEqual(state["status"], "running")
        self.assertEqual(state["pid"], pid)

        ps = self.cli("ps")
        self.assertIn("demo", ps.stdout)
        self.assertIn("running", ps.stdout)
        self.assertIn(str(pid), ps.stdout)

        # Second run while running is refused.
        again = self.cli("run", "demo", "--no-proot", "--", *SLEEP)
        self.assertNotEqual(again.returncode, 0)
        self.assertIn("already running", again.stderr)

        stopped = self.cli("stop", "demo")
        self.assertEqual(stopped.returncode, 0, stopped.stderr)
        for _ in range(50):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.1)
        else:
            self.fail("background process still alive after stop")

        self.assertNotIn("demo", self.cli("ps").stdout)
        self.assertIn("exited", self.cli("ps", "-a").stdout)

    def test_ps_marks_dead_pid_exited(self):
        self.create()
        result = self.cli(
            "run", "demo", "--no-proot", "--",
            sys.executable, "-c", "pass",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        time.sleep(0.5)  # let the short-lived command finish
        ps_all = self.cli("ps", "-a")
        self.assertIn("exited", ps_all.stdout)
        self.assertEqual(self.state()["status"], "exited")

    def test_stop_not_running_fails(self):
        self.create()
        result = self.cli("stop", "demo")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not running", result.stderr)


if __name__ == "__main__":
    unittest.main()
