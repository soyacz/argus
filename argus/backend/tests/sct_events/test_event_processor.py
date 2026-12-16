from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest

from argus.backend.models.argus_ai import SCTErrorEventEmbedding
from argus.backend.plugins.sct.events import processor as processor_module
from argus.backend.plugins.sct.events.embedding import EventEmbedder
from argus.backend.plugins.sct.events.normalizer import normalize
from argus.backend.plugins.sct.events.processor import EventProcessor, QueuedEvent
from argus.backend.plugins.sct.events.summary_dispatcher import SummaryDispatcher
from argus.backend.plugins.sct.service import SCTService
from argus.backend.plugins.sct.testrun import SCTEventSeverity, SCTUnprocessedEvent
from argus.backend.service.client_service import ClientService
from argus.backend.tests.sct_events.helpers import (
    event_payload,
    queued,
    stored_embedding,
    stored_events,
    stored_fingerprint,
    submitted_run,
)

STALL = "Reactor stalled for 512 ms on shard 3, backtrace: 0x1234 0x5678"
STALL_WITH_HOLDER = (
    "(DatabaseLogEvent Severity.ERROR) type=REACTOR_STALLED: Reactor stalled for 512 ms on shard 3\n"
    "Backtrace:\n"
    "{holder} at ./service/storage_proxy.cc:100\n"
    "seastar::reactor::run_tasks(seastar::reactor::task_queue&) at ./seastar/src/core/reactor.cc:2600\n"
)
CORE_WITHOUT_STACK = (
    "(CoreDumpEvent Severity.ERROR) period_type=one-time during_nemesis={nemesis} "
    "node=Node longevity-db-node-9ffdb400-0-4 [10.142.0.36] (rack: RACK0)\n"
    "executable=/opt/scylladb/libexec/scylla executable_version=2027.1.0"
)


@pytest.fixture
def processor() -> EventProcessor:
    return EventProcessor(EventEmbedder(), SummaryDispatcher({}))


@pytest.fixture
async def run_id(client_service: ClientService, fake_test) -> UUID:
    return await submitted_run(client_service, fake_test)


async def _submit(sct_service: SCTService, run_id: UUID, severity: str, message: str,
                  ts: float | None = None) -> QueuedEvent:
    payload = event_payload(run_id, severity, message, ts)
    await sct_service.submit_event(run_id, payload)
    return QueuedEvent(run_id=run_id, severity=severity, ts=datetime.fromtimestamp(payload["ts"], tz=UTC))


async def test_error_and_critical_events_get_embeddings_in_their_tables(processor, sct_service, run_id):
    now = datetime.now(tz=UTC).timestamp()
    error = await _submit(sct_service, run_id, "ERROR", STALL, now)
    critical = await _submit(sct_service, run_id, "CRITICAL", "Scylla process aborted on node-2", now + 1)

    await processor.process([error, critical])

    assert len(await stored_embedding(run_id, "ERROR", error.ts)) == 384
    assert len(await stored_embedding(run_id, "CRITICAL", critical.ts)) == 384
    assert await stored_embedding(run_id, "CRITICAL", error.ts) is None
    assert await queued(run_id) == []


async def test_a_repeated_message_in_a_run_is_marked_duplicate(processor, sct_service, run_id):
    now = datetime.now(tz=UTC).timestamp()
    first = await _submit(sct_service, run_id, "ERROR", STALL, now)
    repeat = await _submit(sct_service, run_id, "ERROR", STALL, now + 1)

    await processor.process([first, repeat])

    events = {event["ts"]: event for event in await stored_events(run_id)}
    [first_event, repeat_event] = sorted(events.values(), key=lambda event: event["ts"])
    assert first_event["duplicate_id"] is None
    assert repeat_event["duplicate_id"] == first_event["event_id"]
    assert await stored_embedding(run_id, "ERROR", first.ts) is not None
    assert await stored_embedding(run_id, "ERROR", repeat.ts) is None
    assert await queued(run_id) == []


async def test_the_same_message_in_another_run_is_unique(processor, sct_service, client_service, fake_test, run_id):
    other_run_id = await submitted_run(client_service, fake_test)
    first = await _submit(sct_service, other_run_id, "ERROR", STALL)
    second = await _submit(sct_service, run_id, "ERROR", STALL)

    await processor.process([first, second])

    [event] = await stored_events(run_id)
    assert event["duplicate_id"] is None
    assert await stored_embedding(run_id, "ERROR", second.ts) is not None


async def test_two_stalls_with_distinct_backtraces_stay_two_originals(processor, sct_service, run_id):
    now = datetime.now(tz=UTC).timestamp()
    first = await _submit(sct_service, run_id, "ERROR",
                          STALL_WITH_HOLDER.format(holder="service::abstract_write_response_handler::timeout_cb()"), now)
    second = await _submit(sct_service, run_id, "ERROR",
                           STALL_WITH_HOLDER.format(holder="service::storage_proxy::remote::handle_write()"), now + 1)

    await processor.process([first, second])

    assert [event["duplicate_id"] for event in await stored_events(run_id)] == [None, None]
    assert await stored_fingerprint(run_id, "ERROR", first.ts) != await stored_fingerprint(run_id, "ERROR", second.ts)


