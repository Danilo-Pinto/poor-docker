# Changelog

## Unreleased
- `run <image>` pulls real arm64 images from Docker Hub (layers + entrypoint), e.g. `run hello-world`; built-in alpine/node:alpine unchanged
- Invalid image names fail before any network access

## 0.1.0 - 2026-12-30
- create, ps, run, stop, rm
- Docker-like `run <image>` with Alpine download
- node:alpine with nodejs + npm
- Verified on Termux: Express server running inside container
