"""保存活动面试状态。内存存储读写均使用副本，修改后须显式调用 write。"""

from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime
from threading import RLock
from typing import Iterator, Protocol


@dataclass
class ActiveInterview:
    id: str
    access_token: str
    turn_prompt: dict | None = None
    review_prompts: dict | None = None
    plan: dict | None = None
    source: dict | None = None
    messages: list[dict] = field(default_factory=list)
    examination: dict = field(default_factory=dict)
    protocol: list[dict] = field(default_factory=list)
    requests: dict[str, dict] = field(default_factory=dict)
    phase: str = "preparing"
    started_at: datetime | None = None
    deadline_at: datetime | None = None
    inflight: str | None = None
    error: str | None = None
    ending_reason: str | None = None
    model: str | None = None


class InterviewStateStore(Protocol):
    def transaction(self) -> Iterator[None]: ...
    def create(self, state: ActiveInterview) -> None: ...
    def read(self, session_id: str) -> ActiveInterview | None: ...
    def write(self, state: ActiveInterview) -> None: ...
    def delete(self, session_id: str) -> None: ...
    def ids(self) -> list[str]: ...


class MemoryInterviewStateStore:
    def __init__(self):
        self._lock = RLock()
        self._states: dict[str, ActiveInterview] = {}

# 用 with store.transaction() 锁住整段读改写操作，不提供异常回滚。
    @contextmanager
    def transaction(self) -> Iterator[None]:
        with self._lock:
            yield

    def create(self, state: ActiveInterview) -> None:
        with self._lock:
            if state.id in self._states:
                raise ValueError("Session already exists")
            self._states[state.id] = deepcopy(state)

    def read(self, session_id: str) -> ActiveInterview | None:
        with self._lock:
            return deepcopy(self._states.get(session_id))

    def write(self, state: ActiveInterview) -> None:
        with self._lock:
            if state.id not in self._states:
                raise KeyError(state.id)
            self._states[state.id] = deepcopy(state)

    def delete(self, session_id: str) -> None:
        with self._lock:
            self._states.pop(session_id, None)

    def ids(self) -> list[str]:
        with self._lock:
            return list(self._states)


class InterviewRecoveryBoundary(Protocol):
    """Future recovery owns validation and rebuilding; no public recovery in v1."""

    def snapshot(self, session_id: str) -> ActiveInterview | None: ...
    def can_continue(self, snapshot: ActiveInterview) -> bool: ...
    def rebuild(self, snapshot: ActiveInterview) -> None: ...
