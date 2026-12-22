from unittest.mock import MagicMock, patch

import pytest
from src.config import Settings
from src.services.telemetry import NoOpSpan, TelemetryManager


def test_telemetry_disabled_in_test_environment():
    """驗證在 test 環境下，即使配置了 Key，is_langfuse_enabled() 依然為 False (0ms 離線保護)"""
    custom_settings = Settings(
        ENVIRONMENT="test",
        LANGFUSE_PUBLIC_KEY="pk-lf-test",
        LANGFUSE_SECRET_KEY="sk-lf-test",
    )
    assert custom_settings.is_langfuse_enabled() is False

    mgr = TelemetryManager()
    with patch("src.services.telemetry.settings", custom_settings):
        trace = mgr.start_trace(name="handle-user-request")
        assert isinstance(trace, NoOpSpan)

        span = mgr.start_span("classify-intent")
        assert isinstance(span, NoOpSpan)

        # 鏈式與 Context Manager 均安全執行
        with span:
            span.update(key="val")
            span.end()

        # 生成記錄不拋錯
        gen = mgr.start_generation(name="llm-call", model="test-model", prompt="hello")
        assert isinstance(gen, NoOpSpan)
        mgr.finish_generation(gen, completion="world")
        mgr.end_trace(trace)


def test_telemetry_enabled_mock_client():
    """驗證在配置完備且非 test 環境下，TelemetryManager 正確轉發 Trace, Span 與 Generation。

    子節點必須由 trace / span 物件的 start_observation 建立：Langfuse 5.x 的 client.start_observation
    不會把回傳物件設成 current context，直接用 client 建立的 span / generation 會各自成為獨立 trace。
    Langfuse 只收摘要 (長度 + 預覽)，完整內容以 Neon 為準。
    """
    custom_settings = Settings(
        ENVIRONMENT="production",
        LANGFUSE_PUBLIC_KEY="pk-lf-prod",
        LANGFUSE_SECRET_KEY="sk-lf-prod",
        LANGFUSE_HOST="https://cloud.langfuse.com",
    )
    assert custom_settings.is_langfuse_enabled() is True

    mock_client = MagicMock()
    mock_trace = MagicMock()
    mock_span = MagicMock()
    mock_gen = MagicMock()
    mock_client.start_observation.return_value = mock_trace
    mock_trace.start_observation.return_value = mock_span
    mock_span.start_observation.return_value = mock_gen

    mgr = TelemetryManager()
    mgr._client = mock_client
    mgr._initialized = True

    with (
        patch("src.services.telemetry.settings", custom_settings),
        patch("langfuse.propagate_attributes") as mock_propagate,
    ):
        mock_ctx = MagicMock()
        mock_propagate.return_value = mock_ctx

        # 1. Start Trace (無 run_id：不指定 trace_context)
        trace = mgr.start_trace(
            name="handle-user-request",
            session_id="12345",
            user_id="12345",
            input_data={"message": "東京拉麵"},
        )
        assert trace == mock_trace
        mock_propagate.assert_called_once_with(
            session_id="12345",
            user_id="12345",
            tags=["fsm", "production"],
            environment="production",
            metadata={},
        )
        mock_client.start_observation.assert_called_once_with(
            name="handle-user-request",
            as_type="chain",
            input={"message": "東京拉麵"},
            metadata={},
        )

        # 2. Start Span：掛在 trace 底下
        span = mgr.start_span("classify-intent", input_data={"query": "東京拉麵"})
        assert span == mock_span
        mock_trace.start_observation.assert_called_once_with(
            name="classify-intent",
            as_type="span",
            input={"query": "東京拉麵"},
            metadata={},
        )

        # 3. Generation：呼叫前建立並掛在目前 span 底下，結束時補上摘要與 usage (prompt / completion 只送摘要)
        gen = mgr.start_generation(
            name="llm-call:gemini",
            model="gemini-2.5-flash",
            prompt=[{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}],
        )
        mgr.finish_generation(
            gen,
            completion='{"intent": "search"}',
            usage={"input": 10, "output": 20, "total": 30},
            latency_ms=150.5,
        )
        mock_span.start_observation.assert_called_once_with(
            name="llm-call:gemini",
            as_type="generation",
            model="gemini-2.5-flash",
            input={"message_count": 2, "total_chars": 5, "last_user_preview": "hi"},
            model_parameters={},
        )
        mock_gen.update.assert_called_once_with(
            output={"length": 20, "preview": '{"intent": "search"}'},
            usage_details={"input": 10, "output": 20, "total": 30},
            level="DEFAULT",
            status_message=None,
            metadata={"latency_ms": 150.5},
        )
        mock_gen.end.assert_called_once()
        # 沒有任何子節點經由 client 直接建立
        assert mock_client.start_observation.call_count == 1

        # 4. End Span & End Trace (短 dict 原樣保留，字串摘要化)
        mgr.end_span(span, output_data={"status": "ok"})
        mock_span.update.assert_called_once_with(output={"status": "ok"})
        mock_span.end.assert_called_once()

        mgr.end_trace(trace, output_data="最終卡片")
        mock_trace.update.assert_called_once_with(output={"length": 4, "preview": "最終卡片"})
        mock_trace.end.assert_called_once()
        mock_ctx.__exit__.assert_called_once()


