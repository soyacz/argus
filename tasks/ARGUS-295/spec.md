# ARGUS-295 — Wrong duplicate grouping of SCT events

## Overview

A normalizer replaces `MessageSanitizer`. It parses a message once into the
event class, the subtype, the body and the frames of the trace, and it scrubs
the run-specific values in one regex pass. It returns a fingerprint, which is
a hash of the class, the subtype and the frame names, and a short text for
the embedding model. An event is a duplicate only when its fingerprint equals
the fingerprint of an original and their cosine distance is below 0.05. Each
embedding row stores the fingerprint of its event. A coredump event without
a stack is always an original. A migration script writes the fingerprint and
the new vector to the stored rows, newest run first.

## Constraints

- The model, the 384 dimensions and `MAX_TOKENS` = 256 stay. The model takes
  108 ms per event at 256 tokens and 231 ms at 512, on one thread.
- The schema change is additive.
- The duplicate check stays one single-partition read per event.
- The eval dedup and the processor use one duplicate rule.
- `argus run events` and the similar events routes keep their fields.

## Design

### Measurements of the sanitizer

Measured on 86 distinct ERROR and CRITICAL messages of 9 runs, 277 to 62,512
characters, 10 event classes.

| Measure | Value |
|---|---|
| Time per event | median 1.2 ms, mean 4.4 ms, maximum 19.7 ms: 30 passes, about 0.3 ms per 1,000 characters |
| Slowest steps | `remove_scylla_data_paths`, `remove_sct_paths`, `remove_node_names`, `simplify_namespaces`: 53% of the time |
| Tokens after the sanitizer | median 1,168. 61 of 86 messages exceed 256, and 50 exceed 512 |
| Share of the event cost | about 4%. The model takes about 100 ms |

The sanitizer costs little next to the model. Its real loss is the token
window: the model reads the first 256 tokens, and the sanitizer leaves the
frame that tells two stalls apart at token 855 to 929.

### Defects of the sanitizer

| Defect | Kind | Seen on real messages |
|---|---|---|
| `remove_memory_addresses` runs before `simplify_stack_trace`, whose stack line pattern needs the address. The stack is never reduced to its function names | order | 0 of 213 to 223 stack lines match, in each of 3 coredump events |
| `remove_iso_timestamps` matches only the text that `simplify_namespaces` produces later (`56_816+00:00`), and only with a zone | order | the timestamp survives in 46 of 46 log events |
| `remove_backtrace_unwanted_lines` looks for `backtrace` in the first 1,000 raw characters, before any step removes the address list | order | the filter does not run for 1 of 42 backtraces |
| `remove_eol` turns an escaped `\n` into a space after the steps that work per line. `remove_metadata` then deletes to the end of the text | order | read from the code. No sample holds an escaped `\n` |
| `_remove_inlined_starting` tests a line start without the leading space | pattern | `(inlined by)` survives in 42 of 42 backtraces |
| The IPv6 pattern matches a C++ namespace made of hex letters | pattern | `db::` becomes `IP` in 22 messages |
| The process pattern expects `[scylla[N]]`. The log holds `scylla[N]` | pattern | the PID survives in 46 of 46 log events |
| `executable_version=[\d\.]` matches one character | pattern | `2027.1.0` leaves `027_1.0` |

### Options

| | A. One normalizer per event type | B. Fingerprint, then embedding | C. One scrub pass, embedding only |
|---|---|---|---|
| A duplicate is | distance below 0.05 | equal fingerprint and distance below 0.05 | distance below 0.05 |
| 24 stalls of run `9ffdb400` | 1 group | 7 groups, none mixes two holders | 1 group |
| Distinct backtraces stay apart | no: each type needs a rule that names its deciding frame | yes, for every trace format | no |
| Time per event | not measured | 0.4 ms mean, 1.4 ms for 62,512 characters | 1.9 ms: the scrub reads every frame line |
| Code | one normalizer for each of the 11 classes in the samples, and one more for each new class | about 120 lines in the prototype, against 239 today | one pattern, about 40 lines |
| Stored embeddings | new vector for each row | new vector and one new column for each row | new vector for each row |

