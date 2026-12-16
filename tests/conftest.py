import os
import sys

# 必須在任何 `src` import 之前執行：`src/config.py` 於 import 時建立單例 `settings`，
# 之後才 setenv 不會重建它（見 test_case_60）。若有 plugin 提前 import src.config，立即失敗。
assert "src.config" not in sys.modules, (
    "src.config was imported before tests/conftest.py; ENVIRONMENT=test cannot apply"
)
os.environ["ENVIRONMENT"] = "test"

import pytest  # noqa: E402
from src.config import settings  # noqa: E402

# 單例建構當下的環境值，供 test_case_60 驗證模組頂層防線仍然有效
IMPORT_TIME_ENVIRONMENT = settings.ENVIRONMENT


@pytest.fixture(autouse=True)
def force_test_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """確保所有測試執行期間 ENVIRONMENT 恆為 test，杜絕任何測試呼叫或 Trace 洩漏至線上 Langfuse。"""
    monkeypatch.setenv("ENVIRONMENT", "test")
    monkeypatch.setattr(settings, "ENVIRONMENT", "test")
