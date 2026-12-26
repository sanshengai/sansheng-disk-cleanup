"""protect.py 核心安全边界测试：硬保护名单、符号链接穿透、会话 ID 与旧版 profile 兼容。"""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
import protect  # noqa: E402


@pytest.fixture
def fake_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(protect, "HOME", str(home))
    monkeypatch.setattr(protect, "TMP_BASE", str(tmp_path / "tmp"))
    monkeypatch.setenv("HOME", str(home))
    for k in protect.SESSION_ENV_VARS:
        monkeypatch.delenv(k, raising=False)
    return home


def test_system_and_home_rules_protect_and_allow(fake_home):
    # 正例（必须保护）
    for rel in (
        "Documents",
        "Documents/tax.pdf",
        "Desktop/a.txt",
        "Pictures/photo.jpg",
        ".ssh/id_ed25519",
        ".aws/credentials",
        ".claude.json",
        ".claude/projects/my-proj/memory/MEMORY.md",
        ".codex/auth.json",
        ".codex/state_5.sqlite",
        ".codex/state_5.sqlite-wal",
        ".codex/thread_history.sqlite",
        ".Trash/old.txt",
        "Movies",
        "Movies/direct-child.mov",
    ):
        p = str(fake_home / rel)
        assert protect.protected_reason(p) is not None, rel
        assert protect.protection_kind(p) == "self", rel

    # 受保护路径的祖先：protection_kind == "ancestor"
    assert protect.protection_kind(str(fake_home / ".claude")) == "ancestor"
    assert protect.protection_kind(str(fake_home / ".codex")) == "ancestor"

    # 系统与卷根保护
    for sys_p in ("/", "/System/Library", "/private/var/vm/sleepimage", "/Volumes", "/Volumes/Backup", "/Users/Shared"):
        assert protect.protected_reason(sys_p) is not None, sys_p

    # 反例（允许正常评估与清理，不误拦）
    for rel in (
        ".claude/projects/my-proj/old-session.jsonl",
        ".codex/sessions/2026/01/rollout-old.jsonl",
        ".gemini/antigravity-cli/brain/old-conv-id",
        "work/stage/cache",
        "Movies/archive/deep/old.mov",
    ):
        p = str(fake_home / rel)
        assert protect.protected_reason(p) is None, rel
        assert protect.protection_kind(p) is None, rel


def test_symlink_traversal_both_directions(fake_home):
    ssh_dir = fake_home / ".ssh"
    ssh_dir.mkdir()
    key = ssh_dir / "id_rsa"
    key.write_text("secret", encoding="utf-8")

    # 指向受保护目录的软链：物理路径命中保护
    alias = fake_home / "work" / "link-to-ssh"
    alias.parent.mkdir(parents=True)
    alias.symlink_to(ssh_dir)
    assert protect.protected_reason(str(alias)) is not None

    # 受保护目录是指向别处的软链：词法路径命中保护
    outside = fake_home / "work" / "real-docs"
    outside.mkdir(parents=True)
    docs_link = fake_home / "Documents"
    docs_link.symlink_to(outside)
    assert protect.protected_reason(str(docs_link / "a.txt")) is not None


def test_current_session_ids_and_tmp_boundaries(fake_home, monkeypatch):
    # Claude 与 Codex 当前会话 ID 均受保护
    monkeypatch.setenv("CLAUDE_SESSION_ID", "claude-sess-12345678")
    monkeypatch.setenv("CODEX_THREAD_ID", "codex-thread-87654321")
    assert set(protect.current_session_ids()) == {"claude-sess-12345678", "codex-thread-87654321"}
    assert protect.protected_reason(str(fake_home / "work" / "claude-sess-12345678" / "log")) is not None
    assert protect.protected_reason(str(fake_home / "work" / "codex-thread-87654321" / "out")) is not None

    # 太短或空白会话 ID 忽略（空输入边界）
    monkeypatch.setenv("CLAUDE_SESSION_ID", "abc")
    monkeypatch.setenv("CODEX_THREAD_ID", "   ")
    assert protect.current_session_ids() == []

    # TMP_BASE 边界：只放开 claude-<uid> 下的子目录
    croot = protect.claude_tmp_root()
    assert protect.protected_reason(protect.TMP_BASE) is not None
    assert protect.protected_reason(croot) is not None
    assert protect.protected_reason(os.path.join(protect.TMP_BASE, "other-dir")) is not None
    assert protect.protected_reason(os.path.join(croot, "old-task-dir")) is None


