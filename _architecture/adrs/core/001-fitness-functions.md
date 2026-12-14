---
adr:
  id: "CORE-001"
  title: "Fitness functions: a decoupled enforcement suite"
  status: "Accepted"
  date: "2026-05-22"
  tags: ["fitness-functions", "ci", "enforcement"]
---

# ADR: Fitness functions

**Status:** Accepted

## Context

storm-pulse has four invariants worth mechanizing: [CORE-000](000-internal-module-architecture.md)'s two import rules (layer topology, no cross-boundary private imports) and two from the [Security Architecture](https://git.stormdevelopments.ca/official-public/storm-pulse/wiki/Security-Architecture) (exactly three runtime dependencies, no `shell=True` in subprocess calls). All four are the kind of rule that a reviewer who hasn't internalized it will let through on a locally-reasonable change. They want to be checked by a machine.

The obvious move is to drop them in the pytest suite. The problem with that move is signal conflation: "a function returned the wrong value" and "an architectural boundary was crossed" are different events, and a red CI run should say which one happened. A fitness failure deserves its own signal, its own command, and its own job.

**Options considered:**

1. **Fitness checks as pytest tests in `tests/`** - the django approach. Simplest, reuses the runner. But a fitness failure reads as a test failure, which is exactly the conflation this ADR exists to fix.
2. **Pytest tests behind a marker** - `@pytest.mark.fitness`, excluded by default, invoked separately. Decoupled by convention; survives only as long as marker discipline does. A bare `pytest` that forgets the marker silently reintroduces the conflation.
3. **A dedicated non-pytest runner** - chosen.

## Decision

