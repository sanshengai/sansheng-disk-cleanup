"""保护名单与路径边界：triage / quick_act / cold_store / clone_dedupe 共用，Agent 不能放行。"""
import fnmatch
import json
import os
import pwd


def _passwd_home():
    """当前用户的家目录：只信系统用户库（pwd），不信环境变量 HOME（它可以被调用者随手改成 / 之类）。"""
    return os.path.realpath(pwd.getpwuid(os.getuid()).pw_dir)


# 测试专用注入点：模块级常量，测试用 monkeypatch.setattr(protect, "HOME", tmp) 覆盖；
# 生产环境没有任何环境变量或参数能改它。
HOME = _passwd_home()
STATE_DIR = os.path.join(HOME, ".sansheng", "disk-cleanup")
PROFILE = os.path.join(STATE_DIR, "profile.json")

SYSTEM = [
    "/", "/System", "/usr", "/bin", "/sbin", "/private/var/db", "/Library", "/Applications",
    "/etc", "/private/etc",
]

# 家目录下：(相对路径或 glob, 是否连子路径一起保护)
HOME_RULES = [
    ("Documents", True), ("Desktop", True), ("Pictures", True),
    ("Library/Mobile Documents", True), ("Library/Mail", True), ("Library/Messages", True),
    ("Library/Keychains", True), ("Library/Photos", True),
    (".ssh", True), (".gnupg", True), (".aws", True), (".config", True), (".netrc", True),
    (".claude.json", True), (".claude/projects/*/memory", True),
    (".codex/auth.json", True), (".codex/state*.sqlite*", True), (".codex/thread_history*.sqlite*", True),
    # Orca 密钥、保险库与全局共享数据库（严禁直删）
    ("Library/Application Support/orca/ai-vault", True),
    ("Library/Application Support/orca/orca-e2ee-keypair.json", True),
    ("Library/Application Support/orca/agent-session-authority.key", True),
    ("Library/Application Support/orca/agent-session-domain.db*", True),
    ("Library/Application Support/orca/orchestration.db*", True),
    ("Library/Application Support/orca/agent-session-journal.db*", True),
    ("Library/Application Support/orca/bot-items.sqlite*", True),
    # iOS 设备备份，可能是唯一一份备份，删了无法重来
    ("Library/Application Support/MobileSync", True),
    # 废纸篓目录本身不可删；其内文件不经本工具清空，统一保护
    (".Trash", True),
]

# 固定系统位置：(路径, 是否连子路径一起保护, 原因)
FIXED_RULES = [
    # 虚拟内存/休眠镜像（sleepimage、swapfile），运行中删除会导致系统异常
    ("/private/var/vm", True, "虚拟内存与休眠镜像 /private/var/vm"),
    ("/var/vm", True, "虚拟内存与休眠镜像 /var/vm"),
]

USERS_ROOT = "/Users"
VOLUMES_ROOT = "/Volumes"

# 任意卷、任意深度按名称保护的系统/备份目录（Time Machine、Spotlight 索引、文件事件、文档版本、本地备份）
VOLUME_META = (
    ".trashes", "backups.backupdb", ".spotlight-v100", ".fseventsd",
    ".documentrevisions-v100", ".mobilebackups",
)

# Claude Code 会话临时目录：TMP_BASE/claude-<uid>。测试用 monkeypatch 覆盖 TMP_BASE，生产里是固定值。
# 其下的会话子目录允许清理；根本身、TMP_BASE 其他内容、当前会话（环境变量里的会话 id）一律保护。
TMP_BASE = "/private/tmp"
SESSION_ENV_VARS = ("CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID", "ORCA_AGENT_SESSION_ID")
SESSION_DIR_ENV_VARS = ("ORCA_CHAT_SCRATCH_DIR",)

# 只保护目录本身及其直接子项，深层子目录可由用户点名
SHALLOW = ["Movies"]

