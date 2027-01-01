"""Tests for the poor-docker prototype CLI (subprocess level)."""

import argparse
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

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

    # ------------------------------------------------------------------ rm

    def test_rm_created_container(self):
        self.create()
        log = Path(self.tmp.name) / "logs" / "demo.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text("hi\n", encoding="utf-8")
        result = self.cli("rm", "demo")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "demo")
        self.assertFalse(
            (Path(self.tmp.name) / "containers" / "demo").exists())
        self.assertFalse(log.exists())
        self.assertNotIn("demo", self.cli("ps", "-a").stdout)

    def test_rm_unknown_container_fails(self):
        result = self.cli("rm", "ghost")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("no such container", result.stderr)

    def test_rm_invalid_name_fails(self):
        result = self.cli("rm", "../evil")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("invalid container name", result.stderr)

    def test_rm_running_refused_then_force_removes(self):
        self.create()
        run = self.cli("run", "demo", "--no-proot", "--", *SLEEP)
        self.assertEqual(run.returncode, 0, run.stderr)
        pid = int(run.stdout.strip())

        refused = self.cli("rm", "demo")
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("is running", refused.stderr)
        self.assertIn("rm -f", refused.stderr)
        os.kill(pid, 0)  # still alive, container untouched
        self.assertIn("demo", self.cli("ps").stdout)

        forced = self.cli("rm", "-f", "demo")
        self.assertEqual(forced.returncode, 0, forced.stderr)
        self.assertEqual(forced.stdout.strip(), "demo")
        for _ in range(50):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            # Zombie counts as dead; check /proc state too.
            try:
                stat = Path(f"/proc/{pid}/stat").read_text()
                if stat.rsplit(")", 1)[1].split()[0] == "Z":
                    break
            except OSError:
                break
            time.sleep(0.1)
        else:
            self.fail("background process still alive after rm -f")
        self.assertFalse(
            (Path(self.tmp.name) / "containers" / "demo").exists())
        self.assertNotIn("demo", self.cli("ps", "-a").stdout)

    def test_rm_keeps_external_rootfs(self):
        rootfs = Path(self.tmp.name) / "my-rootfs"
        (rootfs / "bin").mkdir(parents=True)
        (rootfs / "bin" / "keep-me").write_text("x", encoding="utf-8")
        self.assertEqual(
            self.create("custom", "--rootfs", str(rootfs)).returncode, 0)
        result = self.cli("rm", "custom")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((rootfs / "bin" / "keep-me").is_file())
        self.assertNotIn("custom", self.cli("ps", "-a").stdout)

    def test_rm_multiple_names(self):
        self.create("one")
        self.create("two")
        result = self.cli("rm", "one", "ghost", "two")
        self.assertNotEqual(result.returncode, 0)  # ghost failed
        self.assertIn("one", result.stdout)
        self.assertIn("two", result.stdout)
        ps_all = self.cli("ps", "-a").stdout
        self.assertNotIn("one", ps_all)
        self.assertNotIn("two", ps_all)

    # ------------------------------------------------------ run <image>

    def fake_alpine_tarball(self):
        """Local minirootfs stand-in; download is mocked via file:// URL.

        Mirrors the real alpine-minirootfs-3.20.3-aarch64 layout
        (verified against the actual tarball): ./-prefixed names,
        bin/sh and every applet an absolute symlink to /bin/busybox,
        musl loader in lib/, and NO etc/resolv.conf.
        """
        path = Path(self.tmp.name) / "alpine-minirootfs-test.tar.gz"
        with tarfile.open(path, "w:gz") as tar:
            for name, data, mode in (
                ("./etc/os-release", b'NAME="Alpine Linux"\n', 0o644),
                ("./etc/apk/repositories",
                 b"https://dl-cdn.alpinelinux.org/alpine/v3.20/main\n",
                 0o644),
                ("./bin/busybox", b"\x7fELF fake busybox\n", 0o755),
                ("./lib/ld-musl-aarch64.so.1", b"\x7fELF fake musl\n",
                 0o755),
            ):
                info = tarfile.TarInfo(name)
                info.size = len(data)
                info.mode = mode
                tar.addfile(info, io.BytesIO(data))
            # Absolute symlinks: on the host these resolve to the
            # host's /bin and /lib, so a naive
            # (rootfs/"bin/sh").exists() is False; checks must
            # resolve inside the rootfs.
            for name, target in (
                ("./bin/sh", "/bin/busybox"),
                ("./bin/chown", "/bin/busybox"),
                ("./lib/libc.musl-aarch64.so.1", "ld-musl-aarch64.so.1"),
            ):
                link = tarfile.TarInfo(name)
                link.type = tarfile.SYMTYPE
                link.linkname = target
                tar.addfile(link)
        self.env["POOR_DOCKER_ALPINE_URL"] = path.as_uri()
        return path

    def run_image(self, *args):
        result = self.cli("run", *args)
        if result.returncode == 0:
            self.created.append(result.stdout.strip().splitlines()[0])
        return result

    def test_run_alpine_downloads_creates_and_ps_shows_it(self):
        self.fake_alpine_tarball()
        result = self.run_image("alpine", "--no-proot")
        self.assertEqual(result.returncode, 0, result.stderr)
        name, pid = result.stdout.strip().splitlines()
        self.assertEqual(name, "alpine-1")
        os.kill(int(pid), 0)

        rootfs = Path(self.tmp.name) / "containers" / name / "rootfs"
        self.assertIn("Alpine", (rootfs / "etc/os-release").read_text())
        state = self.state(name)
        self.assertEqual(state["image"], "alpine")
        self.assertEqual(state["status"], "running")

        ps = self.cli("ps")
        self.assertIn("alpine-1", ps.stdout)
        self.assertIn("running", ps.stdout)
        self.assertIn(pid, ps.stdout)

    def test_run_node_alpine_installs_nodejs_and_stays_up(self):
        self.fake_alpine_tarball()
        result = self.run_image("node:alpine", "--no-proot")
        self.assertEqual(result.returncode, 0, result.stderr)
        name, pid = result.stdout.strip().splitlines()
        self.assertEqual(name, "node-alpine-1")
        os.kill(int(pid), 0)

        state = self.state(name)
        self.assertEqual(state["image"], "node:alpine")
        # apk step is part of the recorded container command.
        self.assertIn("apk add --no-cache nodejs npm", state["command"][2])
        self.assertIn("node-alpine-1", self.cli("ps").stdout)

    def test_run_image_with_name_and_custom_command(self):
        self.fake_alpine_tarball()
        result = self.run_image("--name", "web", "alpine", "--no-proot",
                                "--", *SLEEP)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip().splitlines()[0], "web")
        self.assertIn("web", self.cli("ps").stdout)
        # Same --name again is refused, like Docker.
        again = self.cli("run", "--name", "web", "alpine", "--no-proot")
        self.assertNotEqual(again.returncode, 0)
        self.assertIn("already exists", again.stderr)

    def test_run_image_uses_cached_tarball(self):
        tarball = self.fake_alpine_tarball()
        self.assertEqual(self.run_image("alpine", "--no-proot").returncode, 0)
        tarball.unlink()  # second run must come from the cache
        result = self.run_image("alpine", "--no-proot")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip().splitlines()[0], "alpine-2")

    def test_run_image_incomplete_tarball_fails_loudly(self):
        # Tarball without /bin/sh: must fail, not fall back to host,
        # and must not leave a half-made container behind.
        path = Path(self.tmp.name) / "alpine-minirootfs-test.tar.gz"
        with tarfile.open(path, "w:gz") as tar:
            data = b'NAME="Alpine Linux"\n'
            info = tarfile.TarInfo("etc/os-release")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        self.env["POOR_DOCKER_ALPINE_URL"] = path.as_uri()
        result = self.cli("run", "node:alpine")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("no /bin/sh", result.stderr)
        self.assertNotIn("directly on the host", result.stderr)
        self.assertNotIn("node-alpine-1", self.cli("ps", "-a").stdout)
        self.assertFalse(
            (Path(self.tmp.name) / "containers" / "node-alpine-1").exists())

    def test_run_image_via_proot_drops_ld_preload(self):
        # Regression: on Termux, LD_PRELOAD=libtermux-exec.so made
        # proot die with execve("/bin/sh"): No such file or
        # directory. A fake proot records how it was invoked.
        self.fake_alpine_tarball()
        bindir = Path(self.tmp.name) / "bin"
        bindir.mkdir()
        record = Path(self.tmp.name) / "proot-record.json"
        fake = bindir / "proot"
        fake.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys, time\n"
            f"open({str(record)!r}, 'w').write(json.dumps("
            "{'argv': sys.argv[1:], 'env': dict(os.environ)}))\n"
            "time.sleep(30)\n",
            encoding="utf-8")
        fake.chmod(0o755)
        self.env["PATH"] = str(bindir) + os.pathsep + self.env["PATH"]
        self.env["LD_PRELOAD"] = (
            "/data/data/com.termux/files/usr/lib/libtermux-exec.so")
        result = self.run_image("node:alpine")
        self.assertEqual(result.returncode, 0, result.stderr)
        for _ in range(50):
            if record.is_file():
                break
            time.sleep(0.1)
        seen = json.loads(record.read_text(encoding="utf-8"))
        self.assertNotIn("LD_PRELOAD", seen["env"])
        self.assertIn("--link2symlink", seen["argv"])
        self.assertIn("-0", seen["argv"])
        self.assertIn("-r", seen["argv"])
        self.assertNotIn("-R", seen["argv"])
        self.assertEqual(seen["argv"][-3:-1], ["/bin/sh", "-c"])
        self.assertIn("apk add --no-cache nodejs npm", seen["argv"][-1])
        # resolv.conf written for apk DNS (minirootfs ships none).
        rootfs = (Path(self.tmp.name) / "containers" / "node-alpine-1"
                  / "rootfs")
        self.assertIn("nameserver",
                      (rootfs / "etc/resolv.conf").read_text())
        # Extraction preserved symlink + exec bit (real Alpine layout).
        self.assertEqual(os.readlink(rootfs / "bin/sh"), "/bin/busybox")
        self.assertTrue(os.access(rootfs / "bin/busybox", os.X_OK))

    def test_run_invalid_image_name_fails_without_network(self):
        result = self.cli("run", "Ubuntu!!:latest")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("invalid image name", result.stderr)
        self.assertIn("node:alpine", result.stderr)


