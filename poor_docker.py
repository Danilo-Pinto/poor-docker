#!/usr/bin/env python3
"""poor-docker: a tiny Docker-like CLI for Termux, built on proot.

Prototype scope:
  create <name>            create a container (rootfs dir + state file)
  ps [-a]                  list running containers (or all with -a)
  run <image>              download (once, cached), create and start a
                           container in the background; built-in images:
                           alpine, node:alpine; any other name is pulled
                           (arm64) from Docker Hub, e.g. hello-world
  run <name> -- <cmd...>   start an existing container in the background
  stop <name>              stop a running container
  rm [-f] <name>           remove a container (-f stops it first)

This is NOT real Docker. There is no kernel isolation (no namespaces,
no cgroups): proot only fakes a root filesystem in user space. Android
can still kill background processes; `termux-wake-lock` helps.

State lives in $POOR_DOCKER_HOME (default: ~/.poor-docker):
  containers/<name>/state.json   container metadata
  containers/<name>/rootfs/      the container root filesystem
  logs/<name>.log                stdout/stderr of the background command
"""

import argparse
import io
import json
import os
import platform
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tarfile
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]*$")

# Supported images. Every image is the Alpine minirootfs; "node" images
# additionally run `apk add nodejs npm` inside the container on start.
# This is not a registry: there are no layers, tags are just aliases.
ALPINE_VERSION = "3.20.3"
IMAGES = {
    "alpine": {"packages": []},
    "alpine:latest": {"packages": []},
    "node": {"packages": ["nodejs", "npm"]},
    "node:alpine": {"packages": ["nodejs", "npm"]},
    "node:latest": {"packages": ["nodejs", "npm"]},
}
# Keep the container alive in the background when no command is given.
DEFAULT_COMMAND = ["/bin/sh", "-c", "exec tail -f /dev/null"]


def home() -> Path:
    return Path(os.environ.get("POOR_DOCKER_HOME", Path.home() / ".poor-docker"))


def containers_dir() -> Path:
    return home() / "containers"


def logs_dir() -> Path:
    return home() / "logs"


def container_dir(name: str) -> Path:
    return containers_dir() / name


def state_path(name: str) -> Path:
    return container_dir(name) / "state.json"


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def fail(message: str) -> int:
    print(f"Error: {message}", file=sys.stderr)
    return 1


def save_state(state: dict) -> None:
    path = state_path(state["name"])
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def load_state(name: str) -> dict | None:
    path = state_path(name)
    if not path.is_file():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def pid_alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # A zombie is dead even though kill(pid, 0) still succeeds; its
    # parent may never reap it (detached background process).
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        if stat.rsplit(")", 1)[1].split()[0] == "Z":
            return False
    except (OSError, IndexError):
        pass
    return True


def refresh(state: dict) -> dict:
    """Mark a container exited if its recorded PID is gone."""
    if state.get("status") == "running" and not pid_alive(state.get("pid")):
        state["status"] = "exited"
        save_state(state)
    return state


def all_states() -> list[dict]:
    base = containers_dir()
    if not base.is_dir():
        return []
    states = []
    for entry in sorted(base.iterdir()):
        if entry.is_dir():
            state = load_state(entry.name)
            if state is not None:
                states.append(refresh(state))
    return states


def images_dir() -> Path:
    return home() / "images"


def alpine_url() -> str:
    """Alpine minirootfs tarball URL (POOR_DOCKER_ALPINE_URL overrides,
    which is also how tests point at a local file:// tarball)."""
    override = os.environ.get("POOR_DOCKER_ALPINE_URL")
    if override:
        return override
    arch = {"aarch64": "aarch64", "arm64": "aarch64",
            "x86_64": "x86_64", "amd64": "x86_64"}.get(
                platform.machine().lower(), "aarch64")
    branch = "v" + ".".join(ALPINE_VERSION.split(".")[:2])
    return (
        f"https://dl-cdn.alpinelinux.org/alpine/{branch}/releases/{arch}/"
        f"alpine-minirootfs-{ALPINE_VERSION}-{arch}.tar.gz"
    )