async def test_the_stored_row_holds_the_fingerprint_of_its_event(processor, sct_service, run_id):
    event = await _submit(sct_service, run_id, "ERROR", STALL)

    await processor.process([event])

    assert await stored_fingerprint(run_id, "ERROR", event.ts) == normalize(STALL).fingerprint


async def test_a_stored_row_without_a_fingerprint_matches_no_event(processor, sct_service, run_id):
    now = datetime.now(tz=UTC).timestamp()
    old = await _submit(sct_service, run_id, "ERROR", STALL, now)
    await processor.process([old])
    await SCTErrorEventEmbedding(run_id=run_id, ts=old.ts, embedding=await stored_embedding(run_id, "ERROR", old.ts),
                                 fingerprint=None).save()
    repeat = await _submit(sct_service, run_id, "ERROR", STALL, now + 1)

    await processor.process([repeat])

    assert [event["duplicate_id"] for event in await stored_events(run_id)] == [None, None]


async def test_a_coredump_without_a_stack_is_always_an_original(processor, sct_service, run_id):
    now = datetime.now(tz=UTC).timestamp()
    first = await _submit(sct_service, run_id, "ERROR", CORE_WITHOUT_STACK.format(nemesis="AddRemoveDcNemesis"), now)
    repeat = await _submit(sct_service, run_id, "ERROR", CORE_WITHOUT_STACK.format(nemesis="AddRemoveDcNemesis"),
                           now + 1)

    await processor.process([first, repeat])

    assert [event["duplicate_id"] for event in await stored_events(run_id)] == [None, None]
    assert await stored_embedding(run_id, "ERROR", repeat.ts) is not None


async def test_an_event_whose_message_normalizes_to_nothing_is_dequeued(processor, sct_service, run_id):
    event = await _submit(sct_service, run_id, "ERROR", "0x1234")

    await processor.process([event])

    assert await stored_embedding(run_id, "ERROR", event.ts) is None
    assert await queued(run_id) == []


async def test_a_failing_embedder_keeps_the_queue_row(processor, sct_service, run_id, monkeypatch):
    def unavailable(texts):
        raise RuntimeError("model download failed")

    monkeypatch.setattr(processor._embedder, "model", unavailable)
    event = await _submit(sct_service, run_id, "ERROR", STALL)

    await processor.process([event])

    assert await stored_embedding(run_id, "ERROR", event.ts) is None
    assert len(await queued(run_id)) == 1


async def test_reprocessing_an_event_does_not_mark_it_a_duplicate_of_itself(processor, sct_service, run_id):
    event = await _submit(sct_service, run_id, "ERROR", STALL)

    await processor.process([event])
    await processor.process([event])

    [stored] = await stored_events(run_id)
    assert stored["duplicate_id"] is None
    assert await stored_embedding(run_id, "ERROR", event.ts) is not None


async def test_the_sweep_takes_old_rows_and_leaves_fresh_ones(processor, sct_service, client_service, fake_test,
                                                              run_id):
    fresh_run_id = await submitted_run(client_service, fake_test)
    await _submit(sct_service, fresh_run_id, "ERROR", STALL)
    legacy = await _submit(sct_service, run_id, "ERROR", STALL)
    legacy_row = SCTUnprocessedEvent.model_construct()
    legacy_row.run_id, legacy_row.severity, legacy_row.ts, legacy_row.queued_at = (
        legacy.run_id, legacy.severity, legacy.ts, None)
    await legacy_row.save()

    processed = await processor.sweep(timedelta(minutes=10))

    assert processed >= 1
    assert await stored_embedding(run_id, "ERROR", legacy.ts) is not None
    assert await queued(run_id) == []
    assert len(await queued(fresh_run_id)) == 1

    await processor.sweep(timedelta(0))

    assert await queued(fresh_run_id) == []


async def test_events_of_other_severities_are_not_queued(sct_service, run_id):
    for severity in (SCTEventSeverity.WARNING.value, SCTEventSeverity.NORMAL.value):
        await sct_service.submit_event(run_id, event_payload(run_id, severity, STALL))

    assert await queued(run_id) == []


async def test_a_failed_event_without_a_queue_row_is_queued_for_the_sweep(processor, sct_service, run_id, monkeypatch):
    def unavailable(texts):
        raise RuntimeError("model download failed")

    event = await _submit(sct_service, run_id, "ERROR", STALL)
    await EventProcessor._dequeue(event)
    monkeypatch.setattr(processor._embedder, "model", unavailable)

    await processor.process([event])

    assert await queued(run_id) == [(event.severity, event.ts.replace(tzinfo=None))]


async def test_the_sweep_drains_the_queue_page_by_page(processor, sct_service, run_id, monkeypatch):
    monkeypatch.setattr(processor_module, "SWEEP_PAGE_SIZE", 1)
    now = datetime.now(tz=UTC).timestamp()
    subtypes = ["REACTOR_STALLED", "BAD_ALLOC", "RUNTIME_ERROR"]
    events = [await _submit(sct_service, run_id, "ERROR", f"(DatabaseLogEvent Severity.ERROR) type={subtype}: {STALL}",
                            now + index)
              for index, subtype in enumerate(subtypes)]

    await processor.sweep(timedelta(0))

    assert await queued(run_id) == []
    for event in events:
        assert await stored_embedding(run_id, "ERROR", event.ts) is not None
