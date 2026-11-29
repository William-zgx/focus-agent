from __future__ import annotations

import threading

from langchain.messages import AIMessage

from focus_agent.config import Settings
from focus_agent.engine.graph_builder import build_graph
from focus_agent.eval.runner import harness

from .runner import run_case
from .schema import EvalCase


def _direct_answer_script(messages, allow_tools):  # noqa: ARG001
    return AIMessage(content="ReAct 把 reasoning 与 act 交替进行，使模型边思考边用工具。")


def test_build_graph_injects_model_factory_without_global_lock(eval_runtime_factory):
    assert not hasattr(harness, "_BUILD_LOCK")
    assert not hasattr(harness, "_model_factory_patch")

    factory_called = False

    def _custom_factory(*_args, **_kwargs):
        nonlocal factory_called
        factory_called = True
        return eval_runtime_factory(script=_direct_answer_script).model_factory()

    graph = build_graph(settings=Settings(), chat_model_factory=_custom_factory)
    assert graph is not None

    release_slow = threading.Event()

    def _blocked_script(messages, allow_tools):  # noqa: ARG001
        release_slow.wait(timeout=2.0)
        return AIMessage(content="released")

    slow_case = EvalCase.from_dict(
        {
            "id": "slow_blocked_case",
            "input": {"user_message": "slow"},
            "expected": {"answer_contains_any": ["released"]},
            "judge": {"rule": True, "llm": {"enabled": False}},
        }
    )
    fast_case = EvalCase.from_dict(
        {
            "id": "fast_unblocked_case",
            "input": {"user_message": "fast"},
            "expected": {"answer_contains_any": ["reasoning"]},
            "judge": {"rule": True, "llm": {"enabled": False}},
        }
    )

    try:
        timed_out = run_case(
            slow_case,
            runtime=eval_runtime_factory(script=_blocked_script),
            timeout_s=0.05,
        )
        assert not timed_out.passed
        assert "timed out" in (timed_out.error or "")

        fast_result = run_case(
            fast_case,
            runtime=eval_runtime_factory(script=_direct_answer_script),
            timeout_s=5.0,
        )
        assert fast_result.passed
    finally:
        release_slow.set()