def test_telemetry_fail_open_resilience():
    """驗證當 Langfuse SDK 內部拋出網路拋錯或逾時時，TelemetryManager 完全靜默隔離 (Fail-Open)"""
    custom_settings = Settings(
        ENVIRONMENT="production",
        LANGFUSE_PUBLIC_KEY="pk-lf-prod",
        LANGFUSE_SECRET_KEY="sk-lf-prod",
    )
    mock_client = MagicMock()
    mock_client.start_observation.side_effect = RuntimeError("Network timeout to Langfuse Cloud")

    mgr = TelemetryManager()
    mgr._client = mock_client
    mgr._initialized = True

    with patch("src.services.telemetry.settings", custom_settings):
        # start_trace 出錯時降級為 NoOpSpan，不拋出任何例外
        trace = mgr.start_trace(name="handle-user-request")
        assert isinstance(trace, NoOpSpan)

        # 續發 span 依然安全
        span = mgr.start_span("classify-intent")
        assert isinstance(span, NoOpSpan)

        # 結束也安全
        mgr.end_span(span)
        mgr.end_trace(trace)


@pytest.mark.asyncio
async def test_llm_client_records_generation_with_telemetry():
    """驗證 LLMClient._call_openai_compatible_api 在 HTTP 呼叫前開始 generation、成功後以 usage 收尾一次。"""
    from src.agent.llm_client import LLMClient
    from src.services.telemetry import telemetry

    llm = LLMClient()
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {
        "choices": [{"message": {"content": "ok"}}],
        "usage": {"prompt_tokens": 12, "completion_tokens": 5, "total_tokens": 17},
    }
    events: list[str] = []
    handle = object()

    def fake_start(**kwargs):
        events.append("start_generation")
        return handle

    async def fake_post(*args, **kwargs):
        events.append("http_post")
        return mock_resp

    with (
        patch("httpx.AsyncClient.post", side_effect=fake_post),
        patch.object(telemetry, "start_generation", side_effect=fake_start) as mock_start,
        patch.object(telemetry, "finish_generation") as mock_finish,
    ):
        msg, tokens = await llm._call_openai_compatible_api(
            url="http://mock-llm",
            api_key="test-key",
            model="mock-model",
            messages=[{"role": "user", "content": "test"}],
        )
        assert msg["content"] == "ok"
        assert tokens == 17
        assert events == ["start_generation", "http_post"]
        start_kwargs = mock_start.call_args.kwargs
        assert start_kwargs["name"] == "llm-call:mock-model"
        assert start_kwargs["model"] == "mock-model"
        mock_finish.assert_called_once()
        assert mock_finish.call_args.args[0] is handle
        finish_kwargs = mock_finish.call_args.kwargs
        assert finish_kwargs["usage"] == {"input": 12, "output": 5, "total": 17}
        assert finish_kwargs["completion"] == "ok"


