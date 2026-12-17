from unittest.mock import AsyncMock, MagicMock

import psycopg
import pytest
from src.agent.devops import DevOpsSubagent


@pytest.mark.asyncio
async def test_devops_subagent_run_diagnosis(monkeypatch: pytest.MonkeyPatch):
    # Q13：明確 mock 外部依賴（原本會連正式 Neon／真實網站，錯誤被吞掉；改由 tests/network_guard.py 攔截）。
    monkeypatch.setattr(
        "src.agent.devops.get_db_pool", AsyncMock(side_effect=psycopg.OperationalError("database unavailable in tests"))
    )
    # Mock AgentEngine
    mock_agent_engine = MagicMock()
    mock_agent_engine.call_llm_with_failover = AsyncMock(
        return_value=(
            {"content": "### 1. 🛠️ 現狀診斷摘要\n系統運作正常，DB 連線良好。"},
            "gemini-2.0-flash",
            150,
        )
    )

    mock_bridge = MagicMock()
    mock_bridge.forward_diagnosis_request = AsyncMock(return_value=None)

    devops = DevOpsSubagent(agent_engine=mock_agent_engine, bridge=mock_bridge)

    # 執行診斷
    report = await devops.run_diagnosis("@debug 幫我排查伺服器")

    assert "PickForMe" in report
    assert "gemini-2.0-flash" in report
    assert "系統運作正常" in report