A and C fail on the data. With the holder inside the window, at token 147 to
167, all 169 pairs of stalls with different holders are still at a distance
of 0.0039 to 0.0225. Two stalls with one holder and different frame lists are
0.0027 to 0.0074 apart. No threshold separates them. B is the design.

### Normalizer

```mermaid
flowchart TD
    M[Event message] --> P[Parse once: class, subtype, body, frames]
    P --> F[Fingerprint: hash of class, subtype, frame names]
    P --> S[Scrub the body in one pass]
    S --> T[Text: class, subtype, body or signal, frame names]
    T --> V[Vector]
    F --> K{Coredump event<br>without frames?}
    K -->|yes| O
    K -->|no| Q{An original of the run and severity<br>has this fingerprint?}
    V --> Q
    Q -->|no| O[Original: store vector and fingerprint, summarize]
    Q -->|yes| D{Distance below 0.05?}
    D -->|no| O
    D -->|yes| X[Duplicate: set duplicate_id]
```

- The parser reads three frame formats: a decoded Scylla backtrace
  (`function at file:line`, with or without `(inlined by)`), a coredump stack
  (`#N 0xADDR function`), and a Python traceback
  (`File "path", line N, in function`). A coredump gives the frames of the
  crashing thread.
- A frame name is the qualified function name. Template arguments, call
  arguments, addresses, files and line numbers are not part of it.
- One list names the frames that say nothing about the failure. The
  fingerprint and the text leave them out, so one failure has one fingerprint
  on every node and on every shard, shard 0 included. The list serves every
  event type.

  | Frames | Names |
  |---|---|
  | Trace capture | `seastar::backtrace`, `seastar::current_backtrace*`, `seastar::current_tasktrace`, the stall detector, the large allocation warning |
  | Scheduler loop | `seastar::reactor::*` |
  | Thread start | `seastar::smp::*`, `seastar::app_template::*`, `seastar::posix_thread::*`, `start_thread`, `thread_start`, `clone`, `main`, `scylla_main`, `__libc_start_main`, `_start` |
  | Signal raise | `__pthread_kill_implementation`, `raise` |
  | Standard library | `std::*` |
- The scrub is one compiled pattern of named alternatives: id, timestamp,
  node name, IP address, memory address, process, shard, path, long hex
  value, number. The engine consumes each character once, so no rule reads
  the output of another rule. The order of the alternatives is the only
  precedence.
- The text holds the class, the subtype, the scrubbed body cut at a fixed
  length, then the frame names. A stall takes 189 to 335 tokens, and its
  holder sits before token 170.
- A coredump stack replaces the body. The text then holds the class, the
  signal and the frame names. The coredumpctl header (PID, command line, core
  file URL, nemesis) holds no failure data, and it differs between two cores
  of one failure.
- SCT publishes a coredump event without a stack when it finds a new core,
  and a second event with the stack after the upload. Each event without a
  stack is a distinct core, and its message holds no crash data. So it is
  always an original.
- The similar events of a duplicate come from the vector of its original,
  which has the same frames.

Prototype results, on 93 messages: the 24 stalls and the 7 coredumps of run
`9ffdb400`, and 62 messages of 8 other runs.

| Check | Result |
|---|---|
| All 93 messages | today 56 groups. The design gives 66 |
| 24 stalls of run `9ffdb400` | 7 groups for 4 holders. Three groups span two nodes |
| 7 coredumps of run `9ffdb400` | 6 groups. The 2 events with a stack have equal frames, a distance of 0.0000, and form one group. The 5 events without a stack are 5 groups |
| Pairs of one run with equal fingerprint and frames | 67 pairs, largest distance 0.0292 |
| 62 messages of 8 other runs | today 48 groups, of which 5 merges join different frame lists (2 `OVERSIZED_ALLOCATION`, 1 `REACTOR_STALLED`, 2 `DisruptionEvent`). The design gives 53 groups |

| Condition | Behavior |
|---|---|
| The message has no frames | The fingerprint covers the class and the subtype. The distance decides |
| A coredump event has no frames | The event is an original |
| The message has no event header | The class and the subtype are empty |
| A stored row of the run has no fingerprint | It matches no event. The new event is an original |
| The text is empty | The event leaves the queue with no embedding |

