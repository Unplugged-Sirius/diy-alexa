"""A tiny publish/subscribe bus. The dashboard subscribes (one queue per open browser tab) and gets
live events: state changes, what was heard, each sentence as it's spoken, mic level, snapshots."""
from __future__ import annotations

import queue
import threading


class EventBus:
    def __init__(self):
        self._subs: set[queue.Queue] = set()
        self._lock = threading.Lock()

    def subscribe(self, maxsize: int = 300) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=maxsize)
        with self._lock:
            self._subs.add(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self._lock:
            self._subs.discard(q)

    @property
    def subscribers(self) -> int:
        return len(self._subs)

    def publish(self, event: str, data: dict) -> None:
        if not self._subs:
            return
        with self._lock:
            subs = list(self._subs)
        for q in subs:
            try:
                q.put_nowait((event, data))
            except queue.Full:  # a slow/stalled client: drop its oldest event rather than block us
                try:
                    q.get_nowait()
                    q.put_nowait((event, data))
                except (queue.Empty, queue.Full):
                    pass
