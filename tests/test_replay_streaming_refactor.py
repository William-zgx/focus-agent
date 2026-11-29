import asyncio
from pathlib import Path
from types import SimpleNamespace

from focus_agent.api.routers.harness_runs import replay_streaming
from focus_agent.api.routers.harness_runs import replay_streaming_lifecycle as lifecycle
from focus_agent.api.routers.harness_runs.replay_finalization import _HarnessRunFinalizer
from focus_agent.harness.runtime import RunStatus


def test_replay_streaming_stays_within_line_budget():
    streaming_path = Path(replay_streaming.__file__)

    assert len(streaming_path.read_text(encoding="utf-8").splitlines()) <= 700


def test_lifecycle_helpers_report_failures():
    class _Manager:
        def __init__(self):
            self.record = SimpleNamespace(abort_event=asyncio.Event())
            self.statuses = []

        def get(self, run_id):
            assert run_id == "run-1"
            return self.record

        async def set_status(self, run_id, status, **kwargs):
            self.statuses.append((run_id, status, kwargs))

    async def scenario():
        manager = _Manager()
        runtime = SimpleNamespace(run_manager=manager)
        published = []
        recorded = []

        async def publish(event_name, **data):
            published.append((event_name, data))

        finalizer = _HarnessRunFinalizer(
            runtime=runtime,
            chat=SimpleNamespace(
                _response_payload=lambda **kwargs: {"thread_id": "thread-1"},
                _safe_get_values=lambda thread_id: {"task_outcome": {"status": "failed"}},
                _safe_get_interrupts=lambda thread_id: [],
            ),
            run_id="run-1",
            thread_id="thread-1",
            user_id="user-1",
            kind="chat.turn",
            context=SimpleNamespace(root_thread_id="root-1"),
            branch_meta={"branch": "main"},
            trace_correlation=None,
            payload={"messages": []},
            initial_message_count=0,
            initial_llm_calls=0,
            started_at=0,
            record_harness_turn=lambda **kwargs: recorded.append(kwargs),
        )
        interrupted = await lifecycle._handle_stream_exception(
            finalizer=finalizer,
            publish=publish,
            exc=RuntimeError("stream failed"),
        )

        assert interrupted is False
        assert manager.statuses == [
            ("run-1", RunStatus.ERROR, {"error": "stream failed"}),
        ]
        assert recorded[0]["status"] == "failed"
        assert recorded[0]["error"] == "stream failed"
        assert published == [
            (
                "run.failed",
                {
                    "error": "RuntimeError",
                    "message": "stream failed",
                    "thread_state": {"thread_id": "thread-1"},
                    "task_outcome": {"status": "failed"},
                },
            )
        ]

    asyncio.run(scenario())


def test_lifecycle_helpers_mark_timeout_runs_with_timeout_status():
    class _Manager:
        def __init__(self):
            self.record = SimpleNamespace(abort_event=asyncio.Event())
            self.statuses = []

        def get(self, run_id):
            assert run_id == "run-timeout"
            return self.record

        async def set_status(self, run_id, status, **kwargs):
            self.statuses.append((run_id, status, kwargs))

    async def scenario():
        manager = _Manager()
        published = []
        recorded = []

        async def publish(event_name, **data):
            published.append((event_name, data))

        finalizer = _HarnessRunFinalizer(
            runtime=SimpleNamespace(run_manager=manager),
            chat=SimpleNamespace(
                _response_payload=lambda **kwargs: {"thread_id": "thread-timeout"},
                _safe_get_values=lambda thread_id: {},
                _safe_get_interrupts=lambda thread_id: [],
            ),
            run_id="run-timeout",
            thread_id="thread-timeout",
            user_id="user-1",
            kind="chat.turn",
            context=SimpleNamespace(root_thread_id="root-timeout"),
            branch_meta={"branch": "main"},
            trace_correlation=None,
            payload={"messages": []},
            initial_message_count=0,
            initial_llm_calls=0,
            started_at=0,
            record_harness_turn=lambda **kwargs: recorded.append(kwargs),
        )
        interrupted = await lifecycle._handle_stream_exception(
            finalizer=finalizer,
            publish=publish,
            exc=TimeoutError("Graph stream was idle for 45 seconds."),
        )

        assert interrupted is False
        assert manager.statuses == [
            (
                "run-timeout",
                RunStatus.TIMEOUT,
                {"error": "Graph stream was idle for 45 seconds."},
            )
        ]
        assert recorded[0]["status"] == "timeout"
        assert published[0][0] == "run.failed"
        assert published[0][1]["error"] == "TimeoutError"

    asyncio.run(scenario())
