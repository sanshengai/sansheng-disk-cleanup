"""公共测试夹具：在 Orca 等覆写 TMPDIR 到 /private/tmp/oacp-* 的宿主里跑 pytest 时，
隔离环境变量会话 ID 与 TMP_BASE，避免测试自身的 tmp_path 撞到生产保护边界。"""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
import protect  # noqa: E402


@pytest.fixture(autouse=True)
def _isolate_host_session_env(tmp_path, monkeypatch):
    for var in (*protect.SESSION_ENV_VARS, *protect.SESSION_DIR_ENV_VARS):
        monkeypatch.delenv(var, raising=False)
    real_tmp = os.path.realpath(str(tmp_path))
    if real_tmp == protect.TMP_BASE or real_tmp.startswith(protect.TMP_BASE.rstrip("/") + "/"):
        monkeypatch.setattr(protect, "TMP_BASE", str(tmp_path / "_isolated_private_tmp"))
