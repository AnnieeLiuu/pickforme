from __future__ import annotations

import hashlib
import json
import logging
from contextvars import ContextVar
from typing import Any, Optional

from src.config import settings

logger = logging.getLogger(__name__)

# Langfuse 只留摘要：輸出超過此長度即改為 {"length", "preview"}；完整內容以 Neon 為準 (run_id 對應)
SUMMARY_PREVIEW_CHARS = 200
SUMMARY_MAX_INLINE_CHARS = 1000

# 目前請求的 Langfuse trace / span / propagate_attributes context (每個 asyncio Task 各自獨立)
_current_trace: ContextVar[Any] = ContextVar("langfuse_current_trace", default=None)
_current_span: ContextVar[Any] = ContextVar("langfuse_current_span", default=None)
_current_propagation: ContextVar[Any] = ContextVar("langfuse_current_propagation", default=None)


def trace_id_for_run(run_id: Any) -> Optional[str]:
    """由 Neon agent_runs.run_id 推導 Langfuse trace id。

    與 ``Langfuse.create_trace_id(seed=str(run_id))`` 相同演算法 (sha256 前 16 bytes 轉 hex)，
    讓 Neon 與 Langfuse 兩邊不需互存 ID 即可互查。run_id 為空時回傳 None。
    """
    if not run_id:
        return None
    return hashlib.sha256(str(run_id).encode("utf-8")).digest()[:16].hex()


def summarize_text(value: Any, limit: int = SUMMARY_PREVIEW_CHARS) -> dict[str, Any]:
    """將長文字縮成長度 + 預覽，供 Langfuse 摘要使用。"""
    text = "" if value is None else str(value)
    return {"length": len(text), "preview": text[:limit]}


def summarize_output(value: Any) -> Any:
    """字串一律摘要化；dict/list 序列化後過長時摘要化，短的保留原樣。"""
    if value is None:
        return None
    if isinstance(value, str):
        return summarize_text(value)
    if isinstance(value, (dict, list)):
        try:
            serialized = json.dumps(value, ensure_ascii=False, default=str)
        except Exception:
            serialized = str(value)
        if len(serialized) > SUMMARY_MAX_INLINE_CHARS:
            return summarize_text(serialized)
    return value


def summarize_messages(messages: Any) -> dict[str, Any]:
    """LLM prompt 摘要：訊息數、總字數與最後一則 user 訊息預覽 (完整 prompt 存於 Neon agent_llm_calls)。"""
    if not isinstance(messages, list):
        return summarize_text(messages)
    total_chars = 0
    last_user = ""
    for msg in messages:
        content = msg.get("content") if isinstance(msg, dict) else msg
        content_str = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False, default=str)
        total_chars += len(content_str or "")
        if isinstance(msg, dict) and msg.get("role") == "user":
            last_user = content_str or ""
    return {
        "message_count": len(messages),
        "total_chars": total_chars,
        "last_user_preview": last_user[:SUMMARY_PREVIEW_CHARS],
    }


def _is_real(obs: Any) -> bool:
    return obs is not None and not isinstance(obs, NoOpSpan)


class NoOpSpan:
    """Null-object pattern for Span/Trace when Langfuse is disabled or errors occur."""

    def __init__(self, name: str = "noop") -> None:
        self.name = name

    def end(self, *args: Any, **kwargs: Any) -> NoOpSpan:
        return self

    def update(self, *args: Any, **kwargs: Any) -> NoOpSpan:
        return self

    def span(self, *args: Any, **kwargs: Any) -> NoOpSpan:
        return self

    def generation(self, *args: Any, **kwargs: Any) -> NoOpSpan:
        return self

    def score(self, *args: Any, **kwargs: Any) -> NoOpSpan:
        return self

    def __enter__(self) -> NoOpSpan:
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        pass

    async def __aenter__(self) -> NoOpSpan:
        return self

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        pass


