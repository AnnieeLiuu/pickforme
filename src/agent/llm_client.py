import asyncio
import json
import logging
import re
import time
from typing import Any, Optional

import httpx
from pydantic import BaseModel, ValidationError
from src.agent.trace import get_current_trace_logger
from src.config import settings
from src.services.telemetry import telemetry

logger = logging.getLogger(__name__)

GEMINI_OPENAI_URL = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
GROQ_OPENAI_URL = "https://api.groq.com/openai/v1/chat/completions"

GROQ_FALLBACK_MODELS: tuple[str, ...] = ("qwen/qwen3.8-27b", "openai/gpt-oss-120b", "openai/gpt-oss-20b")
GEMINI_PRIMARY_MODEL = "gemini-3.8-flash"


def get_active_groq_models() -> tuple[str, ...]:
    """從環境變數 GROQ_MODELS 解析現役 Groq 模型清單（逗號分隔），空白時回退預設清單。"""
    raw = getattr(settings, "GROQ_MODELS", "")
    parsed = tuple(m.strip() for m in str(raw).split(",") if m.strip())
    return parsed or GROQ_FALLBACK_MODELS


def get_active_gemini_model() -> str:
    """從環境變數 GEMINI_MODEL 讀取現役 Gemini 模型名稱，空白時回退預設模型。"""
    raw = getattr(settings, "GEMINI_MODEL", "")
    cleaned = str(raw).strip()
    return cleaned or GEMINI_PRIMARY_MODEL


def _buffer_llm_call_to_neon(**kwargs: Any) -> None:
    """將完整 prompt / completion 暫存到目前 run，於 finish_run 時寫入 Neon agent_llm_calls (fail-open)"""
    trace_logger = get_current_trace_logger()
    if trace_logger is None:
        return
    try:
        trace_logger.buffer_llm_call(**kwargs)
    except Exception as e:
        logger.debug(f"Failed to buffer LLM call for Neon trace: {e}")


