import os
import sys
from typing import Any

# 必須在任何 `src` import 之前執行：`src/config.py` 於 import 時建立單例 `settings` 並讀取本機 `.env`，
# 之後才 setenv 不會重建它（見 test_case_60、test_case_61）。若有 plugin 提前 import src.config，立即失敗。
assert "src.config" not in sys.modules, (
    "src.config was imported before tests/conftest.py; test settings isolation cannot apply"
)

# RFC 2606 保留網域，保證無法解析：測試期間任何正式 DB／IDE bridge 連線都不可能成功。
_UNREACHABLE_DATABASE_URL = "postgresql://test:test@invalid.invalid:5432/pickforme_test"
_UNREACHABLE_BRIDGE_URL = "http://invalid.invalid/agent/diagnose"

os.environ["ENVIRONMENT"] = "test"
os.environ["DATABASE_URL"] = _UNREACHABLE_DATABASE_URL
os.environ["IDE_AGENT_BRIDGE_URL"] = _UNREACHABLE_BRIDGE_URL
os.environ["OLLAMA_ENABLED"] = "false"

import psycopg  # noqa: E402
import pytest  # noqa: E402
from src.config import Settings, settings  # noqa: E402

# 所有金鑰類欄位（名稱以 KEY／TOKEN／SECRET 結尾，動態列舉，新增欄位自動涵蓋）一律清空；
# 環境變數優先於 .env，空字串也會覆蓋 .env 中的值。
for _field_name in Settings.model_fields:
    if _field_name.endswith(("KEY", "TOKEN", "SECRET")):
        os.environ[_field_name] = ""

# 以「不讀 .env」的設定（＝ CI 等價：程式預設值＋上方環境變數）覆寫同一個單例物件，
# 讓本機 .env 的任何值（含 LLM_PRIMARY_PROVIDER、OLLAMA_MODEL 等）都不影響測試。
_ci_equivalent_settings = Settings(_env_file=None)
for _field_name in Settings.model_fields:
    setattr(settings, _field_name, getattr(_ci_equivalent_settings, _field_name))

# 單例建構當下的環境值（Case 60）與覆寫後的完整設定（Case 61），供回歸測試驗證頂層防線仍然有效
IMPORT_TIME_ENVIRONMENT = settings.ENVIRONMENT
CONFTEST_SETTINGS = settings.model_dump()


class _UnreachableConnection:
    async def __aenter__(self) -> Any:
        raise psycopg.OperationalError("tests/conftest.py: database access is blocked during tests")

    async def __aexit__(self, *exc_info: Any) -> bool:
        return False


class _UnreachableDbPool:
    """取代全域 `src.db.connection.db_pool`：`get_db_pool()` 在其非 None 時直接回傳它，
    因此涵蓋所有以 `from src.db.connection import get_db_pool` 取得連線的呼叫端。"""

    def connection(self, *args: Any, **kwargs: Any) -> _UnreachableConnection:
        return _UnreachableConnection()

    async def open(self, *args: Any, **kwargs: Any) -> None:
        return None

    async def close(self, *args: Any, **kwargs: Any) -> None:
        return None


@pytest.fixture(autouse=True)
def force_test_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """確保所有測試執行期間 ENVIRONMENT 恆為 test，杜絕任何測試呼叫或 Trace 洩漏至線上 Langfuse。"""
    monkeypatch.setenv("ENVIRONMENT", "test")
    monkeypatch.setattr(settings, "ENVIRONMENT", "test")


@pytest.fixture(autouse=True)
def block_production_side_effects(monkeypatch: pytest.MonkeyPatch) -> None:
    """第二道防線：全域 DB pool 一律無法連線、冷歸檔不得上傳至真實 GCS bucket（見 test_case_61）。"""
    monkeypatch.setattr("src.db.connection.db_pool", _UnreachableDbPool())
    monkeypatch.setattr(
        "src.services.cold_storage.ColdStorageArchiver._try_upload_to_gcs",
        lambda self, *args, **kwargs: False,
    )
