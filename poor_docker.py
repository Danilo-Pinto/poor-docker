#!/usr/bin/env python3
"""poor-docker: a tiny Docker-like CLI for Termux, built on proot.

Prototype scope:
  create <name>            create a container (rootfs dir + state file)
  ps [-a]                  list running containers (or all with -a)
  run <name> -- <cmd...>   start a container command in the background
  stop <name>              stop a running container

This is NOT real Docker. There is no kernel isolation (no namespaces,
no cgroups): proot only fakes a root filesystem in user space. Android
can still kill background processes; `termux-wake-lock` helps.

State lives in $POOR_DOCKER_HOME (default: ~/.poor-docker):
  containers/<name>/state.json   container metadata
  containers/<name>/rootfs/      the container root filesystem
  logs/<name>.log                stdout/stderr of the background command
"""

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]*$")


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
        # Skeleton only: no image is downloaded in this prototype.
        # Extract an Alpine minirootfs tarball into this directory to
        # get a real userland (see README).
        for sub in ("bin", "etc", "proc", "sys", "dev", "tmp", "root"):
            (rootfs / sub).mkdir(parents=True, exist_ok=True)

    state = {
        "name": args.name,
        "image": args.image,
        "rootfs": str(rootfs),
        "status": "created",
        "pid": None,
        "command": None,
        "created_at": now(),
        "started_at": None,
        "log": str(logs_dir() / f"{args.name}.log"),
    }
    save_state(state)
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


def build_command(state: dict, command: list[str], no_proot: bool) -> list[str]:
    """Wrap the command in proot when possible, else run it directly."""
    rootfs = Path(state["rootfs"])
    proot = shutil.which("proot")
    if not no_proot and proot and (rootfs / "bin" / "sh").exists():
        return [proot, "-R", str(rootfs), "-w", "/", "--"] + command
    if not no_proot:
        reason = "proot not found" if not proot else "rootfs has no /bin/sh yet"
        print(
            f"Warning: {reason}; running command directly on the host "
            "(no rootfs applied).",
            file=sys.stderr,
        )
    return command


def cmd_run(args: argparse.Namespace) -> int:
    command = args.command
    if command and command[0] == "--":
        command = command[1:]
    if not command:
        return fail("run needs a command, e.g. run <name> -- /bin/sh -c 'sleep 60'")

    state = load_state(args.name)
    if state is None:
        return fail(f"no such container: {args.name!r} (create it first)")
    state = refresh(state)
    if state["status"] == "running":
        return fail(f"container {args.name!r} is already running (pid {state['pid']})")

    argv = build_command(state, command, args.no_proot)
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


def cmd_stop(args: argparse.Namespace) -> int:
    state = load_state(args.name)
    if state is None:
        return fail(f"no such container: {args.name!r}")
    state = refresh(state)
    if state["status"] != "running":
        return fail(f"container {args.name!r} is not running")
    try:
        os.killpg(os.getpgid(state["pid"]), signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        try:
            os.kill(state["pid"], signal.SIGTERM)
        except ProcessLookupError:
            pass
    state["status"] = "exited"
    save_state(state)
    print(args.name)
    return 0


def parse_run(rest: list[str]) -> argparse.Namespace | None:
    """Parse `run [--no-proot] <name> [--] <command...>`.

    Done by hand because argparse.REMAINDER would swallow the
    --no-proot flag when it appears after the container name.
    """
    no_proot = False
    name = None
    command: list[str] = []
    i = 0
    while i < len(rest):
        token = rest[i]
        if token == "--":
            command = rest[i + 1:]
            break
        if token == "--no-proot" and name is None:
            no_proot = True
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
    return argparse.Namespace(name=name, no_proot=no_proot, command=command)


def main(argv: list[str] | None = None) -> int:
    if argv is None:
        argv = sys.argv[1:]
    if argv and argv[0] == "run" and not any(
        a in ("-h", "--help") for a in argv[1:2]
    ):
        args = parse_run(argv[1:])
        if args is None:
            return fail("run needs a container name")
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

    p_run = sub.add_parser("run", help="start a container command in the background")
    p_run.add_argument("name")
    p_run.add_argument("--no-proot", action="store_true",
                       help="run the command directly on the host, without proot")
    p_run.add_argument("command", nargs=argparse.REMAINDER,
                       help="command to run, after --")
    p_run.set_defaults(func=cmd_run)

    p_stop = sub.add_parser("stop", help="stop a running container")
    p_stop.add_argument("name")
    p_stop.set_defaults(func=cmd_stop)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