class LLMClient:
    """統一 LLM 通訊客戶端：負責多級模型降級容錯、動態 429 退避與 JSON/文字輸出"""

    def __init__(self) -> None:
        pass

    async def _is_ollama_online(self) -> bool:
        """發送 0.5s 極速 Ping 探測本機 Ollama 服務是否啟動"""
        if not getattr(settings, "OLLAMA_ENABLED", True):
            return False
        base_url = getattr(settings, "OLLAMA_BASE_URL", "http://localhost:11434").rstrip("/")
        try:
            async with httpx.AsyncClient(timeout=0.5) as client:
                resp = await client.get(f"{base_url}/api/tags")
                return resp.status_code == 200
        except Exception:
            return False

    async def _call_openai_compatible_api(
        self,
        url: str,
        api_key: str,
        model: str,
        messages: list[dict[str, Any]],
        response_format: Optional[dict[str, Any]] = None,
        timeout: float = 60.0,
        max_tokens: int = 800,
    ) -> tuple[dict[str, Any], int]:
        """以標準 OpenAI ChatCompletions REST API 發送請求"""
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }

        # 淨化 messages 格式 (轉化 None 為空字串，相容各 API 規範)
        cleaned_messages = []
        for msg in messages:
            cleaned_msg = dict(msg)
            if cleaned_msg.get("content") is None:
                cleaned_msg["content"] = ""
            cleaned_messages.append(cleaned_msg)

        body: dict[str, Any] = {
            "model": model,
            "messages": cleaned_messages,
            "temperature": 0.2,
            "max_tokens": max_tokens,
        }
        if response_format:
            body["response_format"] = response_format

        model_parameters = {
            "temperature": body.get("temperature"),
            "max_tokens": body.get("max_tokens"),
        }
        # 呼叫前就建立 generation，Langfuse 的開始／結束時間才會反映真實耗時 (含 429/503 重試等待)
        generation = telemetry.start_generation(
            name=f"llm-call:{model}",
            model=model,
            prompt=cleaned_messages,
            model_parameters=model_parameters,
        )
        generation_finished = False
        t0 = time.time()
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                resp = await client.post(url, json=body, headers=headers)
                if resp.status_code == 429:
                    retry_after_str = resp.headers.get("retry-after")
                    wait_time = 3.0
                    if retry_after_str:
                        try:
                            wait_time = max(float(retry_after_str), 3.0)
                        except ValueError:
                            pass
                    logger.warning(f"LLM API ({model}) 觸發 Rate Limit (429)，動態等待 {wait_time} 秒後重試...")
                    await asyncio.sleep(wait_time)
                    resp = await client.post(url, json=body, headers=headers)
                elif resp.status_code == 503:
                    logger.warning(f"LLM API ({model}) 暫時性負載過高 (503)，等待 1.5 秒後重試...")
                    await asyncio.sleep(1.5)
                    resp = await client.post(url, json=body, headers=headers)

                if resp.status_code >= 400:
                    logger.error(f"LLM API Error ({model}) HTTP {resp.status_code}: {resp.text[:500]}")
                    resp.raise_for_status()

                data = resp.json()
                choice = data.get("choices", [{}])[0]
                message_obj = choice.get("message", {})
                usage = data.get("usage", {})
                total_tokens = usage.get("total_tokens", 0)
                prompt_tokens = usage.get("prompt_tokens", 0)
                completion_tokens = usage.get("completion_tokens", 0)

                content_str = (message_obj.get("content") or "").strip()
                if not content_str:
                    raise ValueError(f"Model {model} returned empty content")

                latency_ms = (time.time() - t0) * 1000
                generation_finished = True
                telemetry.finish_generation(
                    generation,
                    completion=content_str,
                    usage={
                        "input": prompt_tokens,
                        "output": completion_tokens,
                        "total": total_tokens,
                    },
                    latency_ms=latency_ms,
                )
                _buffer_llm_call_to_neon(
                    model=model,
                    prompt=cleaned_messages,
                    completion=content_str,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    total_tokens=total_tokens,
                    latency_ms=latency_ms,
                )

                return message_obj, total_tokens
        except (Exception, asyncio.CancelledError) as e:
            # CancelledError 來自外層 asyncio.wait_for 逾時，不屬於 Exception，需另外記錄後原樣拋出
            latency_ms = (time.time() - t0) * 1000
            error_text = str(e) or type(e).__name__
            if not generation_finished:
                generation_finished = True
                telemetry.finish_generation(
                    generation,
                    completion="",
                    level="ERROR",
                    status_message=error_text,
                    latency_ms=latency_ms,
                )
            _buffer_llm_call_to_neon(
                model=model,
                prompt=cleaned_messages,
                completion=None,
                latency_ms=latency_ms,
                status="cancelled" if isinstance(e, asyncio.CancelledError) else "error",
                error_message=error_text,
            )
            raise

    async def _try_groq(
        self,
        messages: list[dict[str, Any]],
        errors: list[str],
        response_format: Optional[dict[str, Any]] = None,
        models: Optional[tuple[str, ...]] = None,
    ) -> Optional[tuple[str, str, int]]:
        """嘗試使用雲端 Groq 多模型"""
        if not settings.GROQ_API_KEY:
            return None
        target_models = get_active_groq_models() if models is None else models
        for fallback_model in target_models:
            try:
                msg_resp, tokens = await self._call_openai_compatible_api(
                    url=GROQ_OPENAI_URL,
                    api_key=settings.GROQ_API_KEY,
                    model=fallback_model,
                    messages=messages,
                    response_format=response_format,
                    timeout=30.0,
                )
                return str(msg_resp.get("content", "")), fallback_model, tokens
            except Exception as e:
                logger.warning(f"Groq model {fallback_model} call failed: {e}")
                errors.append(f"Groq ({fallback_model}): {e}")
        return None

    async def _try_gemini(
        self,
        messages: list[dict[str, Any]],
        errors: list[str],
        response_format: Optional[dict[str, Any]] = None,
    ) -> Optional[tuple[str, str, int]]:
        """嘗試使用 Google Gemini Flash 雲端主力"""
        if not settings.GEMINI_API_KEY:
            return None
        gemini_model = get_active_gemini_model()
        try:
            msg_resp, tokens = await self._call_openai_compatible_api(
                url=GEMINI_OPENAI_URL,
                api_key=settings.GEMINI_API_KEY,
                model=gemini_model,
                messages=messages,
                response_format=response_format,
                timeout=30.0,
                max_tokens=1500,
            )
            return str(msg_resp.get("content", "")), gemini_model, tokens
        except Exception as e:
            logger.warning(f"Primary Gemini Flash LLM call failed: {e}. Attempting failover...")
            errors.append(f"Gemini: {e}")
        return None

    async def _try_ollama(
        self,
        messages: list[dict[str, Any]],
        errors: list[str],
        response_format: Optional[dict[str, Any]] = None,
    ) -> Optional[tuple[str, str, int]]:
        """嘗試使用本機 Ollama 離線模型"""
        if not await self._is_ollama_online():
            return None
        try:
            ollama_url = f"{settings.OLLAMA_BASE_URL.rstrip('/')}/v1/chat/completions"
            msg_resp, tokens = await self._call_openai_compatible_api(
                url=ollama_url,
                api_key="ollama",
                model=settings.OLLAMA_MODEL,
                messages=messages,
                response_format=response_format,
                timeout=90.0,
            )
            logger.info(f"Successfully processed by local Ollama ({settings.OLLAMA_MODEL})")
            return str(msg_resp.get("content", "")), f"ollama ({settings.OLLAMA_MODEL})", tokens
        except Exception as e:
            logger.warning(f"Ollama local LLM call failed: {e}. Falling back to other providers...")
            errors.append(f"Ollama ({settings.OLLAMA_MODEL}): {e}")
        return None

    async def call_text(
        self,
        messages: list[dict[str, Any]],
        response_format: Optional[dict[str, Any]] = None,
        preferred_provider: Optional[str] = None,
    ) -> tuple[str, str, int]:
        """純文字問答呼叫 (回傳 content, model_used, tokens；支援單次呼叫指定 preferred_provider)"""
        errors: list[str] = []
        primary = str(preferred_provider or getattr(settings, "LLM_PRIMARY_PROVIDER", "groq") or "groq").lower()

        if primary == "groq":
            groq_models = get_active_groq_models()
            res = await self._try_groq(messages, errors, response_format=response_format, models=groq_models[:1])
            if res is not None:
                return res
            res = await self._try_gemini(messages, errors, response_format=response_format)
            if res is not None:
                return res
            if len(groq_models) > 1:
                res = await self._try_groq(messages, errors, response_format=response_format, models=groq_models[1:])
                if res is not None:
                    return res
            res = await self._try_ollama(messages, errors, response_format=response_format)
            if res is not None:
                return res
            raise RuntimeError(f"All LLM endpoints failed. Errors: {'; '.join(errors)}")
        elif primary == "ollama":
            pipeline = [self._try_ollama, self._try_gemini, self._try_groq]
        else:  # "gemini" or default
            pipeline = [self._try_gemini, self._try_groq, self._try_ollama]

        for try_fn in pipeline:
            result = await try_fn(messages, errors, response_format=response_format)
            if result is not None:
                return result

        raise RuntimeError(f"All LLM endpoints failed. Errors: {'; '.join(errors)}")

    async def call_structured_json(
        self,
        messages: list[dict[str, Any]],
        schema: Optional[type[BaseModel]] = None,
        max_retries: int = 1,
        preferred_provider: Optional[str] = None,
    ) -> tuple[dict[str, Any], str, int]:
        """結構化 JSON 輸出呼叫 (支援 Pydantic Schema 驗證與 Self-Correction 自癒重試，回傳 parsed_json, model_used, tokens)"""
        working_messages = [dict(m) for m in messages]
        # 確保 messages 包含 'json' 字眼以相容 OpenAI/Groq response_format 規範
        if not any("json" in str(m.get("content", "")).lower() for m in working_messages) and working_messages:
            working_messages[-1] = {
                **working_messages[-1],
                "content": f"{working_messages[-1].get('content', '')}\n(Please respond in valid JSON format)",
            }
        total_tokens = 0
        model = "unknown"

        call_kwargs: dict[str, Any] = {}
        if preferred_provider is not None:
            call_kwargs["preferred_provider"] = preferred_provider

        for attempt in range(max_retries + 1):
            try:
                # 優先嘗試強制 JSON 物件模式 (OpenAI/Groq compatible)
                content, model, tokens = await self.call_text(
                    working_messages, response_format={"type": "json_object"}, **call_kwargs
                )
            except TypeError:
                # 若測試 monkeypatch 之 call_text 未接收 preferred_provider，安全降級
                try:
                    content, model, tokens = await self.call_text(
                        working_messages, response_format={"type": "json_object"}
                    )
                except Exception:
                    content, model, tokens = await self.call_text(working_messages, response_format=None)
            except Exception:
                # 若後端模型不支援 response_format 參數，降級為純文字解析
                try:
                    content, model, tokens = await self.call_text(working_messages, response_format=None, **call_kwargs)
                except TypeError:
                    content, model, tokens = await self.call_text(working_messages, response_format=None)

            total_tokens += tokens

            # 嘗試從內容中解析 JSON (容許 Markdown ```json ``` 包覆)
            cleaned = content.strip()
            if "```" in cleaned:
                # 提取 code block 內的內容
                parts = cleaned.split("```")
                for part in parts:
                    part = part.strip()
                    if part.startswith("json"):
                        part = part[4:].strip()
                    if part.startswith("{") and part.endswith("}"):
                        cleaned = part
                        break

            # 搜尋最外層的 { }
            start = cleaned.find("{")
            end = cleaned.rfind("}")
            if start != -1 and end != -1 and end > start:
                cleaned = cleaned[start : end + 1]

            try:
                data = json.loads(cleaned)
                if not isinstance(data, dict):
                    raise ValueError("Parsed JSON is not an object/dict")
                if schema is not None:
                    validated = schema.model_validate(data)
                    return validated.model_dump(), model, total_tokens
                return data, model, total_tokens
            except (json.JSONDecodeError, ValidationError, ValueError) as err:
                logger.warning(
                    f"LLM JSON/Schema validation failed (attempt {attempt + 1}/{max_retries + 1}): {err}. Content: {content[:200]}"
                )
                if attempt < max_retries:
                    working_messages.append({"role": "assistant", "content": content})
                    working_messages.append(
                        {
                            "role": "user",
                            "content": f"Your previous output failed schema/JSON validation: {err}. Please output valid JSON matching the schema.",
                        }
                    )

        # 若解析或驗證全數失敗，判定是否為純問候/打招呼（Chitchat）
        # 反向原則：在日本美食導航 Bot 中，除純打招呼/禮貌問候外，任何實質文字輸入一律安全保底為 search，絕不窮舉食物名稱
        last_user_msg = ""
        for m in reversed(messages):
            if m.get("role") == "user":
                last_user_msg = str(m.get("content") or "").strip()
                break

        greeting_kw = r"(?:你好|您好|嗨|早安|午安|晚安|哈囉|hello|hi|hey|你是誰|謝謝|多謝|掰掰|再見)"
        action_kw = r"(?:吃|去|找|想|有|推薦|餐廳|美食|店|壽司|拉麵|咖喱|咖哩|燒肉)"
        is_pure_greeting = (
            bool(re.search(greeting_kw, last_user_msg, flags=re.IGNORECASE))
            and len(last_user_msg) <= 12
            and not re.search(action_kw, last_user_msg)
        )
        if is_pure_greeting:
            logger.info("JSON 解析失敗，使用者為純問候語，安全降級為 chitchat 意圖")
            return {"intent": "chitchat", "location": None, "cuisine": None}, model, total_tokens

        # 其餘任何實質提問/搜尋，安全保底為 search
        logger.info(f"JSON 解析失敗，使用者非純問候語 ('{last_user_msg[:30]}')，安全保底為 search 意圖")
        return {"intent": "search", "location": None, "cuisine": None}, model, total_tokens