## Contracts

### Inputs

```
SCTEvent.message    # header "(Class Severity.X) ... type=SUBTYPE ...", body, trace
```

### Outputs

```sql
ALTER TABLE argus_tablets.sct_error_event_embedding ADD fingerprint text;
ALTER TABLE argus_tablets.sct_critical_event_embedding ADD fingerprint text;
```

A dated script under `scripts/migration/` reads the id and the start time of
each SCT run and sorts the runs newest first. For each run, it reads the rows
of both tables, normalizes the message of each event, and writes the
fingerprint and the new vector. It skips a row that has a fingerprint. So a
stopped script continues where it stopped, and the rows that the processor
writes stay as they are. It leaves `duplicate_id` as it is. It costs about
0.1 s of CPU per row.

Consumers:

- `argus run events`: the same JSON. A run returns more events, and each
  `repeated_at` list is shorter.
- Zeus builds one triage item and one similar events lookup per returned
  event, up to `LOOKED_UP_EVENTS_LIMIT` = 100 per run. It needs no change.
  QATOOLS-822 already plans for distinct events from Argus.
- Similar events: the same request and response.

### Module API

```python
@dataclass(frozen=True, slots=True)
class NormalizedEvent:
    fingerprint: str        # SHA-1 hex of the class, the subtype and the frame names
    text: str               # the input of the embedding model
    always_original: bool   # a coredump event without a stack

def normalize(message: str) -> NormalizedEvent: ...

@dataclass(frozen=True, slots=True)
class EmbeddedEvent:
    fingerprint: str
    vector: np.ndarray
    always_original: bool = False

class EventEmbedder:
    def embed(self, message: str) -> EmbeddedEvent: ...
    def embed_many(self, messages: list[str]) -> list[EmbeddedEvent]: ...

def is_duplicate(event: EmbeddedEvent, original: EmbeddedEvent) -> bool: ...
```

## Risks

| Risk | Response |
|---|---|
| A run gets more originals, so more embedding rows, more summaries, and more Zeus triage items. A reactor stall rarely repeats its exact stack | The summary backlog limit and the Zeus lookup limit bound the cost. The intent asks that distinct backtraces stay apart |
| Before the migration, a lookup compares a new vector with stored vectors of the old text. The nearest stored vector belongs to the same event or fingerprint for 52 of 62 samples | Run the migration script right after the deploy. It fixes the newest runs first. Its `--count` gives the number of rows, and `--part I/N` splits the runs over N processes by run id |
| Two builds inline differently, so one failure has two fingerprints across runs | The fingerprint is compared only inside one run |
| A core that SCT uploads gives two Zeus triage items: the event without a stack and the event with the stack. Run `9ffdb400` has 2 such cores | A run has few cores. The item of the event without a stack is short |

## Deferred work

- ARGUS-288 moves the event processing to the core. `normalize` is a pure
  function of the message, so it moves with the processor.

## Decisions

- The fingerprint covers every frame of the trace, for every event type.
  The 24 stalls give 7 groups for 4 holders, because one holder releases
  through several call paths, and each path is a distinct backtrace. Zeus
  triage decides if two events belong to one failure. The investigation of a
  repeat in another call path or another nemesis is short, because it
  reproduces the same problem, and it can add details to the same issue.
  (spec)
- The distance check stays after the fingerprint. Events with equal frames
  and a different error text stay apart, and an event without frames has no
  other signal. (spec)
- The parser reads the trace format, so one parser serves every event class
  and a new class needs no code. (spec)
- A coredump stack replaces the body in the text, so two cores with equal
  frames are one group. (spec)
- A coredump event without a stack is always an original. Each one is a
  distinct core, and no other signal tells two of them apart. (spec)
- The migration fixes the newest runs first, and it skips the rows that have
  a fingerprint. (spec)
- The migration writes the fingerprint and the vector only. Stored runs keep
  their duplicate groups. A regroup needs a summary for each new original.
  (spec)