def download_alpine() -> Path:
    """Download the Alpine minirootfs once and cache it under images/."""
    url = alpine_url()
    tarball = images_dir() / Path(url.split("?")[0]).name
    if tarball.is_file() and tarball.stat().st_size > 0:
        return tarball
    images_dir().mkdir(parents=True, exist_ok=True)
    print(f"Pulling alpine ({url}) ...", file=sys.stderr)
    tmp = tarball.with_suffix(tarball.suffix + ".tmp")
    try:
        with urllib.request.urlopen(url) as response, open(tmp, "wb") as out:
            shutil.copyfileobj(response, out)
    except OSError as exc:
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"could not download Alpine minirootfs: {exc}")
    tmp.replace(tarball)
    return tarball


def extract_rootfs(tarball: Path, rootfs: Path) -> None:
    rootfs.mkdir(parents=True, exist_ok=True)
    base = rootfs.resolve()

    def rootfs_filter(member: tarfile.TarInfo, dest: str):
        # The stock "data" filter rejects Alpine: busybox applets are
        # symlinks to absolute paths (/bin/busybox), which are correct
        # inside the rootfs under proot. Allow those, but still refuse
        # names escaping the rootfs and skip device/fifo nodes (they
        # cannot be created without root and proot binds /dev anyway).
        # Lexical check only: resolve() would follow rootfs symlinks
        # (e.g. var/run -> /run) and report a false escape.
        target = Path(os.path.normpath(base / member.name))
        if base != target and base not in target.parents:
            raise RuntimeError(f"unsafe path in tarball: {member.name}")
        if member.isdev() or member.isfifo():
            return None
        if member.islnk():  # hardlink target is rootfs-relative
            member.linkname = member.linkname.lstrip("/")
        return member

    with tarfile.open(tarball, "r:*") as tar:
        try:
            tar.extractall(rootfs, filter=rootfs_filter)
        except TypeError:  # very old Python without extraction filters
            for member in tar.getmembers():
                rootfs_filter(member, str(rootfs))
            tar.extractall(rootfs)


def resolve_in_rootfs(rootfs: Path, path: str) -> Path:
    """Resolve `path` (e.g. "/bin/sh") as it would resolve *inside*
    the rootfs, without following symlinks out to the host.

    Alpine's bin/sh is a symlink to the absolute /bin/busybox. On the
    host that points at the host's /bin (no busybox on Termux), so
    (rootfs / "bin/sh").exists() is False even after a perfect
    extraction. Under proot it resolves inside the rootfs, so check
    it that way: absolute symlink targets restart at the rootfs,
    relative ones resolve against their parent directory (which also
    covers a bin -> usr/bin layout).
    """
    rootfs = Path(rootfs)
    parts = [p for p in path.split("/") if p not in ("", ".")]
    current = rootfs
    hops = 0
    while parts:
        part, parts = parts[0], parts[1:]
        if part == "..":
            if current != rootfs:
                current = current.parent
            continue
        candidate = current / part
        if candidate.is_symlink():
            hops += 1
            if hops > 40:
                return candidate  # symlink loop; treat as missing
            target = os.readlink(candidate)
            target_parts = [p for p in target.split("/")
                            if p not in ("", ".")]
            if os.path.isabs(target):
                current = rootfs
            # else: relative to candidate's parent, i.e. `current`
            parts = target_parts + parts
        else:
            current = candidate
    return current


def has_bin_sh(rootfs: Path) -> bool:
    """True if /bin/sh exists inside the rootfs (rootfs-aware)."""
    return resolve_in_rootfs(rootfs, "/bin/sh").is_file()