def test_profile_load_and_backward_compat_projects(fake_home):
    # 缺失或损坏的 profile.json 返回空 protect，不崩溃
    assert protect.load_profile(str(fake_home / "missing.json"))["protect"] == []
    bad = fake_home / "bad.json"
    bad.write_text("{not-json", encoding="utf-8")
    assert protect.load_profile(str(bad))["protect"] == []

    # 显式 protect + 旧版 projects.status == protected 均生效；done 项目不加入保护
    prof_path = fake_home / "profile.json"
    keep_dir = str(fake_home / "my-keep")
    proj_prot = str(fake_home / "proj-a")
    proj_done = str(fake_home / "proj-b")
    prof_path.write_text(json.dumps({
        "protect": [keep_dir],
        "projects": {
            proj_prot: {"status": "protected"},
            proj_done: {"status": "done"},
            "env:android": {"status": "protected"},
        },
    }), encoding="utf-8")
    prof = protect.load_profile(str(prof_path))
    assert protect.protected_reason(keep_dir, prof) is not None
    assert protect.protected_reason(proj_prot + "/sub", prof) is not None
    assert protect.protected_reason(str(fake_home / ".android" / "avd"), prof) is not None
    assert protect.protected_reason(proj_done + "/sub", prof) is None


def test_home_problem_detects_mismatch(fake_home, monkeypatch):
    assert protect.home_problem() is None
    monkeypatch.setenv("HOME", "/")
    assert protect.home_problem() is not None


def test_orca_core_vault_dbs_and_session_dir_boundaries(fake_home, monkeypatch):
    # 正例：Orca 密钥、保险库与全局共享库硬保护，父目录标为 ancestor
    for rel in (
        "Library/Application Support/orca/ai-vault/secrets.enc",
        "Library/Application Support/orca/orca-e2ee-keypair.json",
        "Library/Application Support/orca/agent-session-authority.key",
        "Library/Application Support/orca/agent-session-domain.db",
        "Library/Application Support/orca/agent-session-domain.db-wal",
        "Library/Application Support/orca/orchestration.db",
        "Library/Application Support/orca/agent-session-journal.db",
        "Library/Application Support/orca/bot-items.sqlite",
    ):
        p = str(fake_home / rel)
        assert protect.protected_reason(p) is not None, rel
        assert protect.protection_kind(p) == "self", rel
    assert protect.protection_kind(str(fake_home / "Library/Application Support/orca")) == "ancestor"

    # 反例：Orca 可评估会话/草稿/缓存目录不误拦
    for rel in (
        "Library/Application Support/orca/agy-sessions/abc123/brain/old-uuid/.tempmediaStorage",
        "Library/Application Support/orca/chat-scratch/old-hash",
        "Library/Application Support/orca/Cache",
        "Library/Caches/orca-updater",
    ):
        assert protect.protected_reason(str(fake_home / rel)) is None, rel

    # 当前 Orca 会话 ID 与 ORCA_CHAT_SCRATCH_DIR 保护（空值与家目录外值忽略）
    monkeypatch.setenv("ORCA_AGENT_SESSION_ID", "orca-sess-12345678")
    scratch_cur = fake_home / "Library/Application Support/orca/chat-scratch/active-hash"
    scratch_old = fake_home / "Library/Application Support/orca/chat-scratch/idle-hash"
    monkeypatch.setenv("ORCA_CHAT_SCRATCH_DIR", str(scratch_cur))
    assert "orca-sess-12345678" in protect.current_session_ids()
    assert protect.protected_reason(str(fake_home / "work/orca-sess-12345678/out")) is not None
    assert protect.protection_kind(str(scratch_cur)) == "self"
    assert protect.protection_kind(str(scratch_cur / "file.txt")) == "self"
    assert protect.protection_kind(str(scratch_cur.parent)) == "ancestor"
    assert protect.protected_reason(str(scratch_old)) is None

    monkeypatch.setenv("ORCA_CHAT_SCRATCH_DIR", "/tmp/outside-home")
    assert protect.current_session_dirs() == []
    monkeypatch.delenv("ORCA_CHAT_SCRATCH_DIR", raising=False)
    assert protect.current_session_dirs() == []
