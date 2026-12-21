"""Langfuse ↔ Neon 單一 ID 對應與完整 LLM 呼叫寫入 Neon 的回歸測試 (0ms 離線 Mock)。

背景 (docs/plans/2026-12-21-langfuse-neon-trace-linking-plan.md)：
- 過去 Neon run_id 與 Langfuse trace id 各自產生，兩邊只能用 chat_id + 時間猜。
- 共用的 TelegramBotHandler 讓並發請求共用同一個 AgentTraceLogger，run_id 會互相覆寫。
- 完整 LLM prompt 只存在 Langfuse；改為存入 Neon agent_llm_calls，Langfuse 只留摘要。
"""

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from langfuse import Langfuse
from src.agent.trace import AgentTraceLogger, finalize_current_run, get_current_trace_logger
from src.config import Settings
from src.services.telemetry import TelemetryManager, trace_id_for_run


def _mock_repo() -> MagicMock:
    repo = MagicMock()
    repo.create_agent_run = AsyncMock(side_effect=lambda chat_id, user_query: uuid4())
    repo.record_agent_step = AsyncMock()
    repo.update_agent_run = AsyncMock()
    repo.record_llm_calls = AsyncMock()
    return repo


def test_trace_id_for_run_matches_langfuse_seeded_trace_id():
    """trace id 演算法必須與 Langfuse.create_trace_id(seed=run_id) 一致，triage-agent 也依此反查。"""
    run_id = uuid4()
    assert trace_id_for_run(run_id) == Langfuse.create_trace_id(seed=str(run_id))
    assert trace_id_for_run(str(run_id)) == trace_id_for_run(run_id)
    assert trace_id_for_run(None) is None


def test_start_trace_with_run_id_sets_trace_context_and_metadata():
    """帶 run_id 時 trace id 由 run_id 推導，並把 run_id 寫入 trace metadata 與 propagate 屬性。"""
    custom_settings = Settings(ENVIRONMENT="production", LANGFUSE_PUBLIC_KEY="pk", LANGFUSE_SECRET_KEY="sk")
    mock_client = MagicMock()
    mgr = TelemetryManager()
    mgr._client = mock_client
    mgr._initialized = True
    run_id = uuid4()

    with (
        patch("src.services.telemetry.settings", custom_settings),
        patch("langfuse.propagate_attributes") as mock_propagate,
    ):
        trace = mgr.start_trace(name="handle-user-request", input_data={"message": "x"}, run_id=run_id)
        mock_client.start_observation.assert_called_once_with(
            name="handle-user-request",
            as_type="chain",
            input={"message": "x"},
            metadata={"run_id": str(run_id)},
            trace_context={"trace_id": trace_id_for_run(run_id)},
        )
        assert mock_propagate.call_args.kwargs["metadata"] == {"run_id": str(run_id)}
        mgr.end_trace(trace)


def test_end_trace_marks_error_and_ends_open_span():
    """Pipeline 例外時：開著的 span 以 ERROR 結束，trace 標記 ERROR，讓 only_errors 查得到非 LLM 失敗。"""
    custom_settings = Settings(ENVIRONMENT="production", LANGFUSE_PUBLIC_KEY="pk", LANGFUSE_SECRET_KEY="sk")
    mock_client = MagicMock()
    mock_trace = MagicMock()
    mock_span = MagicMock()
    mock_client.start_observation.return_value = mock_trace
    mock_trace.start_observation.return_value = mock_span
    mgr = TelemetryManager()
    mgr._client = mock_client
    mgr._initialized = True

    with patch("src.services.telemetry.settings", custom_settings), patch("langfuse.propagate_attributes"):
        trace = mgr.start_trace(name="handle-user-request", run_id=uuid4())
        mgr.start_span("search-places")
        mgr.end_open_span(level="ERROR", status_message="ValueError: boom")
        mgr.end_trace(trace, output_data="抱歉", level="ERROR", status_message="ValueError: boom")

    mock_span.update.assert_called_once_with(status_message="ValueError: boom", level="ERROR")
    mock_trace.update.assert_called_once_with(
        output={"length": 2, "preview": "抱歉"}, level="ERROR", status_message="ValueError: boom"
    )
    # 結束後再呼叫保底收尾不會重複結束
    mgr.end_current_trace()
    mock_trace.end.assert_called_once()


@pytest.mark.asyncio
async def test_concurrent_runs_on_shared_logger_keep_their_own_run_id():
    """共用同一個 AgentTraceLogger 的兩個並發請求，各自的步驟與 LLM 呼叫必須寫到自己的 run_id。"""
    repo = _mock_repo()
    shared_logger = AgentTraceLogger(trace_repo=repo)
    gate = asyncio.Event()

    async def one_request(name: str) -> Any:
        run_id = await shared_logger.start_run(chat_id=1, user_query=name)
        await gate.wait()
        await shared_logger.log_step(action_type="state_1_intent", tool_name=name)
        shared_logger.buffer_llm_call(model="m", prompt=[{"role": "user", "content": name}], completion=name)
        await shared_logger.finish_run(status="completed")
        await finalize_current_run()
        return run_id

    task_a = asyncio.create_task(one_request("a"))
    task_b = asyncio.create_task(one_request("b"))
    await asyncio.sleep(0)
    gate.set()
    run_a, run_b = await asyncio.gather(task_a, task_b)

    steps = {c.kwargs["tool_name"]: c.kwargs for c in repo.record_agent_step.await_args_list}
    assert steps["a"]["run_id"] == run_a and steps["a"]["step_number"] == 1
    assert steps["b"]["run_id"] == run_b and steps["b"]["step_number"] == 1
    calls = {c.kwargs["run_id"]: c.kwargs["calls"] for c in repo.record_llm_calls.await_args_list}
    assert calls[run_a][0]["completion"] == "a"
    assert calls[run_b][0]["completion"] == "b"