The suite is extensible: a later ADR that mechanizes a new invariant adds a function, and `python -m fitness` runs them all. It currently holds nine - the four founding checks (two enforcing [CORE-000](000-internal-module-architecture.md), two enforcing [Security Architecture](https://git.stormdevelopments.ca/official-public/storm-pulse/wiki/Security-Architecture) invariants) plus five contract-and-boundary checks added by the integration and protocol ADRs, plus five added since (10 to 14, below).

| # | Function | Enforces | Mechanism |
|---|----------|----------|-----------|
| 1 | Layer topology | CORE-000 Rule 1 | `import-linter` |
| 2 | No cross-boundary private imports | CORE-000 Rule 2 | `fitness/` runner |
| 3 | No shell execution | Security Architecture, Layer 4 | `fitness/` runner |
| 4 | Runtime dependency allowlist | Security Architecture, supply chain | `fitness/` runner |
| 5 | Integration contract | CORE-005 (required core, first-party commands) | `fitness/` runner |
| 6 | State-merge fence | CORE-005 (one merge call site) | `fitness/` runner |
| 7 | External-loader no-execution | CORE-007 (P1 loader imports no package code) | `fitness/` runner |
| 8 | Wizard SDK purity & topology | CORE-007 (`sdk/` pure Foundation, `wizard/` imports no Feature) | `fitness/` runner |
| 9 | Declared wire shape | CORE-008 (`wire-contract.json` matches the emitting dataclasses) | `fitness/` runner |
| 10 | No listening socket | Security Architecture, Layer 1, and the published wiki claim | `fitness/` runner |
| 11 | Docs and comments stand on their own | A contributor reads this repository alone; a line that points at another repository instead of describing the behaviour fails | `fitness/` runner |
| 12 | CI runs what `make check` runs | Every check defined once, in the Makefile | `fitness/` runner |
| 13 | Every shell hatch ships sealed | CORE-004 (a shell argv is excluded while sealed) | `fitness/` runner |
| 14 | No publisher signing key in the agent | CORE-007 (signing lives in `authoring/`, outside the agent wheel) | `fitness/` runner |
| 15 | One compact JSON encoder | CORE-011 d4 (one canonical form, never two) | `fitness/` runner |
| 16 | Every emitted event is declared | CORE-011 d6 (undeclared fields refused at the agent) | `fitness/` runner |
| 17 | Tests run as the real user | A test proves the host it runs on, never a faked uid, permission or owner | `fitness/` runner |
| 18 | Every tailer keeps the cursor contract | Every class defining `confirm_shipped`, a `Protocol` excepted, runs the shared cursor suite | `fitness/` runner |
| 19 | Every external seam answers to the current grant | CORE-007 D3 (registration advertises, the current grant authorizes) | `fitness/` runner |
| 20 | Every hatch execution rechecks the seal | CORE-004 d6 (every sequence step is a dispatch) | `fitness/` runner |
| 21 | Every SDK field reaches the runtime | CORE-007 (an adapter's declaration is translated whole, or the field is named host-only) | `fitness/` runner |
| 22 | One owner for outbound frames | Every frame leaves through `stormpulse/agent/outbox.py`; no other module calls `.send(` | `fitness/` runner |

**Function 1 - Layer topology.** `import-linter` contracts in `.importlinter` express CORE-000's four-layer model as layered contracts: Foundation below Framework below Features below Entry, with Features forbidden from importing sibling Features. Same tool the control plane uses; shared tooling across both ends is deliberate.

**Function 2 - No cross-boundary private imports.** A custom check walks every module in `stormpulse/` and asserts no module imports a `_`-prefixed name defined in another module. Dunder names (`__version__`, `__all__`) are exempt: they are public module metadata by convention, and the codebase already has four legitimate `__version__` imports that would false-positive without the exemption. `import-linter` can't express this - it reasons about packages and modules, not the privacy of imported names - so it lives in the `fitness/` runner.

**Function 3 - No shell execution.** Asserts no `subprocess` call in `stormpulse/` passes `shell=True`. The 2026-05-22 scan found zero occurrences, so this function is a regression guard against future creep rather than a cleanup tool. Mechanizes the Security Architecture's Layer 4 commitment.

**Function 4 - Runtime dependency allowlist.** Two assertions. (a) `[project.dependencies]` in `pyproject.toml` is a subset of `{websockets, psutil, cryptography}`. (b) No module in `stormpulse/` imports a third-party top-level package outside that set plus the standard library. Part (a) catches an undeclared dependency in the manifest; part (b) catches the bypass where a package is installed into the environment and imported without ever being declared. The integration SDK and wizard engine add nothing to this line: they are standard-library plus the same three packages, and a private integration's wizard code is standard-library plus the versioned `stormpulse.sdk` only (CORE-007).

**Functions 5-8 - contract and boundary checks added by the integration ADRs.** Function 5 (CORE-005) asserts every registered Integration satisfies the required core and that command-contributing Integrations are first-party (inside `stormpulse/`). Function 6 (CORE-005) fences the state-merge primitive to its one legal call site. Function 7 (CORE-007) asserts the external-package loader never imports or executes package code. Function 8 (CORE-007) asserts the wizard SDK's boundaries: `sdk/` stays pure Foundation (it imports no other `stormpulse` module and no host-mutation primitive, so external plugin code can trust it) and the `wizard/` engine imports only Foundation, never a Feature - which is what makes its capability-provider dispatch (a lookup by token, invisible to Function 1) safe. Each cites the ADR it mechanizes, per the governance rule below.

**Function 9 - Declared wire shape.** [CORE-008](008-declared-wire-shape-for-emitted-state.md) asserts the checked-in `wire-contract.json` matches the field names and nesting of the dataclasses that actually serialize onto the wire. It is the first function to defend an *outbound* contract: functions 2 through 8 all guard something internal to this repo, while this one guards a promise made to a consumer we do not control and cannot test against. A rename that the artifact does not also carry fails the suite, which is what turns a diff to a struct into a diff to a contract.

**Function 11 - Docs and comments stand on their own.** Storm Pulse is read by contributors who do not have any other repository open beside it. A comment or ADR line that points at one of them instead of describing the behaviour leaves a hole in the text for that reader. The check walks every tracked text file for such references and fails on any; the glossary term for the far end of the wire is the control plane (CONTEXT.md). Added 2026-09-29, when a read of the ADRs as a newcomer found the pattern in fifteen files; those lines open the baseline and leave as each file is rewritten. Widened 2026-11-26 (seal pending): the same walk refuses a private deployment's names (an operator, a node, a private adapter), so anyone can run the agent for their own fleet; the README's Copyright line is the one allowed mention, and the tests and ADRs that still name one open their own baseline.

**Function 12 - CI runs what `make check` runs.** Every check is defined once, in the Makefile, and CI calls it by target. The check fails when a `make check` prerequisite has no CI caller, when the test workflow runs a scan tool directly instead of through make, when a job leaves the `docker` runner, or when the workflows disagree on the CI image tag. Added 2026-10-02, when the push-time dependency scan was found reading 1 exact pin of 98 locked packages while the YAML and the Makefile spelled the same commands twice; the scan now reads the installed tree, and this function keeps the YAML from forking from it again.

**Function 13 - Every shell hatch ships sealed.** A command whose argv hands text to `sh -c` (or bash, dash, zsh) runs whatever the signed envelope carries, and Function 3's `shell=True` scan cannot see it. The check builds every command the registry can hold, built-ins plus each in-tree Integration, and fails when such a command is missing from `SEALED_COMMANDS`, or when a sealed name is no longer a registered command. Added 2026-10-05, when a second hatch (`run_apply_block`) was found sealed by a hand-kept list in two places while the docs still spoke of one.

**Function 14 - No publisher signing key in the agent.** Package signing lives in the repo-root `authoring/` package, outside the agent wheel (CORE-007). The check walks `stormpulse/` and fails on any import of `authoring` or any use of an Ed25519 private key. The agent's own mTLS key is its transport credential, not a signing key, and is outside it. Added 2026-10-05: the guarantee lived as a test in `tests/authoring/` that grepped for one function name, so no local check ran it, and agent cert renewal (CORE-010) tripped it in CI by loading the agent's own key.

**Function 15 - One compact JSON encoder.** CORE-011 d4 rejects two canonical forms. The check fails on any compact `json.dumps(sort_keys=True)` spelling outside `stormpulse.sdk.declaration.canonical_json`; sites not yet migrated are `fitness/baseline.txt` lines, which only shrink. Added 2026-10-08 with protocol v2, sealed at the commit that lands this line.

**Function 16 - Every emitted event is declared.** CORE-011 d6: an undeclared event field is refused at the source. The check walks `emit(` and `record_call(` sites and fails on a (source, kind) or literal field with no `declare_event(`. Added 2026-10-08 with protocol v2, sealed at the commit that lands this line.

**Function 17 - Tests run as the real user.** A test that patches `os.geteuid`, `os.access`, `os.stat` or `pwd`/`grp` proves the branch it picked, not the host it runs on. The check walks `tests/` and reports each file with its count of such fakes; fault injection (`os.replace`, `os.fsync`) and metric sources are outside it. Added 2026-10-21, after CI as root failed two spool tests that passed for the wrong reason; 30 fakes in 5 files open the baseline by count and leave as each file runs as the real user. Sealed at the commit that lands this line.

**Function 18 - Every tailer keeps the cursor contract.** A tailer moves its checkpoint on an ACK, so a source kind tested only in its own file can rewind, skip or stall that checkpoint unseen. The check reads `stormpulse/` by AST and fails when a class defining `confirm_shipped` is missing from `TAILERS` in `tests/logging/test_cursor_contract.py`, or when that tuple is gone. Added 2026-10-25 with 0.8.1 (the 0.8.1 stability spec, STAB-01 and STAB-02; removed, last at 95aa47c), when the shared suite's first run found 17 failing cases across the four tailers against the 2 predicted; built in b52a06e. Sealed at the commit that lands this line. Amended 2026-12-04 (seal pending): a class with `Protocol` among its direct bases is skipped, since it declares `confirm_shipped` and moves no checkpoint; the four tailers now answer to one such interface, `LogReader` in `stormpulse/logging/reader.py`, and a class implementing it is still checked.

**Function 19 - Every external seam answers to the current grant.** CORE-007 D3 as amended 2026-10-26: registration advertises, the current grant authorizes. The check translates a probe adapter whose every `Callable` field is a tripwire, revokes on disk, and fails when a command still authorizes or a queued job attempt runs after `command_contributor` is revoked, or when any callback on the translated Integration reaches adapter code after `integration_load` is revoked. Added 2026-10-26, after an audit at `46b16c2` ran a revoked adapter's command both ways while 156 tests stayed green. Sealed at the commit that lands this line.

**Function 20 - Every hatch execution rechecks the seal.** CORE-004 d6: a mid-run seal takes effect on the next dispatch, and for a sequence every step is one. The check boots a throwaway agent unsealed, replaces `subprocess.run` with a recorder, and fails when a shell argv (Function 13's `SHELLS`) spawns after a sequence's earlier step reseals, or after a reseal before a single request. An unsealed control of each case must reach the shell, so a probe blinded by some other refusal fails instead of passing. Added 2026-10-26, after an audit at `46b16c2` ran a hatch step after a mid-sequence reseal: the seal was checked once per batch while the fence was already checked per step. Sealed at the commit that lands this line.

**Function 21 - Every SDK field reaches the runtime.** CORE-007: the loader translates an `SdkIntegration` into the internal `Integration`. A field the translation forgets is dropped without a sound, and Function 19 walks only the `Callable` fields, so a data field such as `event_source` sits outside it. The check translates Function 19's probe adapter with every field set and fails when a field set on the SDK side is missing or empty on the `Integration` field of the same name; values are wrapped on the way across, so it checks set, never equal. A field with no runtime counterpart is named in `HOST_ONLY`, which opens as `{wizard}` (driven by the CLI) and only shrinks; a name there that is no SDK field, or that `Integration` also has, fails. Added 2026-11-18 with 0 offenders. Sealed at the commit that lands this line.

**Function 22 - One owner for outbound frames.** The outbox is the one module that writes to the socket: a pass-through that catches nothing, so each producer keeps its own failure handling and the wire is unchanged. The check walks `stormpulse/` by AST and fails on any `.send(` attribute call, whatever the receiver is named, so a renamed socket is caught too. The outbox is excluded by path as the owner; elsewhere only `outbox.send` passes, and only where the module imports `outbox` from `stormpulse.agent`. Added 2026-11-18, when 20 direct socket sends in 7 files moved onto it and 0 remained. Sealed at the commit that lands this line.

**Function 23 - Secrets never at rest.** [CORE-017](017-every-garage-job-ends-in-a-known-outcome.md) d5: a create's result carries a new key's secret, held in memory until its ack and never written to disk or a log. The check walks `stormpulse/` by AST and fails on a log call (a level method on a receiver named `log`, `logger` or `logging`) or a file write (`write_text`, `write_bytes`, `write`, `writelines`, `dump`, the `atomic_write` helpers) when an argument names a secret-bearing value: an identifier, string subscript or `.get` key shaped like a secret, password, token or credential, or a whole answer (`payload`, `envelope`, `result`, `params`, `stdout`) passed bare, in an f-string or through a serializer. A field read off an answer names only that field; a name ending `_file`, `_path` or `_dir` is a location; `sys.stdout` and `sys.stderr` print and store nothing. A name is a proxy, so the stronger guard is the canary test (`tests/agent/test_secrets_never_at_rest.py`), which drives a recognizable credential through a create, the pending list, a resend, an ack, an expiry, a handler exception and a shutdown, and finds it in no log record and no file under the state dir. Added 2026-12-13 with 0 offenders. Sealed at the commit that lands this line.

One candidate check - asserting every command in the registry uses an absolute binary path - remains unmechanized: most coupled to registry internals, hardest to mechanize cleanly. It stays a code-review concern until it earns its place.

**Mechanization.**

- Function 1 runs as `lint-imports`.
- Functions 2 through 23 live in a `fitness/` package at the repo root: a sibling of `tests/`, deliberately not under it and not listed in `[tool.pytest.ini_options] testpaths`. Plain Python, not pytest. `python -m fitness` runs them all.
- The `fitness/` runner runs every check and reports every violation before exiting non-zero, never fail-fast. Stopping at the first violation would hide the rest; the cost of decoupling from pytest is hand-rolled reporting, and the reporting has to be honest.
- `make fitness` runs the whole suite: `lint-imports && python -m fitness`.

## Consequences

**Positive:**

- A red `fitness` job is unambiguous: an invariant was crossed, not a behaviour changed.
- The two CORE-000 rules and two Security Architecture commitments stop depending on whether the reviewer happened to know them.
- The suite is gating from commit one; no warn-mode, no period where CI is green over a broken rule.
- New fitness functions have a home. Adding a check as a later ADR mechanizes a new invariant is a known-shape operation - the suite has grown from the founding four to nine this way.

**Negative:**

- A non-pytest runner means hand-rolled failure reporting. No pytest assertion introspection; the harness has to print clear, located, per-check failures itself.
- The plain-list baseline has no mechanical floor. A careless hand can add an entry instead of fixing a violation; the mitigation is review alone. The original 23 entries are burned down and the baseline ships empty, but the weak point stands as a guard against the next time the codebase grows debt.
- `import-linter` is a new dev dependency. Dev-only, so it doesn't touch Function 4's runtime allowlist, but it is one more tool in `[project.optional-dependencies] dev`.
- Two test surfaces now exist (`pytest` and `make fitness`). A contributor has to know to run both. CI runs both regardless; the cost is local muscle memory.

## Governance

**Automated enforcement.** `make fitness` runs in CI as its own job (per [CORE-002](002-release-and-ci-cd-pipeline.md)) and gates releases. A violation outside the baseline turns the job red and stops a release.

**Manual review.** Any new fitness function has to cite the document it mechanizes; a check with no ADR or Security Architecture clause behind it is rejected. A new baseline entry is rejected: the baseline only shrinks, a new violation is fixed not parked. Merging the fitness suite into pytest, or moving the checks behind a pytest marker, requires a new ADR superseding this one.

**Related ADRs:**

- [CORE-000 Internal module architecture](000-internal-module-architecture.md) - the rules functions 1 and 2 mechanize.
- [CORE-002 Release and CI-CD pipeline](002-release-and-ci-cd-pipeline.md) - runs this suite as a CI job and a release gate.
