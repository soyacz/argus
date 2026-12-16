# ARGUS-295 — Wrong duplicate grouping of SCT events

## Problem

Argus marks SCT events with different backtraces as duplicates of one event.
The run then shows one failure where it has several. The reader sees the
first backtrace and a list of repeat times, and the other backtraces stay
hidden behind it.

A duplicate has no embedding of its own. The similar events of a duplicate
come from the embedding of its original, so a lookup across runs also points
to the issue of a different failure.

The message sanitizer that prepares the text for the embedding is slow, and
its steps depend on their order: an early step removes text that a later
step needs to match.

## Who it affects

- A test engineer who reads the events of a run misses the distinct failures.
- The argus CLI folds each duplicate into `repeated_at` of its original, so
  `argus run events` hides the same failures.
- Zeus reads `repeated_at` and `similar_events` through the argus CLI. It
  investigates one failure and links the wrong issue for the others
  (QATOOLS-822).

## Evidence

Jira: [ARGUS-295](https://scylladb.atlassian.net/browse/ARGUS-295). Found in
QATOOLS-822. Read from `upstream/master` at `0083046f`.

- `argus/backend/plugins/sct/events/processor.py:114-153`: Argus embeds each
  new ERROR or CRITICAL event and compares it with the events of the run
  that have the same severity. A cosine distance below
  `DUPLICATE_DISTANCE_THRESHOLD` = 0.05 (line 31) sets `duplicate_id`, and
  the event gets no embedding of its own.
- `EventEmbedder.embed` (`embedding.py:182`) runs `MessageSanitizer`, which
  strips IPs, node names, ids, addresses and some paths. BGE-small-en then
  embeds the first `MAX_TOKENS` = 256 tokens (lines 51 and 89). The model
  maximum is 512.
- The argus CLI (`cli/cmd/run_nemeses_events.go:132-170`) folds duplicates
  into `repeated_at`.
- `similar_events` for a duplicate uses the embedding of the original
  (`service.py:666-672`).
- Run `9ffdb400-dc2f-4472-82e7-0baabb4186b9` has 24 `TOPOLOGY_BARRIER_STALL`
  messages with 4 different holders: `abstract_write_response_handler`,
  `storage_proxy::remote::handle_write`, `tablet_sstable_streamer`, and
  `vnode_effective_replication_map` through `foreign_ptr::destroy_on`. All
  pairs are at a distance of 0.0023 to 0.021, so all 24 are one group. The
  holder frame sits at token 855 to 929.
- The reproduction data and scripts are in the QATOOLS-822 report, directory
  `reports/qatools-822/rc1/` of the Zeus repository (`stalls.json`, `sim.py`,
  `pos.py`).
- `OVERSIZED_ALLOCATION` and reactor stall events likely have the same
  problem.

The words of the user on the sanitizer:

> I do not like the sanitizer in general, so it may be worth refactoring it
> as a whole. Maybe a specific sanitizer per event type? Or something else.
> Today the sanitizer is fairly slow, and removing something early makes a
> later regex miss what it should catch.

## What good looks like

- Events with distinct backtraces are never in one duplicate group.
- Real repeats of one failure on other nodes are still in one group.
- A test covers the 4 holders of run `9ffdb400-dc2f-4472-82e7-0baabb4186b9`.
- The similar events of an event come from that event's own failure.
- The text preparation does not depend on the order of its steps, and it
  costs less time per event than it does today.

## Out of scope

- The LLM summary of an event.
- The way the argus CLI folds `duplicate_id` into `repeated_at`.
- Events of the WARNING and NORMAL severities, which Argus does not embed.
- The events of run types other than SCT (ARGUS-288).
