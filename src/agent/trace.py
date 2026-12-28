import logging
import time
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Optional
from uuid import UUID

from src.db.repositories.trace import TraceRepository

logger = logging.getLogger(__name__)


@dataclass
class _RunState:
    """單次 Pipeline 執行的 Trace 狀態 (每個請求各自一份，避免共用 Handler 的並發請求互相覆寫)"""

    run_id: Optional[UUID]
    start_time: float
    step_count: int = 0
    finished: bool = False
    llm_calls: list[dict[str, Any]] = field(default_factory=list)


# 目前請求的 run 狀態；LLMClient 透過 get_current_trace_logger() 找到所屬 run 以緩衝完整 prompt
_current_run: ContextVar[Optional[_RunState]] = ContextVar("agent_trace_current_run", default=None)
_current_logger: ContextVar[Optional["AgentTraceLogger"]] = ContextVar("agent_trace_current_logger", default=None)


def get_current_trace_logger() -> Optional["AgentTraceLogger"]:
    """回傳目前請求所屬的 AgentTraceLogger (不在 Pipeline 執行中時為 None)"""
    return _current_logger.get()


def get_current_run_id() -> Optional[UUID]:
    """回傳目前請求所屬的 run_id (不在 Pipeline 執行中時為 None)，供日誌關聯使用"""
    state = _current_run.get()
    return state.run_id if state else None


async def finalize_current_run() -> None:
    """Pipeline finally 保底收尾 (冪等)：提前 return 而未呼叫 finish_run 的路徑以 completed 結束，並清除 context。

    以模組函式實作 (不經 trace_logger 物件)，避免測試中以 MagicMock 取代 trace_logger 時被誤呼叫。
    """
    state = _current_run.get()
    trace_logger = _current_logger.get()
    try:
        if trace_logger is not None and state and state.run_id and not state.finished:
            await trace_logger.finish_run(status="completed")
    finally:
        _current_run.set(None)
        _current_logger.set(None)


class AgentTraceLogger:
    def __init__(self, trace_repo: Optional[TraceRepository] = None):
        self.repo = trace_repo or TraceRepository()

    @property
    def run_id(self) -> Optional[UUID]:
        state = _current_run.get()
        return state.run_id if state else None

    @property
    def step_count(self) -> int:
        state = _current_run.get()
        return state.step_count if state else 0

    async def start_run(self, chat_id: Optional[int], user_query: str) -> UUID:
        """開始一個新的 Agent 執行歷程"""
        run_id: Optional[UUID]
        try:
            run_id = await self.repo.create_agent_run(chat_id=chat_id, user_query=user_query)
        except Exception as e:
            logger.warning(f"Failed to start agent trace run in DB: {e}")
            run_id = None
        _current_run.set(_RunState(run_id=run_id, start_time=time.time()))
        _current_logger.set(self if run_id else None)
        return run_id  # type: ignore[return-value]

    async def log_step(
        self,
        action_type: str,
        tool_name: Optional[str] = None,
        tool_input: Optional[dict[str, Any]] = None,
        tool_output: Optional[dict[str, Any]] = None,
        latency_ms: Optional[int] = None,
        error_message: Optional[str] = None,
    ) -> None:
        """紀錄單一步驟"""
        state = _current_run.get()
        if not state or not state.run_id:
            return

        state.step_count += 1
        try:
            await self.repo.record_agent_step(
                run_id=state.run_id,
                step_number=state.step_count,
                action_type=action_type,
                tool_name=tool_name,
                tool_input=tool_input,
                tool_output=tool_output,
                latency_ms=latency_ms,
                error_message=error_message,
            )
        except Exception as e:
            logger.warning(f"Failed to log agent step to DB: {e}")

    def buffer_llm_call(
        self,
        model: str,
        prompt: Any,
        completion: Optional[str],
        prompt_tokens: Optional[int] = None,
        completion_tokens: Optional[int] = None,
        total_tokens: Optional[int] = None,
        latency_ms: Optional[float] = None,
        status: str = "ok",
        error_message: Optional[str] = None,
    ) -> None:
        """暫存一次 LLM 呼叫的完整 prompt / completion，於 finish_run 時一次寫入 Neon。

        不在 LLM 呼叫當下寫 DB，避免 Neon 延遲被計入 asyncio.wait_for 的 LLM 逾時預算。
        """
        state = _current_run.get()
        if not state or not state.run_id or state.finished:
            return
        state.llm_calls.append(
            {
                "call_index": len(state.llm_calls) + 1,
                "model": model,
                "prompt": prompt,
                "completion": completion,
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": total_tokens,
                "latency_ms": int(latency_ms) if latency_ms is not None else None,
                "status": status,
                "error_message": error_message,
            }
        )

    async def finish_run(
        self,
        status: str = "completed",
        model_used: Optional[str] = None,
        total_tokens: Optional[int] = None,
    ) -> None:
        """完成執行歷程，寫入總結時間與緩衝的 LLM 呼叫 (冪等：同一 run 只寫一次)"""
        state = _current_run.get()
        if not state or not state.run_id or state.finished:
            return
        state.finished = True

        # 累加同一 run 內所有緩衝 LLM 呼叫的 total_tokens，避免只記到最後一個 Stage 的 token 數 (issue #19)
        if state.llm_calls:
            resolved_tokens: Optional[int] = sum(int(c.get("total_tokens") or 0) for c in state.llm_calls)
        else:
            resolved_tokens = total_tokens

        resolved_model = model_used
        if resolved_model is None and state.llm_calls:
            for call in reversed(state.llm_calls):
                if call.get("status") == "ok" and call.get("model"):
                    resolved_model = str(call["model"])
                    break

        total_latency_ms = int((time.time() - state.start_time) * 1000)
        logger.info(
            f"Pipeline finished: status={status}, model={resolved_model}, "
            f"total_tokens={resolved_tokens}, latency_ms={total_latency_ms}"
        )
        try:
            await self.repo.update_agent_run(
                run_id=state.run_id,
                status=status,
                model_used=resolved_model,
                total_tokens=resolved_tokens,
                latency_ms=total_latency_ms,
            )
        except Exception as e:
            logger.warning(f"Failed to finish agent run in DB: {e}")

        if state.llm_calls:
            calls = state.llm_calls
            state.llm_calls = []
            try:
                await self.repo.record_llm_calls(run_id=state.run_id, calls=calls)
            except Exception as e:
                logger.warning(f"Failed to write agent LLM calls to DB: {e}")