def unique_name(image: str) -> str:
    base = re.sub(r"[^a-zA-Z0-9_.-]+", "-", image).strip("-") or "container"
    n = 1
    while state_path(f"{base}-{n}").exists():
        n += 1
    return f"{base}-{n}"


def create_container(name: str, image: str, rootfs: Path) -> dict:
    state = {
        "name": name,
        "image": image,
        "rootfs": str(rootfs),
        "status": "created",
        "pid": None,
        "command": None,
        "created_at": now(),
        "started_at": None,
        "log": str(logs_dir() / f"{name}.log"),
    }
    save_state(state)
    return state


# ---------------------------------------------------------------- commands

def cmd_create(args: argparse.Namespace) -> int:
    if not NAME_RE.match(args.name):
        return fail(
            f"invalid container name {args.name!r} "
            "(letters, digits, '_', '.', '-' only, starting alphanumeric)"
        )
    if state_path(args.name).exists():
        return fail(f"container {args.name!r} already exists")

    if args.rootfs:
        rootfs = Path(args.rootfs).expanduser().resolve()
        if not rootfs.is_dir():
            return fail(f"rootfs directory does not exist: {rootfs}")
    else:
        rootfs = container_dir(args.name) / "rootfs"
        # Skeleton only: `create` downloads nothing. Use `run <image>`
        # for an auto-downloaded Alpine userland (see README).
        for sub in ("bin", "etc", "proc", "sys", "dev", "tmp", "root"):
            (rootfs / sub).mkdir(parents=True, exist_ok=True)

    create_container(args.name, args.image, rootfs)
    print(args.name)
    return 0


def cmd_ps(args: argparse.Namespace) -> int:
    states = all_states()
    if not args.all:
        states = [s for s in states if s["status"] == "running"]
    print(f"{'NAME':<20} {'STATUS':<10} {'PID':<8} {'IMAGE':<16} CREATED")
    for s in states:
        pid = s["pid"] if s["status"] == "running" and s.get("pid") else "-"
        print(
            f"{s['name']:<20} {s['status']:<10} {str(pid):<8} "
            f"{s['image']:<16} {s['created_at']}"
        )
    return 0


def app_dir() -> Path:
    """$HOME/app in the Termux home -- the container working directory.

    Never use root paths like /app for user files: on Android that
    resolves to the Android root, which is blocked. $HOME is the
    Termux home, and we bind it into the container at the same path,
    so $HOME/app is writable inside and visible outside.
    """
    path = Path.home() / "app"
    path.mkdir(parents=True, exist_ok=True)
    return path


def use_proot(state: dict, no_proot: bool) -> bool:
    return (not no_proot and shutil.which("proot") is not None
            and has_bin_sh(Path(state["rootfs"])))


def guest_env() -> dict:
    """Environment for the proot/guest process.

    Critical: drop LD_PRELOAD. Termux sets it to libtermux-exec.so,
    whose execve() wrapper rewrites /bin/* and /usr/bin/* to
    $PREFIX/bin/* -- inside proot that turns the guest's /bin/sh
    into a Termux-prefix path that does not exist in the rootfs, and
    proot dies with execve("/bin/sh"): No such file or directory
    even though the extraction is perfect. proot-distro unsets it
    for the same reason. LD_LIBRARY_PATH (Termux bionic libs) would
    likewise poison the guest's musl loader, and the host PATH
    points at $PREFIX/bin, which is not in the guest.
    """
    env = dict(os.environ)
    for var in ("LD_PRELOAD", "LD_LIBRARY_PATH",
                "TERMUX_EXEC__PROC_SELF_EXE"):
        env.pop(var, None)
    env["PATH"] = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
    env["SHELL"] = "/bin/sh"
    env["USER"] = "root"      # matches proot -0 (fake root)
    env["LOGNAME"] = "root"
    env["TMPDIR"] = "/tmp"
    # HOME stays the Termux home: it is bound into the guest at the
    # same path, which is what makes $HOME/app work on both sides.
    return env


