from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field


def _completed_event() -> asyncio.Event:
    event = asyncio.Event()
    event.set()
    return event


class RunStatus(StrEnum):
    """Lifecycle status for a harness run."""

    PENDING = "pending"
    RUNNING = "running"
    SUCCESS = "success"
    ERROR = "error"
    TIMEOUT = "timeout"
    INTERRUPTED = "interrupted"
    RECONCILIATION_REQUIRED = "reconciliation_required"


REPLAYABLE_RUN_STATUSES = frozenset({RunStatus.PENDING, RunStatus.RUNNING})
EXECUTION_TERMINAL_RUN_STATUSES = frozenset(
    {
        RunStatus.SUCCESS,
        RunStatus.ERROR,
        RunStatus.TIMEOUT,
        RunStatus.INTERRUPTED,
    }
)
STREAM_TERMINAL_RUN_STATUSES = EXECUTION_TERMINAL_RUN_STATUSES | {RunStatus.RECONCILIATION_REQUIRED}


def _coerce_run_status(value: RunStatus | str) -> RunStatus:
    return value if isinstance(value, RunStatus) else RunStatus(value)


def is_replay_safe_run_status(value: RunStatus | str | None) -> bool:
    """Return whether the status permits replay; external outcomes are gated separately."""
    try:
        return _coerce_run_status(value) in REPLAYABLE_RUN_STATUSES
    except (TypeError, ValueError):
        return False


def is_execution_terminal_run_status(value: RunStatus | str | None) -> bool:
    try:
        return _coerce_run_status(value) in EXECUTION_TERMINAL_RUN_STATUSES
    except (TypeError, ValueError):
        return False


def is_stream_terminal_run_status(value: RunStatus | str | None) -> bool:
    try:
        return _coerce_run_status(value) in STREAM_TERMINAL_RUN_STATUSES
    except (TypeError, ValueError):
        return False


class DisconnectMode(StrEnum):
    """Behavior when a stream consumer disconnects."""

    CANCEL = "cancel"
    CONTINUE = "continue"
    ROLLBACK = "rollback"


class MultitaskStrategy(StrEnum):
    """Concurrency policy for creating runs on a thread."""

    REJECT = "reject"
    INTERRUPT = "interrupt"
    ROLLBACK = "rollback"
    ENQUEUE = "enqueue"


def _coerce_disconnect_mode(value: DisconnectMode | str) -> DisconnectMode:
    return value if isinstance(value, DisconnectMode) else DisconnectMode(value)


def _coerce_multitask_strategy(value: MultitaskStrategy | str) -> MultitaskStrategy:
    return value if isinstance(value, MultitaskStrategy) else MultitaskStrategy(value)


RunCancelAction = Literal["interrupt", "rollback"]
RollbackHandler = Callable[["RunRecord"], Awaitable[Any]]
RunLifecyclePublisher = Callable[["RunRecord", str, dict[str, Any]], Awaitable[None]]


class RunRequest(BaseModel):
    """Portable request payload for creating a harness run."""

    model_config = ConfigDict(extra="forbid")

    assistant_id: str | None = None
    input: dict[str, Any] | None = None
    command: dict[str, Any] | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    config: dict[str, Any] = Field(default_factory=dict)
    context: dict[str, Any] = Field(default_factory=dict)
    checkpoint_id: str | None = None
    checkpoint: dict[str, Any] | None = None
    interrupt_before: list[str] | Literal["*"] | None = None
    interrupt_after: list[str] | Literal["*"] | None = None
    stream_mode: list[str] | str | None = None
    stream_subgraphs: bool = False
    on_disconnect: DisconnectMode = DisconnectMode.CANCEL
    on_completion: Literal["delete", "keep"] = "keep"
    multitask_strategy: MultitaskStrategy = MultitaskStrategy.REJECT
    after_seconds: float | None = Field(default=None, ge=0.0)
    user_id: str | None = None

    def run_kwargs(self) -> dict[str, Any]:
        return {
            "input": self.input,
            "command": self.command,
            "config": self.config,
            "context": self.context,
            "checkpoint_id": self.checkpoint_id,
            "checkpoint": self.checkpoint,
            "interrupt_before": self.interrupt_before,
            "interrupt_after": self.interrupt_after,
            "stream_mode": self.stream_mode,
            "stream_subgraphs": self.stream_subgraphs,
            "on_completion": self.on_completion,
        }


class RunStore(Protocol):
    async def put(
        self,
        run_id: str,
        *,
        thread_id: str,
        assistant_id: str | None = None,
        user_id: str | None = None,
        status: str = "pending",
        on_disconnect: str = "cancel",
        multitask_strategy: str = "reject",
        metadata: dict[str, Any] | None = None,
        kwargs: dict[str, Any] | None = None,
        error: str | None = None,
        created_at: str | None = None,
    ) -> None:
        """Persist a newly created run record."""

    async def update_status(
        self,
        run_id: str,
        status: str,
        *,
        error: str | None = None,
    ) -> None:
        """Persist a run status transition."""

    async def update_run_completion(self, run_id: str, **kwargs: Any) -> None:
        """Persist completion metadata such as token usage."""


@dataclass(slots=True)
class RunRecord:
    """Mutable in-process record for a single harness run."""

    run_id: str
    thread_id: str
    assistant_id: str | None
    status: RunStatus
    on_disconnect: DisconnectMode
    multitask_strategy: MultitaskStrategy = MultitaskStrategy.REJECT
    metadata: dict[str, Any] = field(default_factory=dict)
    kwargs: dict[str, Any] = field(default_factory=dict)
    user_id: str | None = None
    rollback_target: Any | None = field(default=None, repr=False)
    created_at: str = ""
    updated_at: str = ""
    task: asyncio.Task[Any] | None = field(default=None, repr=False)
    heartbeat_task: asyncio.Task[None] | None = field(default=None, repr=False)
    abort_event: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    abort_action: RunCancelAction = "interrupt"
    rollback_ready: asyncio.Event = field(default_factory=_completed_event, repr=False)
    rollback_completed: asyncio.Event = field(default_factory=_completed_event, repr=False)
    error: str | None = None
    rollback_result: dict[str, Any] | None = None

    @property
    def inflight(self) -> bool:
        return self.status in REPLAYABLE_RUN_STATUSES

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "thread_id": self.thread_id,
            "assistant_id": self.assistant_id,
            "status": self.status.value,
            "on_disconnect": self.on_disconnect.value,
            "multitask_strategy": self.multitask_strategy.value,
            "metadata": dict(self.metadata),
            "kwargs": dict(self.kwargs),
            "user_id": self.user_id,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "error": self.error,
            "rollback_result": self.rollback_result,
        }


class RunConflictError(Exception):
    """Raised when a thread already has an active run and strategy is reject."""


class UnsupportedStrategyError(Exception):
    """Raised when a multitask strategy is known but not implemented."""


__all__ = [
    "EXECUTION_TERMINAL_RUN_STATUSES",
    "REPLAYABLE_RUN_STATUSES",
    "STREAM_TERMINAL_RUN_STATUSES",
    "DisconnectMode",
    "MultitaskStrategy",
    "RollbackHandler",
    "RunCancelAction",
    "RunConflictError",
    "RunLifecyclePublisher",
    "RunRecord",
    "RunRequest",
    "RunStatus",
    "RunStore",
    "UnsupportedStrategyError",
    "is_execution_terminal_run_status",
    "is_replay_safe_run_status",
    "is_stream_terminal_run_status",
]