class HasBinShTest(unittest.TestCase):
    """Rootfs-aware /bin/sh check (Alpine symlink layouts)."""

    def setUp(self):
        sys.path.insert(0, str(CLI.parent))
        import poor_docker
        self.pd = poor_docker
        self.tmp = tempfile.TemporaryDirectory()
        self.rootfs = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_absolute_symlink_to_busybox(self):
        (self.rootfs / "bin").mkdir()
        (self.rootfs / "bin/busybox").write_bytes(b"x")
        os.symlink("/bin/busybox", self.rootfs / "bin/sh")
        # The bug: host-side exists() follows to the host's /bin.
        self.assertTrue(self.pd.has_bin_sh(self.rootfs))

    def test_bin_symlink_to_usr_bin(self):
        (self.rootfs / "usr/bin").mkdir(parents=True)
        (self.rootfs / "usr/bin/busybox").write_bytes(b"x")
        os.symlink("/bin/busybox", self.rootfs / "usr/bin/sh")
        os.symlink("usr/bin", self.rootfs / "bin")
        self.assertTrue(self.pd.has_bin_sh(self.rootfs))

    def test_missing_or_broken_sh(self):
        self.assertFalse(self.pd.has_bin_sh(self.rootfs))
        (self.rootfs / "bin").mkdir()
        os.symlink("/bin/busybox", self.rootfs / "bin/sh")  # no busybox
        self.assertFalse(self.pd.has_bin_sh(self.rootfs))