def ensure_resolv_conf(rootfs: Path) -> None:
    """Alpine minirootfs ships no /etc/resolv.conf, so apk/npm DNS
    would fail inside the guest. Write public resolvers if missing
    or empty; never overwrite an existing one."""
    resolv = rootfs / "etc" / "resolv.conf"
    try:
        if resolv.is_file() and resolv.stat().st_size > 0:
            return
        resolv.parent.mkdir(parents=True, exist_ok=True)
        resolv.write_text(
            "nameserver 1.1.1.1\nnameserver 8.8.8.8\n", encoding="utf-8")
    except OSError:
        pass  # best effort; apk error in the log will say DNS failed


def build_command(state: dict, command: list[str], no_proot: bool) -> list[str]:
    """Wrap the command in proot when possible, else run it directly."""
    rootfs = Path(state["rootfs"])
    proot = shutil.which("proot")
    if use_proot(state, no_proot):
        # No "--" separator: proot rejects it ("unknown option '--'").
        # Explicit -r + binds instead of -R: -R also binds /tmp and
        # /run/shm, which do not exist on Android. --link2symlink:
        # Android forbids hard links, apk creates them. -0: fake
        # root, apk refuses to install as a plain app uid.
        # Working directory is $HOME/app (Termux home, bound in at
        # the same path), never "/": root paths like /app hit the
        # blocked Android root.
        home = str(Path.home())
        return [proot, "--link2symlink", "-0",
                "-r", str(rootfs),
                "-b", "/dev", "-b", "/proc", "-b", "/sys",
                "-b", home,
                "-w", str(app_dir())] + command
    if not no_proot:
        reason = "proot not found" if not proot else "rootfs has no /bin/sh yet"
        print(
            f"Warning: {reason}; running command directly on the host "
            "(no rootfs applied).",
            file=sys.stderr,
        )
    return command


def start_container(state: dict, command: list[str], no_proot: bool,
                    strict: bool = False) -> int:
    """Start `command` in the background; print the PID. Returns exit code.

    strict=True (image mode): never silently fall back to running on
    the host. If proot or /bin/sh is missing, fail loudly instead --
    a host fallback looks like it worked while running the wrong
    userland (or no apk/node at all).
    """
    if strict and not no_proot:
        rootfs = Path(state["rootfs"])
        if not has_bin_sh(rootfs):
            return fail(
                f"rootfs {rootfs} has no /bin/sh; extraction looks "
                "incomplete, not starting on the host"
            )
        if not shutil.which("proot"):
            return fail(
                "proot not found (pkg install proot); "
                "not starting on the host"
            )
    argv = build_command(state, command, no_proot)
    # Guest env (no LD_PRELOAD!) only when proot actually wraps the
    # command; host fallback keeps the Termux environment as-is.
    env = None
    if use_proot(state, no_proot):
        ensure_resolv_conf(Path(state["rootfs"]))
        env = guest_env()
    # nohup semantics: survive the terminal closing. Prefer the real
    # nohup binary when present; start_new_session detaches either way.
    nohup = shutil.which("nohup")
    if nohup:
        argv = [nohup] + argv

    logs_dir().mkdir(parents=True, exist_ok=True)
    log_file = open(state["log"], "ab")
    try:
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            env=env,
        )
    except OSError as exc:
        return fail(f"could not start command: {exc}")
    finally:
        log_file.close()

    state.update(
        status="running", pid=proc.pid, command=command, started_at=now()
    )
    save_state(state)
    print(proc.pid)
    return 0