# 环境项目兼容映射（兼容旧 profile.json 里标为 protected 的 env:* 条目）
ENV_PROJECT_ROOTS = {
    "env:android": ["Library/Android", ".android", ".local/share/android-sdk", ".gradle"],
    "env:xcode": ["Library/Developer"],
    "env:docker": ["Library/Containers/com.docker.docker", ".docker"],
    "env:models": [".cache/huggingface", ".ollama", ".cache/whisper", ".cache/torch", ".lmstudio", ".cache/lm-studio"],
}


def claude_tmp_root():
    """/private/tmp/claude-<uid>（词法路径，不要求存在）。"""
    return os.path.join(TMP_BASE, "claude-%d" % os.getuid())


def current_session_ids():
    """当前会话 id（环境变量给出；太短的值不当 id 用，免得误伤）。"""
    out = []
    for k in SESSION_ENV_VARS:
        v = os.environ.get(k, "").strip()
        if len(v) >= 8 and v not in out:
            out.append(v)
    return out


def current_session_dirs():
    """当前会话专用临时工作目录（如 Orca 导出的 ORCA_CHAT_SCRATCH_DIR；仅接受家目录下的具体子目录）。"""
    out = []
    home_cf = HOME.casefold().rstrip("/") + "/"
    for k in SESSION_DIR_ENV_VARS:
        v = os.environ.get(k, "").strip()
        if not v:
            continue
        for cand in dict.fromkeys((lexical(v), real(v))):
            if cand.casefold().startswith(home_cf) and cand not in out:
                out.append(cand)
    return out


def expand(path):
    """展开 ~：当前用户的 ~ 一律用 HOME 常量（来自系统用户库），不看环境变量 HOME。"""
    if path == "~" or path.startswith("~/"):
        return HOME + path[1:]
    return os.path.expanduser(path)


def real(path):
    return os.path.realpath(expand(path))


def lexical(path):
    """不解析符号链接的规范化路径（展开 ~、去掉 .. 和重复斜杠）。"""
    return os.path.normpath(os.path.abspath(expand(path)))


def home_problem():
    """环境里的 HOME 与系统记录的家目录不一致（或家目录本身不合理）时返回说明，否则 None。"""
    if not HOME or HOME in ("/", USERS_ROOT):
        return f"系统记录的家目录异常（{HOME or '空'}），拒绝运行"
    env_home = os.environ.get("HOME")
    if env_home is not None and (not env_home or os.path.realpath(env_home).casefold() != HOME.casefold()):
        return (f"环境变量 HOME={env_home!r} 与系统记录的家目录 {HOME} 不一致；保护名单只认系统记录的家目录，"
                "为避免规则失效，拒绝运行。请在正常登录环境里重新运行（不要覆盖 HOME）")
    return None


def _project_roots(key):
    if not isinstance(key, str) or not key:
        return []
    if key.startswith("env:"):
        return [os.path.join(HOME, r) for r in ENV_PROJECT_ROOTS.get(key, [])]
    return [lexical(key)]


def load_profile(path=PROFILE):
    """读本机 profile.json 中的保护名单（兼容旧版 projects 中标记为 protected 的路径）。"""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    cur = data.get("protect")
    prot = [x for x in cur if isinstance(x, str) and x] if isinstance(cur, list) else []
    projects = data.get("projects")
    if isinstance(projects, dict):
        for key, entry in projects.items():
            if isinstance(entry, dict) and entry.get("status") == "protected":
                prot.extend(_project_roots(key))
    data["protect"] = list(dict.fromkeys(prot))
    return data


def _within(path, base):
    path, base = path.casefold(), base.casefold()
    return path == base or path.startswith(base.rstrip("/") + "/")


def _candidates(path):
    return dict.fromkeys((lexical(path), real(path)))


def protected_reason(path, profile=None):
    """返回保护原因字符串；不受保护返回 None。

    符号链接穿透防护：原路径（只做词法规范化）与真实物理路径各查一次名单，任一命中即保护。
    只查物理路径会漏掉“受保护目录本身是指向别处的链接”，只查原路径会漏掉“指向受保护目录的链接”。"""
    for p in _candidates(path):
        reason = _reason(p, profile)
        if reason:
            return reason
    return None