class BuildCommandTest(unittest.TestCase):
    """proot argv shape: proot rejects a "--" separator."""

    def setUp(self):
        sys.path.insert(0, str(CLI.parent))
        import poor_docker
        self.pd = poor_docker
        self.tmp = tempfile.TemporaryDirectory()
        self.rootfs = Path(self.tmp.name)
        (self.rootfs / "bin").mkdir()
        (self.rootfs / "bin/busybox").write_bytes(b"x")
        os.symlink("/bin/busybox", self.rootfs / "bin/sh")

    def tearDown(self):
        self.tmp.cleanup()

    def test_proot_invocation_has_no_dash_dash(self):
        from unittest import mock
        state = {"rootfs": str(self.rootfs)}
        with mock.patch.object(self.pd.shutil, "which",
                               return_value="/usr/bin/proot"):
            argv = self.pd.build_command(
                state, ["/bin/sh", "-c", "node index.js"], no_proot=False)
        self.assertEqual(
            argv,
            ["/usr/bin/proot", "--link2symlink", "-0",
             "-r", str(self.rootfs),
             "-b", "/dev", "-b", "/proc", "-b", "/sys",
             "-b", str(Path.home()),
             "-w", str(Path.home() / "app"),
             "/bin/sh", "-c", "node index.js"],
        )
        self.assertNotIn("--", argv)
        self.assertNotIn("-R", argv)  # -R binds /tmp, /run/shm: no Android
        # Working dir is $HOME/app (Termux home), never Android root.
        self.assertTrue((Path.home() / "app").is_dir())
        self.assertNotEqual(argv[argv.index("-w") + 1], "/")

    def test_guest_env_drops_termux_exec(self):
        # The execve("/bin/sh") ENOENT bug: Termux's LD_PRELOAD
        # (libtermux-exec.so) rewrites /bin/* to $PREFIX/bin/*, a
        # path that does not exist inside the guest rootfs.
        from unittest import mock
        host_env = {
            "LD_PRELOAD": "/data/data/com.termux/files/usr/lib/"
                          "libtermux-exec.so",
            "LD_LIBRARY_PATH": "/data/data/com.termux/files/usr/lib",
            "TERMUX_EXEC__PROC_SELF_EXE": "/data/data/com.termux/"
                                         "files/usr/bin/python",
            "PATH": "/data/data/com.termux/files/usr/bin",
            "HOME": "/data/data/com.termux/files/home",
            "TERM": "xterm-256color",
        }
        with mock.patch.dict(os.environ, host_env, clear=True):
            env = self.pd.guest_env()
        self.assertNotIn("LD_PRELOAD", env)
        self.assertNotIn("LD_LIBRARY_PATH", env)
        self.assertNotIn("TERMUX_EXEC__PROC_SELF_EXE", env)
        self.assertIn("/usr/bin", env["PATH"])
        self.assertNotIn("com.termux", env["PATH"])
        # HOME stays the Termux home (bound in at the same path).
        self.assertEqual(env["HOME"], host_env["HOME"])
        self.assertEqual(env["TERM"], "xterm-256color")

    def test_ensure_resolv_conf(self):
        # Real minirootfs has no etc/resolv.conf; apk DNS needs one.
        self.pd.ensure_resolv_conf(self.rootfs)
        resolv = self.rootfs / "etc/resolv.conf"
        self.assertIn("nameserver", resolv.read_text())
        resolv.write_text("nameserver 9.9.9.9\n")  # never overwrite
        self.pd.ensure_resolv_conf(self.rootfs)
        self.assertEqual(resolv.read_text(), "nameserver 9.9.9.9\n")


