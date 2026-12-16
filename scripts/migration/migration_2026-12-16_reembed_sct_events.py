"""Write the fingerprint and the new vector to each stored SCT event embedding (ARGUS-295).

The event processor compares a new event only with the rows of its run that have a
fingerprint, and the similar events lookup compares vectors of the normalized text. The
script brings the rows that the processor wrote before the normalizer to that state.

It reads the id and the start time of each SCT run and works through the runs newest
first, so the runs that people look at now get correct similar events first. For each
run, it reads the rows of both embedding tables, normalizes the message of each event,
and writes the fingerprint and the new vector. It skips a row that has a fingerprint. So
a stopped script continues where it stopped, and the rows that the processor writes stay
as they are. ``duplicate_id`` stays as it is: the stored runs keep their duplicate groups.

One row costs about 0.1 s of CPU. Count the rows first, then start one process per part:

    uv run python scripts/migration/migration_2026-12-16_reembed_sct_events.py --count
    uv run python scripts/migration/migration_2026-12-16_reembed_sct_events.py --part 0/4
    uv run python scripts/migration/migration_2026-12-16_reembed_sct_events.py --run-id <uuid>

Run ``sync-models`` with the new release before the script: it adds the ``fingerprint`` column.
"""

import argparse
import logging
from collections import Counter
from datetime import datetime
from uuid import UUID

from cassandra.concurrent import execute_concurrent
from cassandra.query import SimpleStatement

from argus.backend.db import ScyllaCluster
from argus.backend.models.argus_ai import SCTCriticalEventEmbedding, SCTErrorEventEmbedding
from argus.backend.plugins.sct.events.embedding import EventEmbedder
from argus.backend.plugins.sct.testrun import SCTEvent, SCTEventSeverity, SCTTestRun
from argus.backend.util.logsetup import setup_application_logging

setup_application_logging(log_level=logging.INFO)
LOGGER = logging.getLogger(__name__)
DB = ScyllaCluster.get()

EMBEDDING_MODELS = {
    SCTEventSeverity.ERROR.value: SCTErrorEventEmbedding,
    SCTEventSeverity.CRITICAL.value: SCTCriticalEventEmbedding,
}
CONCURRENCY = 32
FETCH_SIZE = 1000


def table(model) -> str:
    return f"{model._get_keyspace()}.{model.table_name()}"


def runs_newest_first() -> list[UUID]:
    select = SimpleStatement(f"SELECT id, start_time FROM {table(SCTTestRun)}", fetch_size=FETCH_SIZE)
    runs = [(row["start_time"] or datetime.min, row["id"]) for row in DB.session.execute(select)]
    return [run_id for _, run_id in sorted(runs, reverse=True)]


class Reembedder:
    def __init__(self, counts: Counter):
        self.counts = counts
        self.embedder = EventEmbedder()
        self.read_rows = {
            severity: DB.session.prepare(f"SELECT ts, fingerprint FROM {table(model)} WHERE run_id = ?")
            for severity, model in EMBEDDING_MODELS.items()
        }
        self.write_rows = {
            severity: DB.session.prepare(
                f"UPDATE {table(model)} SET embedding = ?, fingerprint = ? WHERE run_id = ? AND ts = ?"
            )
            for severity, model in EMBEDDING_MODELS.items()
        }
        self.read_messages = DB.session.prepare(
            f"SELECT ts, message FROM {table(SCTEvent)} WHERE run_id = ? AND severity = ?"
        )

    def pending(self, run_id: UUID, severity: str) -> list[datetime]:
        rows = DB.session.execute(self.read_rows[severity], (run_id,))
        return [row["ts"] for row in rows if not row["fingerprint"]]

    def count(self, run_id: UUID) -> None:
        for severity in EMBEDDING_MODELS:
            self.counts[severity] += len(self.pending(run_id, severity))

    def reembed(self, run_id: UUID) -> None:
        for severity in EMBEDDING_MODELS:
            pending = self.pending(run_id, severity)
            if not pending:
                continue
            messages = {row["ts"]: row["message"] for row in DB.session.execute(self.read_messages, (run_id, severity))}
            writes = []
            for ts in pending:
                if not messages.get(ts):
                    self.counts["no message"] += 1
                    continue
                try:
                    event = self.embedder.embed(messages[ts])
                except ValueError:
                    self.counts["empty text"] += 1
                    continue
                writes.append((self.write_rows[severity], (event.vector.tolist(), event.fingerprint, run_id, ts)))
            for success, outcome in execute_concurrent(
                DB.session, writes, concurrency=CONCURRENCY, raise_on_first_error=False
            ):
                if success:
                    self.counts["written"] += 1
                else:
                    LOGGER.error("Failed to write a row of run %s: %s", run_id, outcome)
                    self.counts["failed"] += 1


def part(value: str) -> tuple[int, int]:
    index, total = (int(number) for number in value.split("/"))
    if not 0 <= index < total:
        raise argparse.ArgumentTypeError(f"{value}: the part index must be from 0 to {total - 1}")
    return index, total


def runs_of_part(runs: list[UUID], index: int, total: int) -> list[UUID]:
    """The runs of one part, newest first. The id picks the part, so a run that starts
    between the start of two parts moves no other run to another part."""
    return [run_id for run_id in runs if run_id.int % total == index]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--run-id", type=UUID, default=None, help="re-embed the rows of one run only")
    parser.add_argument("--part", type=part, default=(0, 1), help="I/N: the runs whose id mod N is I")
    parser.add_argument("--count", action="store_true", help="count the rows without a fingerprint, write nothing")
    args = parser.parse_args()

    runs = [args.run_id] if args.run_id else runs_newest_first()
    runs = runs_of_part(runs, *args.part)
    counts = Counter()
    reembedder = Reembedder(counts)
    for position, run_id in enumerate(runs, start=1):
        if args.count:
            reembedder.count(run_id)
        else:
            reembedder.reembed(run_id)
        if position % 100 == 0:
            LOGGER.info("%s of %s runs: %s", position, len(runs), dict(counts))
    if args.count:
        LOGGER.info("Rows without a fingerprint in %s runs: %s", len(runs), dict(counts))
        return
    LOGGER.info("Done with %s runs: %s", len(runs), dict(counts))
    if counts["failed"]:
        LOGGER.warning("Re-run the script to retry the %s failed rows.", counts["failed"])


if __name__ == "__main__":
    main()