class TelemetryManager:
    """Production telemetry facade integrating Langfuse 5.x with graceful degradation.

    Strictly satisfies:
    1. Zero live network calls during tests (ENVIRONMENT == 'test' or missing keys).
    2. Uses Langfuse 5.x OpenTelemetry-native observation architecture.
    3. Fail-open resilience: Telemetry failures never affect core business logic.
    """

    def __init__(self) -> None:
        self._client: Optional[Any] = None
        self._initialized = False

    def _get_client(self) -> Optional[Any]:
        if not settings.is_langfuse_enabled():
            return None

        if not self._initialized:
            try:
                from langfuse import Langfuse

                self._client = Langfuse(
                    public_key=settings.LANGFUSE_PUBLIC_KEY,
                    secret_key=settings.LANGFUSE_SECRET_KEY,
                    host=settings.LANGFUSE_HOST,
                    environment=settings.ENVIRONMENT,
                )
                self._initialized = True
                logger.info(
                    "Langfuse client initialized successfully for host: %s",
                    settings.LANGFUSE_HOST,
                )
            except Exception as e:
                logger.warning(
                    "Failed to initialize Langfuse client (degraded to NoOp): %s",
                    e,
                    exc_info=True,
                )
                self._client = None
                self._initialized = True

        return self._client

    def start_trace(
        self,
        name: str,
        session_id: Optional[str] = None,
        user_id: Optional[str] = None,
        input_data: Optional[Any] = None,
        tags: Optional[list[str]] = None,
        metadata: Optional[dict[str, Any]] = None,
        run_id: Optional[Any] = None,
    ) -> Any:
        """Starts a top-level Trace (as_type='chain') for a user turn or returns a NoOpSpan.

        帶入 Neon ``run_id`` 時，trace id 由 ``trace_id_for_run(run_id)`` 決定，並寫入 ``metadata.run_id``，
        讓 Langfuse 與 Neon 可用同一個 ID 互查。
        """
        client = self._get_client()
        if not client:
            return NoOpSpan(name=name)

        trace_metadata: dict[str, Any] = dict(metadata or {})
        trace_kwargs: dict[str, Any] = {}
        trace_id = trace_id_for_run(run_id)
        if trace_id:
            trace_metadata["run_id"] = str(run_id)
            trace_kwargs["trace_context"] = {"trace_id": trace_id}

        try:
            from langfuse import propagate_attributes

            # Propagate attributes to OpenTelemetry context (於 end_trace 時離開，避免外洩到之後的背景任務)
            propagation = propagate_attributes(
                session_id=session_id,
                user_id=user_id,
                tags=tags or ["fsm", settings.ENVIRONMENT],
                environment=settings.ENVIRONMENT,
                metadata=trace_metadata,
            )
            propagation.__enter__()
            _current_propagation.set(propagation)

            trace = client.start_observation(
                name=name,
                as_type="chain",
                input=input_data,
                metadata=trace_metadata,
                **trace_kwargs,
            )
            _current_trace.set(trace)
            _current_span.set(None)
            return trace
        except Exception as e:
            logger.warning("Error starting Langfuse trace %s: %s", name, e, exc_info=False)
            self._exit_propagation()
            return NoOpSpan(name=name)

    def _current_parent(self) -> Any:
        """目前請求中最內層的 Langfuse 觀測點 (span 優先，其次 trace)。"""
        span = _current_span.get()
        if _is_real(span):
            return span
        trace = _current_trace.get()
        if _is_real(trace):
            return trace
        return None

    def start_span(
        self,
        name: str,
        input_data: Optional[Any] = None,
        metadata: Optional[dict[str, Any]] = None,
    ) -> Any:
        """Starts a child span under the active trace (Langfuse 5.x start_observation 不會自動掛父節點)."""
        client = self._get_client()
        if not client:
            return NoOpSpan(name=name)

        try:
            parent = _current_trace.get()
            factory = parent if _is_real(parent) else client
            span = factory.start_observation(
                name=name,
                as_type="span",
                input=input_data,
                metadata=metadata or {},
            )
            _current_span.set(span)
            return span
        except Exception as e:
            logger.warning("Error starting Langfuse span %s: %s", name, e, exc_info=False)
            return NoOpSpan(name=name)

    def end_span(
        self,
        span: Any,
        output_data: Optional[Any] = None,
        status_message: Optional[str] = None,
        level: Optional[str] = None,
    ) -> None:
        """Ends an active span safely (輸出自動摘要化)."""
        if not span or isinstance(span, NoOpSpan):
            return

        if _current_span.get() is span:
            _current_span.set(None)
        try:
            update_kwargs: dict[str, Any] = {}
            if output_data is not None:
                update_kwargs["output"] = summarize_output(output_data)
            if status_message is not None:
                update_kwargs["status_message"] = status_message
            if level is not None:
                update_kwargs["level"] = level

            if update_kwargs:
                span.update(**update_kwargs)
            span.end()
        except Exception as e:
            logger.warning("Error ending Langfuse span: %s", e, exc_info=False)

    def end_open_span(self, status_message: Optional[str] = None, level: Optional[str] = None) -> None:
        """結束目前仍開著的 span (例外路徑用，避免子節點懸空)."""
        span = _current_span.get()
        if _is_real(span):
            self.end_span(span, status_message=status_message, level=level)

    def end_trace(
        self,
        trace: Any,
        output_data: Optional[Any] = None,
        level: Optional[str] = None,
        status_message: Optional[str] = None,
    ) -> None:
        """Concludes the top-level trace (輸出自動摘要化，可標記 ERROR)."""
        if not trace or isinstance(trace, NoOpSpan):
            return

        is_current = _current_trace.get() is trace
        if is_current:
            _current_trace.set(None)
            _current_span.set(None)
        try:
            update_kwargs: dict[str, Any] = {}
            if output_data is not None:
                update_kwargs["output"] = summarize_output(output_data)
            if level is not None:
                update_kwargs["level"] = level
            if status_message is not None:
                update_kwargs["status_message"] = status_message
            if update_kwargs:
                trace.update(**update_kwargs)
            trace.end()
        except Exception as e:
            logger.warning("Error concluding Langfuse trace: %s", e, exc_info=False)
        finally:
            if is_current:
                self._exit_propagation()

    def end_current_trace(self, level: Optional[str] = None, status_message: Optional[str] = None) -> None:
        """若目前請求的 trace 仍未結束則結束它 (pipeline finally 保底用，冪等)."""
        trace = _current_trace.get()
        if _is_real(trace):
            self.end_trace(trace, level=level, status_message=status_message)
        else:
            self._exit_propagation()

    def _exit_propagation(self) -> None:
        propagation = _current_propagation.get()
        if propagation is None:
            return
        _current_propagation.set(None)
        try:
            propagation.__exit__(None, None, None)
        except Exception as e:
            logger.debug("Error exiting Langfuse propagate_attributes context: %s", e)

    @staticmethod
    def _usage_details(usage: Optional[dict[str, int]]) -> Optional[dict[str, int]]:
        """Map our usage dict to Langfuse 5.x usage_details."""
        if not usage:
            return None
        return {
            "input": usage.get("input", 0),
            "output": usage.get("output", 0),
            "total": usage.get("total", 0),
        }

    def start_generation(
        self,
        name: str,
        model: str,
        prompt: Any,
        model_parameters: Optional[dict[str, Any]] = None,
    ) -> Any:
        """Starts a generation BEFORE the LLM call so Langfuse records the call's real duration.

        Langfuse 5.x ``start_observation`` 不能指定開始時間，若等呼叫結束才建立 generation，開始與結束
        時間幾乎相同 (約 1ms)。改為呼叫前建立、呼叫後以 ``finish_generation`` 補上輸出並結束。
        Langfuse 關閉或發生錯誤時回傳 NoOpSpan。Langfuse 只收 prompt 摘要；完整內容寫入 Neon ``agent_llm_calls``。
        """
        client = self._get_client()
        if not client:
            return NoOpSpan(name)

        try:
            parent = self._current_parent()
            factory = parent if parent is not None else client
            return factory.start_observation(
                name=name,
                as_type="generation",
                model=model,
                input=summarize_messages(prompt),
                model_parameters=model_parameters or {},
            )
        except Exception as e:
            logger.warning("Error starting Langfuse generation: %s", e, exc_info=False)
            return NoOpSpan(name)

    def finish_generation(
        self,
        generation: Any,
        completion: Any,
        usage: Optional[dict[str, int]] = None,
        level: str = "DEFAULT",
        status_message: Optional[str] = None,
        latency_ms: Optional[float] = None,
    ) -> None:
        """Adds the completion summary, usage and level to a generation from ``start_generation`` and ends it."""
        if not _is_real(generation):
            return

        try:
            metadata: dict[str, Any] = {}
            if latency_ms is not None:
                metadata["latency_ms"] = latency_ms
            generation.update(
                output=summarize_text(completion),
                usage_details=self._usage_details(usage),
                level=level,
                status_message=status_message,
                metadata=metadata,
            )
        except Exception as e:
            logger.warning("Error updating Langfuse generation: %s", e, exc_info=False)
        try:
            generation.end()
        except Exception as e:
            logger.warning("Error ending Langfuse generation: %s", e, exc_info=False)

    def record_generation(
        self,
        name: str,
        model: str,
        prompt: Any,
        completion: Any,
        model_parameters: Optional[dict[str, Any]] = None,
        usage: Optional[dict[str, int]] = None,
        level: str = "DEFAULT",
        status_message: Optional[str] = None,
        latency_ms: Optional[float] = None,
    ) -> None:
        """Records an already finished generation under the current span/trace.

        開始與結束時間會幾乎相同，無法反映 LLM 耗時；LLM 呼叫請改用 ``start_generation`` / ``finish_generation``。
        Langfuse 只收 prompt / completion 摘要；完整內容寫入 Neon ``agent_llm_calls`` (以 run_id 對應)。
        """
        client = self._get_client()
        if not client:
            return

        try:
            metadata: dict[str, Any] = {}
            if latency_ms is not None:
                metadata["latency_ms"] = latency_ms

            parent = self._current_parent()
            factory = parent if parent is not None else client
            gen = factory.start_observation(
                name=name,
                as_type="generation",
                model=model,
                input=summarize_messages(prompt),
                output=summarize_text(completion),
                model_parameters=model_parameters or {},
                usage_details=self._usage_details(usage),
                level=level,  # type: ignore[arg-type]
                status_message=status_message,
                metadata=metadata,
            )
            gen.end()
        except Exception as e:
            logger.warning("Error recording Langfuse generation: %s", e, exc_info=False)

    def flush(self) -> None:
        """Flushes buffered events before application shutdown."""
        if self._client:
            try:
                self._client.flush()
            except Exception as e:
                logger.warning("Error flushing Langfuse client on shutdown: %s", e, exc_info=False)


# Global singleton instance
telemetry = TelemetryManager()
