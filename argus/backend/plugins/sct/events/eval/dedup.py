"""Duplicate folding for the eval, with the rule of the production processor.

The harness's default collection dedups by exact message string, but production
(the SCT event processor) folds an event into an earlier one when ``is_duplicate`` holds:
one fingerprint of the class, the subtype and the frames, and a cosine distance below 0.05.
This module runs that same rule, through the shared ``EventEmbedder``, over a collected
set, so the eval measures the canonical set production would summarize.

Collapsed events are merged into the canonical's ``repeats`` count (as production folds
duplicates under the canonical), and only canonicals are returned.
"""

from __future__ import annotations

import logging

from argus.backend.plugins.sct.events.embedding import EventEmbedder, is_duplicate

from .events_source import EventSample

LOGGER = logging.getLogger(__name__)

def deduplicate_by_similarity(events: list[EventSample]) -> list[EventSample]:
    """Collapse duplicates into their first-seen canonical, with the rule of the processor.
    Returns only the canonicals, each with absorbed duplicates added to its ``repeats``."""
    if len(events) < 2:
        return events

    embedded = EventEmbedder().embed_many([e.message for e in events])

    canonicals: list[int] = []  # indices of kept events
    collapsed = 0
    for i, event in enumerate(embedded):
        match = next((c for c in canonicals if is_duplicate(event, embedded[c])), None)
        if match is None:
            canonicals.append(i)
        else:
            events[match].repeats += 1 + events[i].repeats
            collapsed += 1

    LOGGER.info(
        "Duplicate folding: %d events -> %d canonical (collapsed %d duplicates)",
        len(events),
        len(canonicals),
        collapsed,
    )
    return [events[c] for c in canonicals]
