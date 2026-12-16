import importlib.util
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

import numpy as np
import pytest

from argus.backend.models.argus_ai import SCTErrorEventEmbedding
from argus.backend.plugins.sct.events.embedding import EventEmbedder
from argus.backend.plugins.sct.events.normalizer import normalize
from argus.backend.plugins.sct.service import SCTService
from argus.backend.service.client_service import ClientService
from argus.backend.tests.sct_events.helpers import event_payload, stored_embedding, stored_fingerprint, submitted_run

SCRIPT = Path(__file__).parents[4] / "scripts" / "migration" / "migration_2026-12-16_reembed_sct_events.py"
STALL = "(DatabaseLogEvent Severity.ERROR) type=REACTOR_STALLED: Reactor stalled for 512 ms on shard 3"
KEPT_VECTOR = [1.0] + [0.0] * 383


@pytest.fixture(scope="module")
def migration(argus_db):
    spec = importlib.util.spec_from_file_location("reembed_sct_events", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
async def run_id(client_service: ClientService, fake_test) -> UUID:
    return await submitted_run(client_service, fake_test)


async def _stored_row(sct_service: SCTService, run_id: UUID, message: str, ts: float, fingerprint: str | None) -> datetime:
    payload = event_payload(run_id, "ERROR", message, ts)
    await sct_service.submit_event(run_id, payload)
    event_ts = datetime.fromtimestamp(payload["ts"], tz=UTC)
    await SCTErrorEventEmbedding(run_id=run_id, ts=event_ts, embedding=KEPT_VECTOR, fingerprint=fingerprint).save()
    return event_ts


async def test_a_row_without_a_fingerprint_gets_the_fingerprint_and_the_vector_of_its_message(
    migration, sct_service, run_id
):
    ts = await _stored_row(sct_service, run_id, STALL, datetime.now(tz=UTC).timestamp(), fingerprint=None)
    counts = Counter()

    migration.Reembedder(counts).reembed(run_id)

    assert await stored_fingerprint(run_id, "ERROR", ts) == normalize(STALL).fingerprint
    assert np.allclose(await stored_embedding(run_id, "ERROR", ts), EventEmbedder().embed(STALL).vector)
    assert counts["written"] == 1


async def test_a_row_with_a_fingerprint_stays_as_it_is(migration, sct_service, run_id):
    ts = await _stored_row(sct_service, run_id, STALL, datetime.now(tz=UTC).timestamp(), fingerprint="kept")
    counts = Counter()

    migration.Reembedder(counts).reembed(run_id)

    assert await stored_fingerprint(run_id, "ERROR", ts) == "kept"
    assert await stored_embedding(run_id, "ERROR", ts) == KEPT_VECTOR
    assert counts["written"] == 0


async def test_the_count_takes_only_rows_without_a_fingerprint(migration, sct_service, run_id):
    now = datetime.now(tz=UTC).timestamp()
    await _stored_row(sct_service, run_id, STALL, now, fingerprint=None)
    await _stored_row(sct_service, run_id, f"{STALL} again", now + 1, fingerprint="kept")
    counts = Counter()

    migration.Reembedder(counts).count(run_id)

    assert counts == Counter({"ERROR": 1})


async def test_the_runs_come_newest_first(migration, client_service, fake_test):
    older = await submitted_run(client_service, fake_test)
    newer = await submitted_run(client_service, fake_test)

    runs = migration.runs_newest_first()

    assert runs.index(newer) < runs.index(older)


def test_a_new_run_moves_no_other_run_to_another_part(migration):
    runs = [uuid4() for _ in range(20)]
    parts = [migration.runs_of_part(runs, index, 4) for index in range(4)]
    with_a_new_run = [migration.runs_of_part([uuid4(), *runs], index, 4) for index in range(4)]

    assert sorted(run for part in parts for run in part) == sorted(runs)
    for before, after in zip(parts, with_a_new_run, strict=True):
        assert [run for run in after if run in runs] == before


def test_a_part_must_name_an_index_below_the_number_of_parts(migration):
    assert migration.part("1/4") == (1, 4)
    with pytest.raises(Exception, match="from 0 to 3"):
        migration.part("4/4")