def protection_kind(path, profile=None):
    """不受保护返回 None；路径本身在保护范围内返回 "self"；
    仅因为它是某个受保护路径的祖先（整删会连带受保护内容）返回 "ancestor"。"""
    kinds = {k for p in _candidates(path) for k, _ in _reasons(p, profile)}
    return "self" if "self" in kinds else ("ancestor" if kinds else None)


def _reason(p, profile=None):
    return next((why for _, why in _reasons(p, profile)), None)


def _reasons(p, profile=None):
    """依次产出适用于 p 的 (kind, 原因)；第一条就是 protected_reason 返回的原因。"""
    cf = p.casefold()
    for base, _, why in FIXED_RULES:
        if _within(p, base):
            yield "self", why
        elif _within(base, p):
            yield "ancestor", why
    # /Users 本身与非当前用户的家目录（含 /Users/Shared）：别人的数据，不碰
    if _within(p, USERS_ROOT) and not _within(p, HOME):
        yield "self", "他人用户目录或 /Users 本身"
    # /Volumes 本身与卷根（直接子目录）：挂载点，删除等于动整块磁盘/网盘
    if cf == VOLUMES_ROOT.casefold() or (
            _within(p, VOLUMES_ROOT) and len(p[len(VOLUMES_ROOT):].strip("/").split("/")) == 1):
        yield "self", "卷根 /Volumes（挂载点）"
    # 任意卷、任意深度的 .Trashes 与系统/备份目录：目录本身及其内容统一保护
    for part in cf.split("/"):
        if part == ".trashes":
            yield "self", "卷废纸篓 .Trashes"
        elif part in VOLUME_META:
            yield "self", f"系统/备份目录 {part}"
    # 临时目录：只放开 claude-<uid> 下的会话子目录
    base = TMP_BASE.casefold()
    if cf == base:
        yield "self", "临时目录 %s 本身" % TMP_BASE
    elif _within(p, TMP_BASE):
        croot = claude_tmp_root().casefold()
        if cf == croot:
            yield "self", "Claude 会话临时目录本身"
        elif not _within(p, croot):
            yield "self", "临时目录里不属于 Claude 会话的内容"
    for sid in current_session_ids():
        if sid.casefold() in cf:
            yield "self", "当前会话正在用的目录（会话 id）"
            break
    for sdir in current_session_dirs():
        if _within(p, sdir):
            yield "self", "当前会话正在用的临时工作目录（ORCA_CHAT_SCRATCH_DIR）"
            break
        if _within(sdir, p):
            yield "ancestor", "包含当前会话临时工作目录（ORCA_CHAT_SCRATCH_DIR）"
            break
    if cf == HOME.casefold():
        yield "self", "家目录本身"
    if cf in {x.casefold() for x in SYSTEM}:
        yield "self", "系统目录"
    for base in SYSTEM[1:]:
        if _within(p, base) and not _within(p, HOME):
            yield "self", f"系统位置 {base}"
    parts = cf.split("/")
    if ".git" in parts:
        yield "self", "git 内部数据"
    if _within(p, HOME):
        rel = os.path.relpath(p, HOME).split("/")
        for pattern, _ in HOME_RULES:
            pat = pattern.split("/")
            if all(fnmatch.fnmatchcase(r.casefold(), q.casefold()) for r, q in zip(rel, pat)):
                if len(rel) >= len(pat):
                    yield "self", f"保护名单 ~/{pattern}"
                else:
                    yield "ancestor", f"包含保护路径 ~/{pattern}"
        for shallow in SHALLOW:
            if rel[0].casefold() == shallow.casefold() and len(rel) <= 2:
                yield "self", f"保护名单 ~/{shallow}（顶层及直接子项）"
    for extra in (profile or {}).get("protect", []):
        e = real(extra)
        if _within(p, e):
            yield "self", f"用户保护 {extra}"
        elif _within(e, p):
            yield "ancestor", f"用户保护 {extra}"