@pytest.mark.asyncio
async def test_llm_client_generation_spans_real_call_duration_on_error():
    """Regression: generation 的開始時間必須早於 LLM 呼叫，失敗時以 ERROR 收尾且只收尾一次。

    根因：原本在 LLM 呼叫結束後才以 record_generation (已移除) 建立並立刻結束 generation，Langfuse 的開始與結束
    時間幾乎相同。真實案例：run 85c50892-b445-4b7f-8b6b-3b2a3a2b22e0 中 Gemini 503 那次實際卡了 8.9 秒，
    Langfuse span 卻只有約 1.0ms，排查時會誤判 LLM 很快。防禦：呼叫前 start_generation，結束時 finish_generation。
    """
    from src.agent.llm_client import LLMClient
    from src.services.telemetry import telemetry

    llm = LLMClient()
    events: list[str] = []
    handle = object()

    def fake_start(**kwargs):
        events.append("start_generation")
        return handle

    async def failing_post(*args, **kwargs):
        events.append("http_post")
        raise RuntimeError("upstream 503")

    with (
        patch("httpx.AsyncClient.post", side_effect=failing_post),
        patch.object(telemetry, "start_generation", side_effect=fake_start),
        patch.object(telemetry, "finish_generation") as mock_finish,
    ):
        with pytest.raises(RuntimeError):
            await llm._call_openai_compatible_api(
                url="http://mock-llm",
                api_key="test-key",
                model="mock-model",
                messages=[{"role": "user", "content": "test"}],
            )
    assert events == ["start_generation", "http_post"]
    mock_finish.assert_called_once()
    assert mock_finish.call_args.args[0] is handle
    assert mock_finish.call_args.kwargs["level"] == "ERROR"
    assert mock_finish.call_args.kwargs["status_message"] == "upstream 503"


def test_start_and_finish_generation_under_current_span():
    """start_generation 只帶 prompt 摘要建立 generation；finish_generation 補輸出摘要與 usage 後結束一次。"""
    custom_settings = Settings(
        ENVIRONMENT="production",
        LANGFUSE_PUBLIC_KEY="pk-lf-prod",
        LANGFUSE_SECRET_KEY="sk-lf-prod",
    )
    mock_client = MagicMock()
    mock_trace = MagicMock()
    mock_span = MagicMock()
    mock_gen = MagicMock()
    mock_client.start_observation.return_value = mock_trace
    mock_trace.start_observation.return_value = mock_span
    mock_span.start_observation.return_value = mock_gen

    mgr = TelemetryManager()
    mgr._client = mock_client
    mgr._initialized = True

    with (
        patch("src.services.telemetry.settings", custom_settings),
        patch("langfuse.propagate_attributes"),
    ):
        trace = mgr.start_trace(name="handle-user-request")
        span = mgr.start_span("classify-intent")

        gen = mgr.start_generation(
            name="llm-call:gemini",
            model="gemini-2.5-flash",
            prompt=[{"role": "user", "content": "hi"}],
            model_parameters={"temperature": 0.2},
        )
        assert gen is mock_gen
        mock_span.start_observation.assert_called_once_with(
            name="llm-call:gemini",
            as_type="generation",
            model="gemini-2.5-flash",
            input={"message_count": 1, "total_chars": 2, "last_user_preview": "hi"},
            model_parameters={"temperature": 0.2},
        )
        mock_gen.end.assert_not_called()

        mgr.finish_generation(
            gen,
            completion="ok",
            usage={"input": 3, "output": 1, "total": 4},
            latency_ms=8900.0,
        )
        mock_gen.update.assert_called_once_with(
            output={"length": 2, "preview": "ok"},
            usage_details={"input": 3, "output": 1, "total": 4},
            level="DEFAULT",
            status_message=None,
            metadata={"latency_ms": 8900.0},
        )
        mock_gen.end.assert_called_once()

        mgr.end_span(span)
        mgr.end_trace(trace)


def test_generation_lifecycle_is_noop_when_disabled_or_failing():
    """測試環境回傳 NoOpSpan；Langfuse 拋錯時 start 降級為 NoOpSpan，finish 不拋出例外。"""
    mgr = TelemetryManager()
    gen = mgr.start_generation(name="llm-call", model="m", prompt="hello")
    assert isinstance(gen, NoOpSpan)
    mgr.finish_generation(gen, completion="world")

    custom_settings = Settings(
        ENVIRONMENT="production",
        LANGFUSE_PUBLIC_KEY="pk-lf-prod",
        LANGFUSE_SECRET_KEY="sk-lf-prod",
    )
    mock_client = MagicMock()
    mock_client.start_observation.side_effect = RuntimeError("Network timeout to Langfuse Cloud")
    failing_mgr = TelemetryManager()
    failing_mgr._client = mock_client
    failing_mgr._initialized = True
    with patch("src.services.telemetry.settings", custom_settings):
        failed = failing_mgr.start_generation(name="llm-call", model="m", prompt="hello")
        assert isinstance(failed, NoOpSpan)

    broken_gen = MagicMock()
    broken_gen.update.side_effect = RuntimeError("boom")
    mgr.finish_generation(broken_gen, completion="x")
    broken_gen.end.assert_called_once()