if __name__ == "__main__":
    unittest.main()


class HubPullTest(unittest.TestCase):
    """Docker Hub pull path, network mocked out."""

    def setUp(self):
        sys.path.insert(0, str(CLI.parent))
        import poor_docker
        self.pd = poor_docker
        self.tmp = tempfile.TemporaryDirectory()
        self.old = os.environ.get("POOR_DOCKER_HOME")
        os.environ["POOR_DOCKER_HOME"] = self.tmp.name

    def tearDown(self):
        if self.old is None:
            os.environ.pop("POOR_DOCKER_HOME", None)
        else:
            os.environ["POOR_DOCKER_HOME"] = self.old
        self.tmp.cleanup()

    def args(self, name=None):
        return argparse.Namespace(container_name=name, no_proot=True)

    def test_hub_run_uses_image_entrypoint(self):
        started = {}

        def fake_pull(image, rootfs):
            rootfs.mkdir(parents=True)
            return ["/hello"]

        def fake_start(state, cmd, no_proot, strict=False):
            started.update(state=state, cmd=cmd)
            return 0

        with mock.patch.object(self.pd, "pull_hub_image", fake_pull), \
                mock.patch.object(self.pd, "start_container", fake_start):
            rc = self.pd.run_hub(self.args(), "hello-world", [])
        self.assertEqual(rc, 0)
        self.assertEqual(started["cmd"], ["/hello"])
        self.assertEqual(started["state"]["image"], "hello-world")

    def test_hub_pull_failure_removes_container(self):
        def fake_pull(image, rootfs):
            rootfs.mkdir(parents=True)
            raise RuntimeError("no arm64 version")

        with mock.patch.object(self.pd, "pull_hub_image", fake_pull):
            rc = self.pd.run_hub(self.args(), "some/image:1", [])
        self.assertEqual(rc, 1)
        self.assertEqual(
            list((Path(self.tmp.name) / "containers").glob("*")), [])
