# poor-docker for Termux

A tiny Docker-like CLI for [Termux](https://termux.dev/), built on
[proot](https://github.com/proot-me/proot). Termux has no systemd and no
real Docker, so this prototype fakes the container experience in user
space: each "container" is a root filesystem directory plus a state
file, and commands run in the background detached from the terminal.

**Prototype status:** `create`, `ps`, `run`, `stop`, and `rm` work, including
Docker-like `run <image>` with automatic Alpine download. Dockerfile
build is not implemented yet.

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

Like Docker, `run <image>` pulls, creates and starts a container in
the background. Built-in images: `alpine` and `node:alpine` (aliases:
`alpine:latest`, `node`, `node:latest`) -- the Alpine minirootfs
(aarch64 on phones), downloaded once and cached in
`~/.poor-docker/images/`; `node` images run
`apk add --no-cache nodejs npm` inside the container on start.

Any other name is pulled from Docker Hub (arm64 variant, layers
extracted, image entrypoint run), so the official hello-world works
with no hand-moving files:

```sh
./poor-docker run hello-world
cat ~/.poor-docker/logs/hello-world-1.log   # Hello from Docker!
```

```sh
# Pull Alpine (first time only), create + start in the background.
# Prints the container name (alpine-1, alpine-2, ...) and its PID.
./poor-docker run alpine

# Same, with Node.js installed via apk; check the log for `node -v`
./poor-docker run node:alpine
cat ~/.poor-docker/logs/node-alpine-1.log

# Name it yourself, and/or give it a command
./poor-docker run --name web node:alpine -- node -e 'console.log("hi")'

# A mini Express server. App files live in $HOME/app (Termux home),
# never in /app -- Android blocks root paths.
./poor-docker run --name web node:alpine -- /bin/sh -c 'mkdir -p $HOME/app && cd $HOME/app && npm init -y && npm i express && node index.js'

# List running containers (add -a to see all)
./poor-docker ps
./poor-docker ps -a

# Stop it
./poor-docker stop node-alpine-1

# Delete it (container dir + log). A running container is refused;
# rm -f stops it first. Several names work too: rm -f a b c
./poor-docker rm node-alpine-1
./poor-docker rm -f web
```

With no command, the container just stays up (`tail -f /dev/null`).
If `apk add` fails, the container still stays up so you can read the
error in its log instead of it vanishing.

The lower-level flow still works too:

```sh
# Create a container (rootfs skeleton + state file, no download)
./poor-docker create demo

# Start a command in an existing container (prints the PID)
./poor-docker run demo -- /bin/sh -c 'sleep 60'

# Stop it
./poor-docker stop demo
```

State lives in `~/.poor-docker` (override with `POOR_DOCKER_HOME`):

```
~/.poor-docker/
  images/alpine-minirootfs-*.tar.gz   cached download, reused by run
  containers/<name>/state.json        metadata: image, status, PID, command
  containers/<name>/rootfs/           the container root filesystem
  logs/<name>.log                     stdout/stderr of the background command
```

## Giving a container a real userland

`run <image>` does this for you. Manually: `create` only makes an
empty rootfs skeleton, so extract an Alpine minirootfs into it (or
point `--rootfs` at one you already have, for example a proot-distro
install):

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
executes the command as
`proot --link2symlink -0 -r <rootfs> -b /dev -b /proc -b /sys -b $HOME -w $HOME/app <command>`,
with `LD_PRELOAD` removed from the environment: Termux's
libtermux-exec.so rewrites `/bin/*` to `$PREFIX/bin/*`, which does
not exist inside the guest and makes proot die with
`execve("/bin/sh"): No such file or directory`. The working
directory is `$HOME/app` in your Termux home (created if missing,
bound into the container at the same path). Never put user files in
root paths like `/app`: on Android that resolves to the Android
root, which is blocked. Always use `$HOME/app`. The Alpine
minirootfs ships no `/etc/resolv.conf`, so one with public
nameservers is written into the rootfs if missing (apk/npm DNS).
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
- More images (python:alpine, ...) on top of the Alpine base
- `logs`, `exec`
- Volumes via proot bind mounts (`-v host:container`)
