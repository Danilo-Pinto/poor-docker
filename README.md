# poor-docker for Termux

A tiny Docker-like CLI for [Termux](https://termux.dev/), built on
[proot](https://github.com/proot-me/proot). Termux has no systemd and no
real Docker, so this prototype fakes the container experience in user
space: each "container" is a root filesystem directory plus a state
file, and commands run in the background detached from the terminal.

**Prototype status:** `create`, `ps`, `run`, and `stop` work. Image
download/build (Dockerfile support) is not implemented yet.

## Honest limits

- This is **not real Docker**. There is no kernel isolation — no
  namespaces, no cgroups, no resource limits. proot only redirects
  filesystem paths in user space; the process still runs as your
  Termux user.
- Android can kill background processes at any time. Run
  `termux-wake-lock` before starting long-lived containers, and expect
  containers to die when Android reclaims memory.
- No networking setup: a container command shares the phone's network
  as-is. There is no port publishing because there is nothing to
  publish through.

## Requirements

- Termux with Python 3 and proot:

  ```sh
  pkg install python proot
  ```

## Usage

```sh
# Create a container (rootfs skeleton + state file)
./poor-docker create demo

# List running containers (add -a to see all)
./poor-docker ps
./poor-docker ps -a

# Start a command in the background (prints the PID)
./poor-docker run demo -- /bin/sh -c 'sleep 60'

# Stop it
./poor-docker stop demo
```

State lives in `~/.poor-docker` (override with `POOR_DOCKER_HOME`):

```
~/.poor-docker/
  containers/<name>/state.json   metadata: image, status, PID, command
  containers/<name>/rootfs/      the container root filesystem
  logs/<name>.log                stdout/stderr of the background command
```

## Giving a container a real userland

`create` only makes an empty rootfs skeleton — no image is downloaded.
To run real commands under proot, extract an Alpine minirootfs into
the container's rootfs (or point `--rootfs` at one you already have,
for example a proot-distro install):

```sh
./poor-docker create demo
cd ~/.poor-docker/containers/demo/rootfs
curl -LO https://dl-cdn.alpinelinux.org/alpine/v3.20/releases/aarch64/alpine-minirootfs-3.20.3-aarch64.tar.gz
tar xf alpine-minirootfs-3.20.3-aarch64.tar.gz
cd -
./poor-docker run demo -- /bin/sh -c 'cat /etc/os-release; sleep 60'
./poor-docker ps
```

When proot is available and the rootfs contains `/bin/sh`, `run`
executes the command as `proot -R <rootfs> -w / -- <command>`.
Otherwise it warns and runs the command directly on the host.
`--no-proot` forces host execution:

```sh
./poor-docker run demo --no-proot -- python3 -c 'import time; time.sleep(60)'
```

Background execution uses `nohup` (when present) plus a detached
session, so closing the Termux terminal does not kill the container
command. `ps` checks whether the recorded PID is still alive and
marks dead containers as `exited`.

## Tests

```sh
python3 -m unittest discover -s tests -v
```

## Roadmap

- `build` from a Dockerfile-like file (FROM / RUN / COPY subset),
  executing each step inside the rootfs via proot
- Image download (Alpine minirootfs) on `create`
- `logs`, `exec`, `rm`
- Volumes via proot bind mounts (`-v host:container`)
