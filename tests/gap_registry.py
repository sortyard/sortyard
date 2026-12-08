"""An in-memory `GapRegistry` (sortyard.kernel.preflight): the reference the Postgres registry is
held to (`tests/test_kernel_store.py`), and the registry of the tests that need no database.

It was in `sortyard.kernel.preflight` until SY-V3-ESCALATION-FREES-SLOT: nothing the kernel runs
uses it (the kernel service runs `sortyard.kernel.store.PgGapRegistry`), so it lives with the tests.
"""

from __future__ import annotations

import threading
from collections.abc import Collection
from dataclasses import replace

from sortyard.kernel.preflight import GapItem


class InMemoryGapRegistry:
    """`GapRegistry` in one process's memory, safe to call from many threads.

    It does not outlive the process. After a restart no gap item is known, and an unknown gap
    item counts as closed: items waiting on one return to preflight when their wait is next
    dispatched, which is at the latest when its limit passes.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._gaps: dict[str, GapItem] = {}
        self._open: dict[tuple[str, str, str], str] = {}
        self._waits: dict[tuple[str, str], list[str]] = {}

    def open_or_link(
        self, *, tenant: str, lane: str, need: str, resolver: str, output: str, item: str
    ) -> GapItem:
        key = (tenant, lane, need)
        with self._lock:
            gap_id = self._open.get(key)
            if gap_id is None:
                gap_id = f"gap-{len(self._gaps) + 1}"
                gap = GapItem(gap_id, tenant, lane, need, resolver, output, (item,))
                self._open[key] = gap_id
            else:
                gap = self._gaps[gap_id]
                if item not in gap.items:
                    gap = replace(gap, items=(*gap.items, item))
            self._gaps[gap_id] = gap
            waits = self._waits.setdefault((tenant, item), [])
            if gap_id not in waits:
                waits.append(gap_id)
            return gap

    def get(self, gap_id: str) -> GapItem:
        with self._lock:
            return self._gaps[gap_id]

    def note(self, gap_id: str, text: str) -> GapItem:
        with self._lock:
            gap = self._gaps[gap_id]
            if gap.open and text not in gap.output:
                gap = replace(gap, output=f"{gap.output}\n{text}" if gap.output else text)
                self._gaps[gap_id] = gap
            return gap

    def close(self, gap_id: str) -> GapItem:
        with self._lock:
            gap = self._gaps[gap_id]
            if gap.open:
                gap = replace(gap, open=False)
                self._gaps[gap_id] = gap
                del self._open[(gap.tenant, gap.lane, gap.need)]
            return gap

    def for_item(self, tenant: str, item: str) -> tuple[GapItem, ...]:
        with self._lock:
            return tuple(self._gaps[gap_id] for gap_id in self._waits.get((tenant, item), ()))

    def settle(self, tenant: str, item: str, keep: Collection[str] = ()) -> None:
        with self._lock:
            waits = self._waits.pop((tenant, item), [])
            for gap_id in waits:
                gap = self._gaps[gap_id]
                if gap_id not in keep and gap.open:
                    left = tuple(linked for linked in gap.items if linked != item)
                    self._gaps[gap_id] = replace(gap, items=left)
            kept = [gap_id for gap_id in waits if gap_id in keep]
            if kept:
                self._waits[(tenant, item)] = kept

    def all(self) -> tuple[GapItem, ...]:
        """Every gap item, open and closed, in the order they were opened."""
        with self._lock:
            return tuple(self._gaps.values())