def image_command(image: str, command: list[str]) -> list[str]:
    """Command for a fresh image container.

    Packages (nodejs for node images) are installed with apk first.
    `;` instead of `&&` on purpose: if apk fails the container stays
    up so the log can be inspected instead of vanishing instantly.
    """
    packages = IMAGES[image]["packages"]
    if not packages:
        return command or list(DEFAULT_COMMAND)
    install = f"apk add --no-cache {' '.join(packages)}"
    if command:
        return ["/bin/sh", "-c", f"{install}; exec {shlex.join(command)}"]
    check = "; node -v" if "nodejs" in packages else ""
    return ["/bin/sh", "-c", f"{install}{check}; exec tail -f /dev/null"]


def run_image(args: argparse.Namespace, image: str,
              command: list[str]) -> int:
    """Docker-like `run <image>`: pull (cached), create, start detached."""
    if args.container_name:
        if not NAME_RE.match(args.container_name):
            return fail(f"invalid container name {args.container_name!r}")
        if state_path(args.container_name).exists():
            return fail(f"container {args.container_name!r} already exists")
        name = args.container_name
    else:
        name = unique_name(image)

    try:
        tarball = download_alpine()
        rootfs = container_dir(name) / "rootfs"
        extract_rootfs(tarball, rootfs)
    except (RuntimeError, tarfile.TarError, OSError) as exc:
        return fail(str(exc))

    if not has_bin_sh(rootfs):
        # Incomplete extraction (truncated/corrupt cached tarball is
        # the usual cause). Fail loudly, drop the half-made container
        # and the cached tarball so a retry re-downloads, instead of
        # silently running the command on the host.
        shutil.rmtree(container_dir(name), ignore_errors=True)
        tarball.unlink(missing_ok=True)
        return fail(
            f"extracted rootfs has no /bin/sh ({rootfs}); the Alpine "
            "tarball looks incomplete, cache cleared -- run again to "
            "re-download"
        )

    state = create_container(name, image, rootfs)
    print(name)  # like Docker printing the new container id/name
    return start_container(state, image_command(image, command),
                           args.no_proot, strict=True)


def cmd_run(args: argparse.Namespace) -> int:
    command = args.command
    if command and command[0] == "--":
        command = command[1:]

    # Image mode: `run alpine`, `run node:alpine [-- cmd...]`.
    # A token with ':' can never be a container name (NAME_RE has no
    # colon). A bare image name with a command still means the old
    # `run <name> -- cmd` when a container with that name exists.
    target = args.name
    if target in IMAGES or ":" in target:
        if not (command and target in IMAGES
                and state_path(target).exists()):
            if target not in IMAGES:
                return run_hub(args, target, command)
            return run_image(args, target, command)

    if not command:
        if target not in IMAGES and not state_path(target).exists():
            return run_hub(args, target, command)
        if state_path(target).exists():
            return fail(
                "run needs a command, e.g. run <name> -- "
                "/bin/sh -c 'sleep 60', or run an image: run alpine"
            )
        return fail(
            f"no such container or image: {target!r} "
            f"(supported images: {', '.join(sorted(IMAGES))})"
        )

    state = load_state(target)
    if state is None:
        return fail(f"no such container: {target!r} (create it first)")
    state = refresh(state)
    if state["status"] == "running":
        return fail(f"container {target!r} is already running (pid {state['pid']})")
    return start_container(state, command, args.no_proot)