@pytest.mark.asyncio
async def test_finish_run_writes_buffered_llm_calls_once_and_finalize_clears_context():
    """LLM 呼叫先緩衝 (不佔用 LLM 逾時預算)，finish_run 一次寫入；finish 為冪等，收尾後 context 清空。"""
    repo = _mock_repo()
    trace_logger = AgentTraceLogger(trace_repo=repo)
    run_id = await trace_logger.start_run(chat_id=1, user_query="q")
    assert get_current_trace_logger() is trace_logger

    trace_logger.buffer_llm_call(model="m1", prompt=[{"role": "user", "content": "q"}], completion="c1")
    trace_logger.buffer_llm_call(model="m2", prompt=[], completion=None, status="error", error_message="429")
    await trace_logger.finish_run(status="completed")
    await trace_logger.finish_run(status="failed")

    repo.update_agent_run.assert_awaited_once()
    repo.record_llm_calls.assert_awaited_once()
    calls = repo.record_llm_calls.await_args.kwargs["calls"]
    assert [c["call_index"] for c in calls] == [1, 2]
    assert calls[1]["status"] == "error"
    assert repo.record_llm_calls.await_args.kwargs["run_id"] == run_id

    await finalize_current_run()
    assert get_current_trace_logger() is None
    assert trace_logger.run_id is None


@pytest.mark.asyncio
async def test_finalize_finishes_run_left_open_by_early_return():
    """Pipeline 提前 return 未呼叫 finish_run 時 (例如無座標)，finally 保底以 completed 結束 run。"""
    repo = _mock_repo()
    trace_logger = AgentTraceLogger(trace_repo=repo)
    await trace_logger.start_run(chat_id=1, user_query="q")
    await finalize_current_run()
    repo.update_agent_run.assert_awaited_once()
    assert repo.update_agent_run.await_args.kwargs["status"] == "completed"


@pytest.mark.asyncio
async def test_llm_client_buffers_full_prompt_and_cancelled_calls_for_current_run():
    """LLMClient 成功與被 asyncio.wait_for 取消的呼叫都要記到目前 run (CancelledError 不屬於 Exception)。"""
    from src.agent.llm_client import LLMClient

    repo = _mock_repo()
    trace_logger = AgentTraceLogger(trace_repo=repo)
    await trace_logger.start_run(chat_id=1, user_query="q")
    llm = LLMClient()

    ok_resp = MagicMock()
    ok_resp.status_code = 200
    ok_resp.json.return_value = {
        "choices": [{"message": {"content": "完整回覆"}}],
        "usage": {"prompt_tokens": 12, "completion_tokens": 5, "total_tokens": 17},
    }
    messages = [{"role": "system", "content": "很長的系統提示"}, {"role": "user", "content": "新宿 拉麵"}]
    with patch("httpx.AsyncClient.post", return_value=ok_resp):
        await llm._call_openai_compatible_api(url="http://mock-llm", api_key="k", model="m", messages=messages)

    async def slow_post(*args: Any, **kwargs: Any) -> Any:
        await asyncio.sleep(10)

    with patch("httpx.AsyncClient.post", side_effect=slow_post), pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(
            llm._call_openai_compatible_api(url="http://mock-llm", api_key="k", model="m", messages=messages),
            timeout=0.01,
        )

    await trace_logger.finish_run(status="completed")
    await finalize_current_run()
    calls = repo.record_llm_calls.await_args.kwargs["calls"]
    assert calls[0]["prompt"] == messages
    assert calls[0]["completion"] == "完整回覆"
    assert calls[0]["total_tokens"] == 17
    assert calls[1]["status"] == "cancelled"


@pytest.mark.asyncio
async def test_pipeline_exception_writes_error_step_and_marks_langfuse_trace_error():
    """Pipeline 例外：Neon 寫入 pipeline_error 步驟 (含 error_message)，Langfuse trace 標記 ERROR。"""
    from src.agent.pipeline import FoodRecommendationFSM

    repo = _mock_repo()
    fsm = FoodRecommendationFSM(
        llm_client=MagicMock(),
        places_client=MagicMock(),
        tabelog_scraper=MagicMock(),
        entity_resolver=MagicMock(),
        session_repo=MagicMock(),
        trace_logger=AgentTraceLogger(trace_repo=repo),
    )

    with (
        patch.object(fsm, "execute_state_1_intent", AsyncMock(side_effect=ValueError("boom"))),
        patch("src.agent.pipeline.telemetry") as mock_telemetry,
    ):
        reply = await fsm.run_pipeline(chat_id=1, user_message="新宿 拉麵")

    assert "boom" in reply
    error_step = repo.record_agent_step.await_args.kwargs
    assert error_step["action_type"] == "pipeline_error"
    assert error_step["tool_name"] == "run_pipeline"
    assert error_step["error_message"] == "ValueError: boom"
    assert repo.update_agent_run.await_args.kwargs["status"] == "failed"
    repo.update_agent_run.assert_awaited_once()
    end_trace_kwargs = mock_telemetry.end_trace.call_args.kwargs
    assert end_trace_kwargs["level"] == "ERROR"
    # Langfuse trace 以同一個 Neon run_id 建立
    assert mock_telemetry.start_trace.call_args.kwargs["run_id"] == error_step["run_id"]
    assert get_current_trace_logger() is None
