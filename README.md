<img src="https://git.stormdevelopments.ca/official-public/storm-pulse/raw/branch/main/icon.svg" alt="" width="96" align="right">

# Storm Pulse Agent

[![CI](https://git.stormdevelopments.ca/official-public/storm-pulse/actions/workflows/test.yml/badge.svg)](https://git.stormdevelopments.ca/official-public/storm-pulse/actions)
[![License: AGPL-3.0](https://img.shields.io/badge/license-AGPL--3.0-blue.svg)](https://git.stormdevelopments.ca/official-public/storm-pulse/src/branch/main/LICENSE)
[![Typed: mypy strict](https://img.shields.io/badge/mypy-strict-blue.svg)](https://mypy-lang.org/)
![83 runtime files](https://img.shields.io/badge/runtime_files-83-blue.svg)
![50 CLI and setup files](https://img.shields.io/badge/CLI_and_setup_files-50-blue.svg)
![4 integrations](https://img.shields.io/badge/integrations-4-blue.svg)
![78 integration files](https://img.shields.io/badge/integration_files-78-blue.svg)
![22 fitness functions](https://img.shields.io/badge/fitness_functions-22-blue.svg)
![3 dependencies](https://img.shields.io/badge/dependencies-3-blue.svg)

The rootless fleet agent. It mostly observes, and drives rootless Docker. It
connects outbound to your control plane over a mutual-TLS WebSocket, streams
metrics, logs and events, and runs whitelisted commands. It never runs as root:
every `stormpulse` command refuses UID 0 before it parses an argument. It opens
no listening ports.

## A kernel with Integrations plugged in

The kernel does what every install shares: connect to the control plane, prove
identity, dispatch commands, ship metrics, logs and events, run jobs. It names
no Integration. Each Integration is one package that registers itself through a
contract, so adding one adds a package and no kernel code.

| Integration | Drives | What it adds |
|-------------|--------|--------------|
| `garage` | A Garage S3 node | Bucket and cluster state, and whitelisted admin commands |
| `caddy` | A Caddy reverse proxy | Commands, and TLS certificate lifecycle events |
| `rclone` | The `rclone` binary | S3-to-S3 migration jobs: estimate, migrate, restore test |
| `zfs` | OpenZFS pools | Pool health every five minutes, read only |

An Integration is off until its config section enables it. The
[Architecture](https://git.stormdevelopments.ca/official-public/storm-pulse/wiki/Architecture) page explains the model and walks through
writing one, and [External Integrations](https://git.stormdevelopments.ca/official-public/storm-pulse/wiki/External-Integrations) covers
loading one from your own package.

## How it works

1. The agent connects outbound to the control plane, which verifies the agent's
   client certificate before it accepts the WebSocket.
2. It sends `register`, its whole self-declaration, then pushes metrics every 15
   seconds.
3. The control plane sends HMAC-signed commands. The agent verifies signature,
   nonce and expiry before it runs anything.
4. A command is a whitelisted argv template with absolute paths, run with
   `shell=False`. Its parameters are typed and validated first.

Two sign-off commands are the deliberate exception: they run signed shell text.
They ship sealed, and only the operator on the host can open them, with
`stormpulse signoff unseal`. [PROTOCOL.md](https://git.stormdevelopments.ca/official-public/storm-pulse/src/branch/main/PROTOCOL.md) has the detail.

## Security

Five layers, each independent.

- **Network**: no inbound ports. The agent initiates every connection.
- **Transport**: mutual TLS with a per-agent certificate from a private CA.
- **Application**: HMAC-SHA256, a nonce and an expiry on every command.
- **Execution**: whitelisted commands only, absolute paths, `shell=False`,
  validated parameters.
- **OS**: never root. A sudo-less operator user against rootless Docker, no
  docker group, `NoNewPrivileges` on the systemd user unit.

The [Security Architecture](https://git.stormdevelopments.ca/official-public/storm-pulse/wiki/Security-Architecture) page has the threat
model, including what the design does not defend against. Found a
vulnerability? [SECURITY.md](https://git.stormdevelopments.ca/official-public/storm-pulse/src/branch/main/SECURITY.md) has the reporting path.

## Install

```bash
pip install storm-pulse-agent
```

Python 3.12 or newer. Three runtime dependencies: `websockets`, `psutil`,
`cryptography`.

Run every command as the sudo-less operator user that owns rootless Docker.
Config and credentials live under `~/.config/stormpulse/`, data under
`~/.local/share/stormpulse/`, and the agent runs as a systemd user unit.

```bash
stormpulse enroll ENDPOINT AGENT_ID TOKEN   # once: get a certificate
stormpulse init                             # write the config and the unit
stormpulse run                              # connect
stormpulse status                           # inspect, no network needed
```

The [Setup Guide](https://git.stormdevelopments.ca/official-public/storm-pulse/wiki/Setup-Guide) covers the operator user, permissions,
systemd and the firewall.

## Documentation

- [REFERENCE.md](https://git.stormdevelopments.ca/official-public/storm-pulse/src/branch/main/REFERENCE.md): every command and every config field
- [PROTOCOL.md](https://git.stormdevelopments.ca/official-public/storm-pulse/src/branch/main/PROTOCOL.md): what the agent says on the wire
- [CONTEXT.md](https://git.stormdevelopments.ca/official-public/storm-pulse/src/branch/main/CONTEXT.md): the words this project uses
- [Setup Guide](https://git.stormdevelopments.ca/official-public/storm-pulse/wiki/Setup-Guide): full install, enrollment, systemd
- [Architecture](https://git.stormdevelopments.ca/official-public/storm-pulse/wiki/Architecture): the kernel and Integration model
- [Customize Commands](https://git.stormdevelopments.ca/official-public/storm-pulse/wiki/Customize--Commands): disable a command, or whitelist your own
- [Log Shipping](https://git.stormdevelopments.ca/official-public/storm-pulse/wiki/Logging): tailing container and file logs
- [Garage Integration](https://git.stormdevelopments.ca/official-public/storm-pulse/wiki/Garage-Integration) and [Caddy Integration](https://git.stormdevelopments.ca/official-public/storm-pulse/wiki/Caddy-Integration)
- [Investigate](https://git.stormdevelopments.ca/official-public/storm-pulse/wiki/Investigate): one-shot case files for a flapping agent
- [Protocol Specification](https://git.stormdevelopments.ca/official-public/storm-pulse/wiki/Protocol-Specification): message formats and versioning

## Develop

```bash
git clone https://git.stormdevelopments.ca/official-public/storm-pulse.git && cd storm-pulse
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
make check
```

`make check` runs the tests, strict mypy and the fitness functions that hold
the architecture and security rules. It needs no Docker, no network and no
credentials. [DEVELOPMENT.md](https://git.stormdevelopments.ca/official-public/storm-pulse/src/branch/main/DEVELOPMENT.md) covers testing against real
systems and the wire contract.

## License

AGPL-3.0 - see [LICENSE](https://git.stormdevelopments.ca/official-public/storm-pulse/src/branch/main/LICENSE).

Copyright (c) 2026 Mathew Storm.