def terminate(state: dict) -> None:
    """SIGTERM the container's process group, SIGKILL if it lingers."""
    pid = state.get("pid")
    if not pid_alive(pid):
        return
    try:
        os.killpg(os.getpgid(pid), signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            return
    for _ in range(50):
        if not pid_alive(pid):
            return
        time.sleep(0.1)
    try:
        os.killpg(os.getpgid(pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def cmd_stop(args: argparse.Namespace) -> int:
    state = load_state(args.name)
    if state is None:
        return fail(f"no such container: {args.name!r}")
    state = refresh(state)
    if state["status"] != "running":
        return fail(f"container {args.name!r} is not running")
    terminate(state)
    state["status"] = "exited"
    save_state(state)
    print(args.name)
    return 0


def remove_container(name: str, force: bool) -> int:
    if not NAME_RE.match(name):
        return fail(f"invalid container name {name!r}")
    state = load_state(name)
    if state is None:
        return fail(f"no such container: {name!r}")
    state = refresh(state)
    if state["status"] == "running":
        if not force:
            return fail(
                f"container {name!r} is running; stop it first "
                f"or use rm -f {name}"
            )
        terminate(state)

    # Only ever delete inside our own containers/ dir. A rootfs given
    # via `create --rootfs` lives outside it and is left untouched.
    target = container_dir(name)
    if target.resolve().parent != containers_dir().resolve():
        return fail(f"refusing to remove {target}: outside containers dir")
    shutil.rmtree(target)

    log = Path(state.get("log") or logs_dir() / f"{name}.log")
    if log.resolve().parent == logs_dir().resolve():
        log.unlink(missing_ok=True)
    print(name)
    return 0


def cmd_rm(args: argparse.Namespace) -> int:
    result = 0
    for name in args.names:
        if remove_container(name, args.force) != 0:
            result = 1
    return result


def parse_run(rest: list[str]) -> argparse.Namespace | None:
    """Parse `run [-d] [--name X] [--no-proot] <image|name> [--] <cmd...>`.

    Done by hand because argparse.REMAINDER would swallow the
    --no-proot flag when it appears after the container name.
    -d/--detach is accepted for Docker familiarity; run is always
    detached (background) in this prototype.
    """
    no_proot = False
    container_name = None
    name = None
    command: list[str] = []
    i = 0
    while i < len(rest):
        token = rest[i]
        if token == "--":
            command = rest[i + 1:]
            break
        if name is None and token in ("-d", "--detach"):
            pass
        elif name is None and token == "--name" and i + 1 < len(rest):
            container_name = rest[i + 1]
            i += 1
        elif name is None and token.startswith("--name="):
            container_name = token.split("=", 1)[1]
        elif token == "--no-proot" and not command:
            no_proot = True
        elif name is None:
            name = token
        else:
            command = rest[i:]
            break
        i += 1
    if name is None:
        return None
    return argparse.Namespace(name=name, no_proot=no_proot,
                              container_name=container_name,
                              command=command)


IMAGE_RE = re.compile(
    r"^[a-z0-9]+(?:[._-][a-z0-9]+)*(?:/[a-z0-9]+(?:[._-][a-z0-9]+)*)*"
    r"(?::[A-Za-z0-9_][A-Za-z0-9_.-]{0,127})?$"
)


def run_hub(args, image, command):
    """Pull a real (arm64) image from Docker Hub and run its entrypoint."""
    if not IMAGE_RE.match(image):
        return fail(
            f"invalid image name {image!r} "
            f"(built-in images: {', '.join(sorted(IMAGES))}; "
            "or a Docker Hub name like hello-world or user/image:tag)"
        )
    name = args.container_name or unique_name(image)
    if state_path(name).exists():
        return fail(f"container {name!r} already exists")
    rootfs = container_dir(name) / "rootfs"
    try:
        entry = pull_hub_image(image, rootfs)
    except Exception as exc:
        shutil.rmtree(container_dir(name), ignore_errors=True)
        return fail(f"could not pull image {image!r}: {exc}")
    state = create_container(name, image, rootfs)
    print(name)
    cmd = command or entry or list(DEFAULT_COMMAND)
    return start_container(state, cmd, args.no_proot, strict=False)


def _hub_get(url, headers=None):
    req = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return resp.read()


def pull_hub_image(image, rootfs):
    """Download image layers from Docker Hub into rootfs (arm64).

    Returns the image Entrypoint+Cmd. Raises on any failure; the
    caller removes the half-made container.
    """
    repo, _, tag = image.partition(":")
    tag = tag or "latest"
    if "/" not in repo:
        repo = "library/" + repo
    token = json.loads(_hub_get(
        "https://auth.docker.io/token?service=registry.docker.io"
        f"&scope=repository:{repo}:pull"))["token"]
    headers = {
        "Authorization": "Bearer " + token,
        "Accept": ("application/vnd.oci.image.index.v1+json,"
                   "application/vnd.docker.distribution.manifest.list.v2+json,"
                   "application/vnd.oci.image.manifest.v1+json"),
    }
    manifest = json.loads(_hub_get(
        f"https://registry-1.docker.io/v2/{repo}/manifests/{tag}", headers))
    if "manifests" in manifest:  # multi-arch index: pick arm64
        arm = [m for m in manifest["manifests"]
               if m.get("platform", {}).get("architecture")
               in ("arm64", "aarch64")]
        if not arm:
            raise RuntimeError(f"image {image} has no arm64 version")
        manifest = json.loads(_hub_get(
            "https://registry-1.docker.io/v2/"
            f"{repo}/manifests/{arm[0]['digest']}", headers))
    rootfs.mkdir(parents=True, exist_ok=True)
    for layer in manifest.get("layers", []):
        data = _hub_get(
            f"https://registry-1.docker.io/v2/{repo}/blobs/{layer['digest']}",
            headers)
        with tarfile.open(fileobj=io.BytesIO(data)) as tar:
            tar.extractall(rootfs, filter="data")
    config = json.loads(_hub_get(
        "https://registry-1.docker.io/v2/"
        f"{repo}/blobs/{manifest['config']['digest']}", headers))
    cfg = config.get("config", {})
    return (cfg.get("Entrypoint") or []) + (cfg.get("Cmd") or [])


def main(argv: list[str] | None = None) -> int:
    if argv is None:
        argv = sys.argv[1:]
    if argv and argv[0] == "run" and not any(
        a in ("-h", "--help") for a in argv[1:2]
    ):
        args = parse_run(argv[1:])
        if args is None:
            return fail("run needs an image or container name, "
                        "e.g. run alpine, run node:alpine")
        return cmd_run(args)

    parser = argparse.ArgumentParser(
        prog="poor-docker",
        description="Tiny Docker-like CLI for Termux, built on proot (prototype).",
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_create = sub.add_parser("create", help="create a container")
    p_create.add_argument("name")
    p_create.add_argument("--image", default="alpine",
                          help="image label recorded in state (default: alpine)")
    p_create.add_argument("--rootfs",
                          help="use an existing rootfs directory instead of "
                               "creating an empty skeleton")
    p_create.set_defaults(func=cmd_create)

    p_ps = sub.add_parser("ps", help="list containers")
    p_ps.add_argument("-a", "--all", action="store_true",
                      help="show all containers, not only running ones")
    p_ps.set_defaults(func=cmd_ps)

    p_run = sub.add_parser(
        "run",
        help="run an image (alpine, node:alpine) or an existing "
             "container, in the background")
    p_run.add_argument("-d", "--detach", action="store_true",
                       help="accepted; run is always detached")
    p_run.add_argument("--name", dest="container_name",
                       help="name for the new container (image mode)")
    p_run.add_argument("name", help="image (alpine, node:alpine) or "
                                    "existing container name")
    p_run.add_argument("--no-proot", action="store_true",
                       help="run the command directly on the host, without proot")
    p_run.add_argument("command", nargs=argparse.REMAINDER,
                       help="optional command to run, after --")
    p_run.set_defaults(func=cmd_run)

    p_stop = sub.add_parser("stop", help="stop a running container")
    p_stop.add_argument("name")
    p_stop.set_defaults(func=cmd_stop)

    p_rm = sub.add_parser("rm", help="remove a container")
    p_rm.add_argument("-f", "--force", action="store_true",
                      help="stop the container first if it is running")
    p_rm.add_argument("names", nargs="+", metavar="name",
                      help="container name(s) to remove")
    p_rm.set_defaults(func=cmd_rm)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
