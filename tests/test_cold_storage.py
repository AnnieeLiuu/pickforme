import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pyarrow.parquet as pq
import pytest
from fastapi.testclient import TestClient
from src.main import app
from src.services.cold_storage import ColdStorageArchiver


@pytest.mark.asyncio
async def test_cold_storage_archiver_skipped(tmp_path):
    mock_pool = MagicMock()
    mock_conn = MagicMock()
    mock_cur = AsyncMock()

    mock_pool.connection.return_value.__aenter__.return_value = mock_conn
    mock_conn.cursor.return_value.__aenter__.return_value = mock_cur
    mock_cur.fetchall.return_value = []

    with patch("src.services.cold_storage.get_db_pool", new_callable=AsyncMock, return_value=mock_pool):
        archiver = ColdStorageArchiver(local_dir=tmp_path)
        res = await archiver.archive_traces(retention_days=14)

        assert res["status"] == "skipped"
        assert res["runs_archived"] == 0
        assert res["steps_archived"] == 0


@pytest.mark.asyncio
async def test_cold_storage_archiver_export_and_analyze(tmp_path):
    mock_pool = MagicMock()
    mock_conn = MagicMock()
    mock_conn.commit = AsyncMock()
    mock_cur = AsyncMock()

    mock_pool.connection.return_value.__aenter__.return_value = mock_conn
    mock_conn.cursor.return_value.__aenter__.return_value = mock_cur

    run_id_1 = uuid4()
    now = datetime.now(timezone.utc)

    # Mock agent_runs records
    mock_cur.fetchall.side_effect = [
        # 1st fetchall: agent_runs
        [
            {
                "run_id": run_id_1,
                "chat_id": 12345,
                "user_query": "新宿 拉麵",
                "model_used": "groq/qwen3.8-27b",
                "total_tokens": 1500,
                "latency_ms": 1200,
                "status": "completed",
                "created_at": now,
            }
        ],
        # 2nd fetchall: agent_steps
        [
            {
                "step_id": uuid4(),
                "run_id": run_id_1,
                "step_number": 1,
                "action_type": "state_1_intent",
                "tool_name": "intent_extractor",
                "tool_input": {"text": "新宿 拉麵"},
                "tool_output": {"intent": "search"},
                "latency_ms": 300,
                "error_message": None,
                "created_at": now,
            }
        ],
        # 3rd fetchall: agent_llm_calls (完整 prompt / completion)
        [
            {
                "call_id": uuid4(),
                "run_id": run_id_1,
                "call_index": 1,
                "model": "groq/qwen3.8-27b",
                "prompt": [{"role": "user", "content": "新宿 拉麵"}],
                "completion": '{"intent": "search"}',
                "prompt_tokens": 1200,
                "completion_tokens": 300,
                "total_tokens": 1500,
                "latency_ms": 800,
                "status": "ok",
                "error_message": None,
                "created_at": now,
            }
        ],
    ]
    # to_regclass('public.agent_llm_calls') IS NOT NULL -> 表已建立
    mock_cur.fetchone.return_value = (True,)

    with patch("src.services.cold_storage.get_db_pool", new_callable=AsyncMock, return_value=mock_pool):
        archiver = ColdStorageArchiver(local_dir=tmp_path)
        res = await archiver.archive_traces(retention_days=14, delete_after_archive=True)

        assert res["status"] == "success"
        assert res["runs_archived"] == 1
        assert res["steps_archived"] == 1
        assert res["llm_calls_archived"] == 1
        assert len(res["parquet_files"]) == 3
        llm_file = next(p for p in res["parquet_files"] if "agent_llm_calls_" in p)
        llm_table = pq.read_table(llm_file).to_pylist()
        assert llm_table[0]["run_id"] == str(run_id_1)
        assert json.loads(llm_table[0]["prompt"]) == [{"role": "user", "content": "新宿 拉麵"}]
        assert res["hot_deleted"] is True

        # 檢驗 DuckDB 分析引擎
        analytics = archiver.analyze_traces_duckdb()
        assert analytics["total_runs"] == 1
        assert analytics["successful_runs"] == 1
        assert analytics["failed_runs"] == 0
        assert analytics["total_tokens_used"] == 1500
        assert len(analytics["models_breakdown"]) == 1
        assert analytics["models_breakdown"][0]["model"] == "groq/qwen3.8-27b"


