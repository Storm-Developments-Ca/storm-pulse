# Developing Storm Pulse

`make check` is the whole gate and needs no Docker, no network and no
credentials. This page covers the two things it does not explain by itself.

## The wire tier

The default suite fakes the systems the agent drives. The wire tier runs
against the real ones in throwaway containers, which is the only way to catch a
dependency release that renames a JSON field, changes a status code, or reworks
an error string.

One directory and one container per Integration, under `tests/wire/<name>/`.
Each owns a `<name>-up` / `test-<name>-wire` pair:

```bash
make garage-up           # digest-pinned Garage on loopback (ports 3910/3913)
make test-garage-wire    # ~40 tests, ~12s
make garage-down

make test-wire           # every integration at once (needs every container up)
```

Each harness mints its own credentials on first use, so there is nothing to
configure and no secret to source. It fails loudly, never skips, if the
container is not up.

Testing a Garage upgrade before the fleet takes it:

```bash
GARAGE_IMAGE=dxflrs/garage:v2.4.0 make garage-up && make test-garage-wire
```

## The wire contract

`wire-contract.json` is generated from the live dataclasses (`make
wire-contract`) and `make check` fails when the checked-in copy drifts from
them. Its `messages` section declares every message the agent sends or
receives, each field with its JSON type, nullability and whether it is
required, units carried in the field name (`_bytes`, `_seconds`, `_percent`).
Two digests ride in the file during the protocol overlap: `digest` covers
`integrations` alone and is what the control plane's reconcile gate reads
today; the agent still sends it on register, and it leaves the payload when
that gate reads `contract_digest` (ruled 2026-10-10; the control plane's own
ADR sets the date). `contract_digest` covers `integrations`, `messages` and
`commands` and is the v2 value. A `vectors` section, outside both digests,
holds a fixed `command.request` and `command.sequence`, the test key they are
signed with (the byte ramp `00..1f`, never a real key) and the expected
`hmac`. Each
`commands.<name>` entry types its params and declares its `result` shape
(`{root, classes}` through the same walker, null where the command returns
none). The `events.batch` entry carries `sources`, `{source: {kind: [fields]}}` straight
from the event registry, so the control plane vendors what each source may
send; Function 16 of `make check` fails on an `emit(` whose kind or field
nobody declared, and the contract check fails when the file and the registry
disagree. `integration_events`, outside both digests, publishes the spool
segment format and this host's integration sources; the checked-in file lists
none, since integrations are loaded per host.
