"""Context / memory retrieval: thread history, sender history and lexical similarity (BM25)."""

from __future__ import annotations

import math
import re
from collections import Counter, defaultdict

from cos_agent.schemas import Event

_TOKEN = re.compile(r"[a-z0-9]{3,}")
_STOP = set(
    "the and for you your with this that from have are was will can our not but all any about "
    "just they them what when been would could should there here into also more than then".split()
)


def _tokens(text: str) -> list[str]:
    return [t for t in _TOKEN.findall(text.lower()) if t not in _STOP]


class ContextIndex:
    """In-memory index over the workspace. Swap for a vector store in production (see README)."""

    def __init__(self, events: list[Event] | None = None, k1: float = 1.5, b: float = 0.75) -> None:
        self.events: dict[str, Event] = {}
        self.by_thread: dict[str, list[str]] = defaultdict(list)
        self.by_actor: dict[str, list[str]] = defaultdict(list)
        self.tf: dict[str, Counter[str]] = {}
        self.df: Counter[str] = Counter()
        self.k1, self.b = k1, b
        for e in events or []:
            self.add(e)

    def add(self, e: Event) -> None:
        if e.id in self.events:
            return
        self.events[e.id] = e
        if e.thread_id:
            self.by_thread[e.thread_id].append(e.id)
        self.by_actor[e.actor.email_or_handle.lower()].append(e.id)
        tf = Counter(_tokens(f"{e.subject or ''} {e.body}"))
        self.tf[e.id] = tf
        self.df.update(tf.keys())

    def _bm25(self, q: list[str], doc_id: str) -> float:
        n = len(self.tf)
        avg = sum(sum(c.values()) for c in self.tf.values()) / max(n, 1)
        tf = self.tf[doc_id]
        dl = sum(tf.values()) or 1
        s = 0.0
        for t in set(q):
            if t not in tf:
                continue
            idf = math.log(1 + (n - self.df[t] + 0.5) / (self.df[t] + 0.5))
            s += idf * tf[t] * (self.k1 + 1) / (tf[t] + self.k1 * (1 - self.b + self.b * dl / avg))
        return s

    def retrieve(self, e: Event, k: int = 4, min_score: float = 3.0) -> list[Event]:
        """Earlier events in the same thread, then same sender, then lexically similar ones."""
        out: list[str] = []
        earlier = lambda i: self.events[i].timestamp <= e.timestamp and i != e.id  # noqa: E731
        if e.thread_id:
            out += sorted(
                (i for i in self.by_thread[e.thread_id] if earlier(i)),
                key=lambda i: self.events[i].timestamp,
                reverse=True,
            )
        out += sorted(
            (i for i in self.by_actor[e.actor.email_or_handle.lower()] if earlier(i) and i not in out),
            key=lambda i: self.events[i].timestamp,
            reverse=True,
        )[:2]
        q = _tokens(f"{e.subject or ''} {e.body}")
        scored = sorted(((self._bm25(q, i), i) for i in self.events if earlier(i) and i not in out), reverse=True)
        out += [i for s, i in scored[:k] if s >= min_score]
        return [self.events[i] for i in out[:k]]