@pytest.mark.asyncio
async def test_cold_storage_stateless_cloud_run_safety_lock_blocks_delete(tmp_path, monkeypatch):
    """回歸測試：當執行於 Cloud Run (K_SERVICE 存在) 且 GCS 上傳失敗退回 local 時，
    強制觸發防刪鎖，攔截 DELETE FROM agent_runs 避免無狀態容器縮容造成永久資料遺失。
    """
    monkeypatch.setenv("K_SERVICE", "pickforme-service")

    mock_pool = MagicMock()
    mock_conn = MagicMock()
    mock_conn.commit = AsyncMock()
    mock_cur = AsyncMock()

    mock_pool.connection.return_value.__aenter__.return_value = mock_conn
    mock_conn.cursor.return_value.__aenter__.return_value = mock_cur

    run_id_1 = uuid4()
    now = datetime.now(timezone.utc)

    mock_cur.fetchall.side_effect = [
        [
            {
                "run_id": run_id_1,
                "chat_id": 12345,
                "user_query": "神保町車站 義大利麵",
                "model_used": "groq/qwen3.8-27b",
                "total_tokens": 1200,
                "latency_ms": 950,
                "status": "completed",
                "created_at": now,
            }
        ],
        [],
        [],
    ]
    mock_cur.fetchone.return_value = (True,)

    with (
        patch("src.services.cold_storage.get_db_pool", new_callable=AsyncMock, return_value=mock_pool),
        patch.object(ColdStorageArchiver, "_try_upload_to_gcs", return_value=False),
    ):
        archiver = ColdStorageArchiver(local_dir=tmp_path)
        res = await archiver.archive_traces(retention_days=14, delete_after_archive=True)

        assert res["status"] == "success"
        assert res["destination"] == "local"
        assert res["hot_deleted"] is False
        assert res["delete_skipped_reason"] == "gcs_upload_failed_on_stateless_cloud_run"
        # 驗證絕對沒有呼叫 DELETE FROM agent_runs
        executed_queries = [call.args[0] for call in mock_cur.execute.call_args_list]
        assert not any("DELETE FROM agent_runs" in q for q in executed_queries)
        mock_conn.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_auto_archive_by_watermark_below_threshold_skips(tmp_path):
    """驗證雙重水位線未超標時（筆數 <= 500 且 DB 容量 <= 400MB），直接跳過不歸檔。"""
    mock_pool = MagicMock()
    mock_conn = MagicMock()
    mock_cur = AsyncMock()

    mock_pool.connection.return_value.__aenter__.return_value = mock_conn
    mock_conn.cursor.return_value.__aenter__.return_value = mock_cur
    # 84 runs, 15 MB
    mock_cur.fetchone.return_value = {"total_runs": 84, "db_bytes": 15 * 1024 * 1024}

    with patch("src.services.cold_storage.get_db_pool", new_callable=AsyncMock, return_value=mock_pool):
        archiver = ColdStorageArchiver(local_dir=tmp_path)
        res = await archiver.auto_archive_by_watermark(max_hot_runs=500, max_db_size_mb=400.0)

        assert res["status"] == "skipped"
        assert res["reason"] == "below_watermark"
        assert res["total_runs"] == 84
        assert res["runs_archived"] == 0


@pytest.mark.asyncio
async def test_auto_archive_by_watermark_exceeded_archives_only_overflow(tmp_path, monkeypatch):
    """驗證當總筆數超過 max_hot_runs (例如 502 > 500) 時，僅將多出來的最舊 2 筆歸檔。"""
    monkeypatch.delenv("K_SERVICE", raising=False)

    mock_pool = MagicMock()
    mock_conn = MagicMock()
    mock_conn.commit = AsyncMock()
    mock_cur = AsyncMock()

    mock_pool.connection.return_value.__aenter__.return_value = mock_conn
    mock_conn.cursor.return_value.__aenter__.return_value = mock_cur

    now = datetime.now(timezone.utc)
    run_old_1 = uuid4()
    run_old_2 = uuid4()

    mock_cur.fetchone.return_value = {"total_runs": 502, "db_bytes": 50 * 1024 * 1024}
    mock_cur.fetchall.side_effect = [
        # 1st fetchall: oldest 2 overflow runs
        [
            {
                "run_id": run_old_1,
                "chat_id": 12345,
                "user_query": "舊問題1",
                "model_used": "groq",
                "total_tokens": 500,
                "latency_ms": 500,
                "status": "completed",
                "created_at": now,
            },
            {
                "run_id": run_old_2,
                "chat_id": 12345,
                "user_query": "舊問題2",
                "model_used": "groq",
                "total_tokens": 600,
                "latency_ms": 600,
                "status": "completed",
                "created_at": now,
            },
        ],
        # 2nd fetchall: agent_steps
        [],
        # 3rd fetchall: agent_llm_calls
        [],
    ]

    with patch("src.services.cold_storage.get_db_pool", new_callable=AsyncMock, return_value=mock_pool):
        archiver = ColdStorageArchiver(local_dir=tmp_path)
        res = await archiver.auto_archive_by_watermark(max_hot_runs=500, max_db_size_mb=400.0)

        assert res["status"] == "success"
        assert res["trigger_reason"] == "runs_exceeded"
        assert res["runs_archived"] == 2
        assert res["hot_deleted"] is True
        # 確認 LIMIT 參數確實只抓多出來的 2 筆
        limit_call = mock_cur.execute.call_args_list[1]
        assert limit_call.args[1] == (2,)


