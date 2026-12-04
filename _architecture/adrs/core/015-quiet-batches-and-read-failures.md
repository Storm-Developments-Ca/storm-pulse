---
adr:
  id: "CORE-015"
  title: "A log group says what its read found: lines, nothing, or a failure"
  status: "Proposed"
  date: "2026-12-04"
  authors:
    - "Maintainer (decisions)"
    - "Claude (draft)"
  tags: ["logs", "events", "wire-protocol", "privacy"]
---

# ADR: A log group says what its read found: lines, nothing, or a failure

**Tier: timeless.** Grilled 2026-12-03 and 2026-12-04, maintainer-ruled. Proposed until the maintainer seals it. Verify against `stormpulse/logging/outcome.py`, `stormpulse/logging/reader.py`, `stormpulse/agent/log_watch.py` and `log_loop` in `stormpulse/agent/loops.py`.

**Architectural Characteristics:**

- **Auditability.** Silence on a log group used to mean two things. Now the agent says which: "read and empty" or "could not read".
- **Security over auditability, at decision 4.** The failure event carries a reason from a closed list. It never carries the reader's stderr or a path, which could hold a container name, a file layout or a secret. The detail stays in the node's journal.
- **Auditability against itself, at decision 5.** A group may read every 2 seconds. One event per failed read would fill the 4,096-event buffer and push out other sources' events. The agent reports the start, an hourly repeat and the recovery.
- **Extendability.** One declared `LogReader` interface replaces a union of four classes. The type checker checks a fifth reader.

## Context

A log read has three outcomes: new lines, nothing new, or no read at all. Before this change all three looked the same from outside the reader. A failed read returned an empty list, an empty read sent nothing, and so a broken source and a quiet source were both silent.

A control plane could only call a stream dead after "no batch for 24 hours". That is slow for a real failure and wrong for a healthy source that logs nothing for a day.

## Decision

1. **The reader states its outcome.** A read returns its lines, possibly none, or raises `ReadFailed` with a reason from a closed list. The shipper passes up `Batch`, `Empty` or `Failed`. The rule is written once, on `LogReader`.

2. **Quiet batch.** A group whose read ran, found nothing, and has sent no batch for one hour sends an empty `log.batch`.
   - The hour is a fixed constant, not a config key. Any batch sent restarts it.
   - Its range is zero-width, at the place the read ended.
   - A journald group with no cursor yet has no position and sends none.
   - It is tracked until its ACK with no read range. Its ACK confirms nothing and it never holds a group from reading.

3. **Read failure is an event.** A failed read is reported on `events.batch`, source `logs`, kind `log_read_failed`. The `log.batch` payload does not change.

4. **The failure carries the group and a reason, nothing else.** Fields `group` and `failure_reason`. The reasons are `ReadFailureReason` in `stormpulse/protocol/reasons.py`:
   - `source_missing`: the file to read is not there.
   - `tool_missing`: docker or journalctl is not installed.
   - `tool_failed`: docker or journalctl ran and exited in error.
   - `read_timed_out`: the read hit its deadline with nothing read.
   - `read_error`: the OS refused the read, the spawn or the pipe.

   The names do not reuse a command's `read_failed` or `timeout`. The list is stated here because `wire-contract.json` lists field names, not values.

5. **A failure is said at its start and hourly; a recovery after a clean minute.**
   - `log_read_failed` goes out when reads start failing, then at most once an hour while they keep failing.
   - `log_read_recovered` (field `group`) goes out once, on the first read that runs 60 seconds or more after the last failure.
   - A read that merely runs is not a recovery. A restarted Docker follow can run for a few seconds and die again. Measured against a follow that took 3 seconds to fail: 10 events in 32 seconds without this rule, 1 with it.
   - Each event also writes one line to the node's journal.

6. **A failed read never sends a quiet batch.** A quiet batch means the source was read and was empty.

7. **State outlives the connection.** The failing flag and the quiet hour live on the agent for the life of the process and use `time.monotonic()`. A reconnect neither repeats a failure event nor loses a recovery.

8. **An unknown `log.batch.ack` is an event too.** Kind `log_batch_ack_unknown` under `logs`, one field `count`, nothing about the batch.
   - The first is sent at once. After that, at most one an hour, carrying the count held since.
   - An ACK that arrives after the pending batch was pruned is unknown. Without the bound, a stalled control plane would cause one event per batch per group.
   - A quiet batch's ACK is never unknown.

## Alternatives turned down

- **A field on `log.batch`.** A failed read has no range to ship, so the message would gain a second shape. The failure would also arrive on the log path, when the agent reports its other failures (`collect_failed`, `events_nacked`) as events.
- **A new message type.** A second channel, with its own ACK and digest entry, for a signal events already carry.
- **Silence only.** The state before this change.
- **Every failed read as an event.** Floods the buffer at a 2 second read interval and says no more than the start and the recovery do.
- **Recovery on the first read that runs.** Flaps on a source that restarts and fails again within seconds. See decision 5.

## Privacy

- **What data:** a log group's name (operator-chosen config), a reason code from the list above, and a count of unknown ACKs. No log line, path, stderr text or batch content.
- **What purpose:** telling the operator whether a log group's silence is a quiet source or a failed read.
- **What bound:** `events.declare_event` refuses an event carrying any other field, and the reason is a `ReadFailureReason` member.
- **Who sees it:** the operator of the control plane the agent is enrolled with.

The events carry no personal information.

## Consequences

- The contract digest moves: three event kinds under a new `logs` source. The control plane updates first, then the agents. The v1 digest does not move.
- A control plane can now read "no batch for over an hour" as a signal. Before, only 24 hours meant anything.
- A journald unit whose journal is empty sends no quiet batch and reads as dead to the control plane. journald cannot tell a unit that never logged from one that is misspelled or removed, so the agent does not vouch for either.
- journald cannot report a removed unit as `source_missing`, and a missing Docker container reports `tool_failed`: telling them apart would mean matching the tool's error text.
- Not changed here: `stormpulse investigate logs-pipeline` still calls a window with no batches "quiet source" and clears the group (`stormpulse/cli/investigate/logs_pipeline.py:29-34`). That window can now also mean a failed read or an older agent. The command does not read the new events yet.

## Operability

Nothing to configure. A failure reads the same in the node's journal (`stormpulse logs -g "group=<name>"`) as on the wire.