def _single_run_cursor(now: datetime, run_id: Any) -> tuple[MagicMock, MagicMock, AsyncMock]:
    mock_pool = MagicMock()
    mock_conn = MagicMock()
    mock_conn.commit = AsyncMock()
    mock_cur = AsyncMock()
    mock_pool.connection.return_value.__aenter__.return_value = mock_conn
    mock_conn.cursor.return_value.__aenter__.return_value = mock_cur
    mock_cur.fetchall.side_effect = [
        [
            {
                "run_id": run_id,
                "chat_id": 1,
                "user_query": "梅田 燒肉",
                "model_used": "gemini",
                "total_tokens": 900,
                "latency_ms": 700,
                "status": "completed",
                "created_at": now,
            }
        ],
        [],
        [
            {
                "call_id": uuid4(),
                "run_id": run_id,
                "call_index": 1,
                "model": "gemini",
                "prompt": [{"role": "user", "content": "梅田 燒肉"}],
                "completion": "ok",
                "prompt_tokens": 800,
                "completion_tokens": 100,
                "total_tokens": 900,
                "latency_ms": 600,
                "status": "ok",
                "error_message": None,
                "created_at": now,
            }
        ],
    ]
    return mock_pool, mock_conn, mock_cur


@pytest.mark.asyncio
async def test_archive_skips_llm_calls_when_table_not_created_yet(tmp_path, monkeypatch):
    """agent_llm_calls 尚未以 init_db 建立時：先以 to_regclass 檢查並略過，不對不存在的表下 SELECT
    (否則 psycopg 交易中止，連帶讓後續 DELETE 失敗)，runs / steps 照常歸檔。"""
    monkeypatch.delenv("K_SERVICE", raising=False)
    now = datetime.now(timezone.utc)
    mock_pool, _mock_conn, mock_cur = _single_run_cursor(now, uuid4())
    mock_cur.fetchone.return_value = (False,)

    with patch("src.services.cold_storage.get_db_pool", new_callable=AsyncMock, return_value=mock_pool):
        res = await ColdStorageArchiver(local_dir=tmp_path).archive_traces(retention_days=14)

    executed_queries = [call.args[0] for call in mock_cur.execute.call_args_list]
    assert not any("FROM agent_llm_calls" in q for q in executed_queries)
    assert res["llm_calls_archived"] == 0
    assert len(res["parquet_files"]) == 2
    assert res["hot_deleted"] is True


@pytest.mark.asyncio
async def test_archive_keeps_safety_lock_when_only_llm_calls_upload_fails(tmp_path, monkeypatch):
    """Cloud Run 上 runs / steps 已上傳 GCS 但 agent_llm_calls 上傳失敗：仍須觸發防刪鎖，
    否則 ON DELETE CASCADE 會把只存在本機暫存檔的完整 prompt 永久刪除。"""
    monkeypatch.setenv("K_SERVICE", "pickforme-service")
    now = datetime.now(timezone.utc)
    mock_pool, mock_conn, mock_cur = _single_run_cursor(now, uuid4())
    mock_cur.fetchone.return_value = (True,)

    def fake_upload(self: ColdStorageArchiver, local_file_path: Path, gcs_blob_name: str) -> bool:
        return "agent_llm_calls_" not in local_file_path.name

    with (
        patch("src.services.cold_storage.get_db_pool", new_callable=AsyncMock, return_value=mock_pool),
        patch.object(ColdStorageArchiver, "_try_upload_to_gcs", fake_upload),
    ):
        res = await ColdStorageArchiver(local_dir=tmp_path).archive_traces(retention_days=14)

    assert res["llm_calls_archived"] == 1
    assert res["destination"] == "local"
    assert res["hot_deleted"] is False
    assert res["delete_skipped_reason"] == "gcs_upload_failed_on_stateless_cloud_run"
    executed_queries = [call.args[0] for call in mock_cur.execute.call_args_list]
    assert not any("DELETE FROM agent_runs" in q for q in executed_queries)


def test_api_admin_archive_endpoint(monkeypatch):
    from src.config import settings

    monkeypatch.setattr(settings, "ADMIN_API_SECRET", "test-admin-secret")
    client = TestClient(app)
    mock_res = {
        "status": "skipped",
        "message": "No traces older than 14 days found.",
        "runs_archived": 0,
        "steps_archived": 0,
        "parquet_files": [],
        "destination": "none",
    }

    with patch.object(ColdStorageArchiver, "archive_traces", new_callable=AsyncMock, return_value=mock_res):
        resp = client.post("/api/admin/archive?days=14&keep_hot=false", headers={"X-Admin-Secret": "test-admin-secret"})
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "skipped"
        assert data["runs_archived"] == 0
