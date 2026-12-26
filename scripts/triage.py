#!/usr/bin/env python3
"""叁笙清理 · 快速分档体检（只读，默认输出到 /tmp）。

并行 du 先宽后深 → 已知垃圾位置直查 → AI Agent 会话盘点 → 便宜信号（lsof / 最近写入 /
git status / merge-base）分档。只读：不删、不改、不写家目录。所有清理操作均需用户批准后执行。

  python3 scripts/triage.py [--out /tmp/diskscan-C] [--quiet-hours 6] [--min-gb 0.5] [--workers 8]
                            [--prev <上次 triage.json>]

分档：
  tier1           可再生缓存/临时文件：在白名单类别里、无进程打开、静默期内无写入 → 建议清理
  tier2           工作树/构建残留：核对 locked / 未提交 / 进程 / 最近写入 / HEAD 已在远端 → `git worktree remove`
  agent_sessions  主流 AI Agent 会话与历史位置（只读盘点，按需纳入本轮清理）
  tier3           模型/镜像/存档/未归类大目录：给大小与最小定位，需用户判断
  keep            在用或受保护（含原因），绝不进 tier1/2
"""
import production_handoff

import argparse, bisect, collections, ctypes, fcntl, glob, json, os, re, shlex, shutil, struct, subprocess, sys, tempfile, time
from urllib.parse import unquote
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    import protect  # 只用其只读判定
except Exception:  # noqa: BLE001
    protect = None

def darwin_user_temp_dir():
    """解析 macOS 真实每用户临时目录（/var/folders/.../T）。
    Orca 等多会话宿主会把进程 TMPDIR 覆写到 /tmp/oacp-*，直接信 TMPDIR 会漏扫真实的 T/X/C（视频抽帧缓存、Chrome 克隆等）。"""
    if sys.platform == "darwin":
        try:
            p = subprocess.run(["/usr/bin/getconf", "DARWIN_USER_TEMP_DIR"],
                               capture_output=True, text=True, timeout=5)
            d = (p.stdout or "").strip()
            if p.returncode == 0 and d and os.path.isdir(d):
                return os.path.realpath(d)
        except (OSError, subprocess.SubprocessError):
            pass
    return os.path.realpath(os.environ.get("TMPDIR") or "/tmp")


HOME = os.path.expanduser("~")
_INIT_HOME = HOME
TMP = darwin_user_temp_dir()
STAT = "/usr/bin/stat"  # 本机 PATH 里可能是 GNU stat，BSD 参数会报错
GB = 1024 ** 3   # 本报告全程用 GiB（1024³），与 /bin/df 一致
XDIR = os.path.join(os.path.dirname(TMP.rstrip("/")), "X")   # 与 $TMPDIR(T) 同级的 X 目录（Chrome 代码签名克隆）

# 第1档里用原生命令代替通用删除的类别
# 规则：原生命令优先；其余“删除目录内容”用 /usr/bin/find -x DIR -mindepth 1 -delete（不跟随链接、不跨卷、保留目录本身），
# 不写裸 rm -rf。检查命令与删除命令永远是两条独立命令。
NATIVE_CMD = {"Homebrew 缓存": "brew cleanup", "npm 缓存": "npm cache clean --force", "uv 缓存": "uv cache clean",
              "pip 缓存": "python3 -m pip cache purge"}

# 第1档“对应 App 正在运行”识别：(路径正则, App 名, 进程名正则)。命中且进程在跑 → 移入“待 App 退出后”。
APP_RULES = [
    (r"/Caches/CodexBar|codexbar", "CodexBar", r"(^|/)CodexBar$"),
    (r"/Caches/cmux|cmux", "cmux", r"(^|/)cmux$"),
    (r"/Caches/(com\.openai\.codex|Codex)\b|/\.cache/codex-runtimes", "Codex", r"(^|/)Codex$|(^|/)codex$"),
    (r"/Caches/Google|com\.google\.Chrome|chrome_crashpad", "Google Chrome", r"(^|/)Google Chrome( Helper.*)?$"),
    (r"/Caches/(Cursor|com\.todesktop|com\.anysphere)", "Cursor", r"(^|/)Cursor( Helper.*)?$"),
    (r"/Caches/(Claude|claude-cli-nodejs|com\.anthropic)", "Claude", r"(^|/)Claude( Helper.*)?$|(^|/)claude$"),
    (r"/Caches/(?:orca-updater|com\.stablyai\.orca)\b|/Application Support/orca/(?:Cache|Code Cache|GPUCache|GraphiteDawnCache|DawnGraphiteCache|DawnWebGPUCache|logs)\b",
     "Orca", r"(^|/)Orca( Helper.*)?$|(^|/)orcad$"),
    (r"/Caches/(Homebrew|cask)", "Homebrew", r"(^|/)brew$"),
]
# (c) 程序本体（删了要重装才能用），不是缓存：不进第1档，降到第3档
PROGRAM_NOT_CACHE = ("ms-playwright", "puppeteer", "Cypress", "electron", "node-gyp", "camoufox", "selenium")
# (d) Agent 合并/部署流程产物：保留档标注“流程结束后应由创建者删除”
import fnmatch
FLOW_PATTERNS = ("*/_merge-tmp*", "*/_cmp-tag*", "*/sansheng-sync-wt*", "*/build-tmp/*-slot*")
FLOW_NOTE = "流程产物，流程结束后应由创建者删除"


def flow_artifact(path):
    return any(fnmatch.fnmatch(path, g) or fnmatch.fnmatch(path, g + "/*") for g in FLOW_PATTERNS)

# ===== 本机配置（不进公开仓）=====
# 工作区根、生产目录、制作台账、盘外备份台账等因人而异，写在 ~/.sansheng/disk-cleanup/triage-local.json
# （或环境变量 SANSHENG_DISK_CLEANUP_TRIAGE 指向的文件）。没配置时，依赖它们的检查自动跳过，其余照常。
# 字段与示例见 references/triage-local.example.json。
LOCAL_DEFAULTS = {
    "work_root": None,            # 你的工作区根目录（引用检查、生产目录、成品拆分都在这里面做）
    "production_globs": [],       # 生产目录（相对 work_root 的 glob），只展示、永不进可删档
    "production_manifest_globs": ["production-handoff.json"],
    "ledger_globs": [],           # 制作台账等二进制登记文件（相对文件名 glob），路径出现在里面即视为登记在册
    "ref_doc_extra": [],          # 额外要搜引用的文档文件名 glob
    "hard_keep_extra": [],        # 额外的永不进可删档路径片段
    "video_root": None,           # 成品目录（相对 work_root），第二层逐项列给用户判断
    "prefer_worktree": None,      # 最大工作树拆解优先选名字含它的
    "same_disk_archive_globs": [],  # 同盘存档目录（相对 work_root 的 glob）
    "cleanup_log": "~/.sansheng/disk-cleanup/cleanup-log.md",
    "offdisk_backup": None,       # {"label": "网盘", "state": "<state.json>", "logs": ["<日志 glob>"], "adapter": ["<命令>", ...]}
    "extra_tier1": [],            # 本机新认出的可再生缓存：[{"category", "globs": [...], "note", "quiet_hours"}]（清理后把经验写回这里）
    "extra_tier3": [],            # 本机新认出、需要问人的大目录：[{"category", "glob", "note"}]
    "watch": None,                # disk_watch.py 阈值：{"min_free_gib", "min_free_pct", "max_drop_gib_7d"}
}


def load_local(path=None):
    path = path or os.environ.get("SANSHENG_DISK_CLEANUP_TRIAGE") or HOME + "/.sansheng/disk-cleanup/triage-local.json"
    cfg = dict(LOCAL_DEFAULTS)
    try:
        cfg.update(json.load(open(os.path.expanduser(path), encoding="utf-8")))
    except (OSError, ValueError):
        pass
    return cfg


LOCAL = load_local()
_ex = lambda v: os.path.expanduser(v) if v else None  # noqa: E731
# 未配置工作区时用一个不存在的路径占位：isdir 为假、startswith 不会命中任何真实路径
COWORK = (_ex(LOCAL["work_root"]) or HOME + "/.sansheng/disk-cleanup/(未配置工作区)").rstrip("/")


def _under_work(rel_globs):
    return tuple(os.path.join(COWORK, g) for g in rel_globs or ())


# 永不进可删档（tier1/2）的路径片段；另叠加 profile.json 的保护名单
HARD_KEEP = ("cleanup-archive", "-slot", "deploy-slot", "/.git", "thread_history", "/Movies/") + tuple(LOCAL["hard_keep_extra"] or ())

# ===== 防误删红线 =====
PRODUCTION_GLOBS = _under_work(LOCAL["production_globs"])
LEDGER_GLOBS = tuple(LOCAL["ledger_globs"] or ())
REF_DOC_GLOBS = ("AGENTS.md", "README*.md", "*.json",
                 # 真正会读路径的是脚本与 Skill 指令，原来只搜文档和 json，脚本依赖反而漏查
                 "*.py", "*.sh", "*.ps1", "*.mjs", "*.js", "*.ts", "SKILL.md") + tuple(LOCAL["ref_doc_extra"] or ())
# 引用命中分两类：只有“消费者”命中才拦截；“历史记录”只提到路径，不代表还要用。
# 典型污染：本 Skill 往期报告（disk-watch/*/triage.json）、快照比对清单（*comparison*.json、snapshot-resume）、
# 前后对照（*-before.json / *-after.json）、回执与日志、records/ 下的过程记录。
HISTORY_REF_RX = re.compile(
    r"/disk-watch/|/\.sansheng/disk-cleanup/|/sansheng-triage/|/sansheng-disk-cleanup-ro/"
    r"|/build/intermediates/"
    r"|snapshot|comparison|[-_](before|after)\.json$|registry-(before|after)|/records/|receipt|回执|台账快照"
    r"|\.log$|\.jsonl$|/history/|audit|/runs/|/_archive/|/cleanup-archive-", re.I)

GENERIC_REF_BASENAMES = {
    "production", "frames", "cache", "caches", "tmp", "temp", "build", "dist", "out", "output", "outputs",
    "src", "data", "runs", "logs", "assets", "sessions", "conversations", "brain", "images", "videos",
    "dl", "store", "inspect", "packs", "drafts", "backups", "work", "workspace", "requests",
    "local", ".local", "public", "v1", "v2", "v3", "v4", "ark",
    # 常见阶段/工程通用英文目录名（≥8 字符但无路径区分度，裸词检索会误中数万无关文件；路径形式照常检索）
    "candidate", "candidates", "snapshot", "snapshots", "delivery", "baseline", "artifact", "artifacts",
    "evidence", "release", "releases", "staging", "preview", "previews", "archive", "archives",
    "results", "reports", "scripts", "devices", "content", "service", "services", "dynamic",
    "review", "reviews", "history", "package", "packages", "modules", "project", "projects",
    "default", "current", "testing", "fixtures", "samples", "downloads", "uploads", "exports", "imports",
    "scratch", "sandbox", "runtime", "backend", "frontend", "android", "harmony", "desktop",
    "browser", "browsers", "emulator", "emulators", "external", "internal", "shared", "common",
    "vendor", "generated", "intermediate", "intermediates", "metadata", "manifest", "manifests",
    "benchmark", "benchmarks", "coverage", "profile", "profiles", "reference", "references",
    "template", "templates", "document", "documents", "resource", "resources", "settings",
    "database", "databases", "migration", "migrations", "component", "components", "platform", "platforms",
    "integration", "verification", "acceptance", "validation", "checkout", "checkpoint", "checkpoints",
    "worktree", "worktrees", "subagents", "transcript", "transcripts",
}


def _ref_keys(path):
    """生成引用检索关键字：路径形式全收，单独目录名仅限 ≥8 字符且非通用词，避免 dist/dl/store 误伤全仓。"""
    p = path.rstrip("/") or path
    base = os.path.basename(p)
    keys = {p, tilde(p)}
    if os.path.isdir(COWORK) and p.startswith(COWORK + "/"):
        keys.add(os.path.relpath(p, COWORK))
    if base and len(base) >= 8 and base.lower() not in GENERIC_REF_BASENAMES:
        keys.add(base)
    return sorted(k for k in keys if k and k != ".")


def _file_matched_keys(fpath, keys, stop_on_first=False):
    """核对文件内按路径边界实际命中的关键字集合（右侧允许 / 以匹配其下文件引用）。"""
    bkeys = [(k, k.encode("utf-8"), re.compile(rb"(?<![A-Za-z0-9_.\-])" + re.escape(k.encode("utf-8")) + rb"(?![A-Za-z0-9_.\-])"))
             for k in keys if k]
    if not bkeys:
        return set()
    width = max(len(b) for _, b, _ in bkeys) + 1
    found, tail = set(), b""
    try:
        with open(fpath, "rb") as fh:
            while True:
                chunk = fh.read(8 << 20)
                if not chunk:
                    break
                buf = tail + chunk
                for k, b, rx in bkeys:
                    if k not in found and b in buf and rx.search(buf):
                        found.add(k)
                        if stop_on_first:
                            return found
                if len(found) == len(bkeys):
                    break
                tail = buf[-width:]
    except OSError:
        return set()
    return found


def _file_has_ref_boundary(fpath, keys):
    """核对文件内是否按路径边界出现了任一关键字，防止 proc/out 误中 proc/out2（右侧允许 / 以匹配其下文件引用）。"""
    return bool(_file_matched_keys(fpath, keys, stop_on_first=True))


def split_ref_hits(hits):
    """引用命中 → (消费者, 历史记录)。消费者 = 脚本、Skill/Agent 指令、README、非快照类配置。"""
    active, history = [], []
    for h in hits or []:
        (history if HISTORY_REF_RX.search(h) else active).append(h)
    return active, history
_BK = LOCAL["offdisk_backup"] or {}
BACKUP_LABEL = _BK.get("label") or "盘外备份"
BACKUP_STATE = _ex(_BK.get("state"))
BACKUP_LOGS = tuple(_ex(g) for g in _BK.get("logs") or ())
CLEANUP_LOG = _ex(LOCAL["cleanup_log"])
_BACKUP = {}


def backup_state():
    """只读加载盘外备份台账一次并缓存（键为工作区相对路径；原来每项都重读几万项 JSON，是耗时来源之一）。"""
    if "st" not in _BACKUP:
        try:
            st = json.load(open(BACKUP_STATE, encoding="utf-8"))
            _BACKUP["st"] = st
            _BACKUP["keys"] = sorted(st)
        except Exception:  # noqa: BLE001
            _BACKUP["st"], _BACKUP["keys"] = None, []
    return _BACKUP["st"]


def backup_count(rel):
    """台账里以 rel 为前缀（或恰为 rel）的项数；二分查找，O(log n)。"""
    keys = _BACKUP.get("keys") or []
    pre = rel.rstrip("/") + "/"
    i = bisect.bisect_left(keys, pre)
    n = 0
    while i < len(keys) and keys[i].startswith(pre):
        n += 1; i += 1
    return n + (1 if rel.rstrip("/") in (_BACKUP.get("st") or {}) else 0)


def backup_failures(limit=50):
    """只读解析备份日志里的最终失败项（“重试 N/N … ：路径：错误”）和最近一次汇总行。不碰备份脚本与状态文件。"""
    logs = sorted(x for g in BACKUP_LOGS for x in glob.glob(g))
    out = []
    for lg in logs:
        if not os.path.isfile(lg):
            continue
        fails, summary = {}, None
        try:
            for ln in open(lg, encoding="utf-8", errors="replace"):
                m = re.match(r"重试 (\d+)/(\d+)（[^）]*）：(.+?)：(.*)$", ln.strip())
                if m and m.group(1) == m.group(2):
                    fails[m.group(3)] = m.group(4)[:160]
                if "汇总" in ln and "失败" in ln:
                    summary = ln.strip()[:200]
        except OSError:
            continue
        out.append({"log": lg, "summary": summary,
                    "failed": [{"path": p, "error": e} for p, e in list(fails.items())[:limit]]})
    return out


def is_production(path):
    """红线 1：生产目录默认受保护（只展示，不进任何可删档）。"""
    for g in PRODUCTION_GLOBS:
        for root in glob.glob(g):
            if path == root or path.startswith(root.rstrip("/") + "/"):
                return root
    return None


# 引用扫描剪枝规则：不碰已跟踪目录与嵌套忽略脚本，只跳过 universal 构建/依赖/模拟器目录与忽略区内的多目录影子副本。
REF_ALWAYS_PRUNE_DIRS = (
    ".git", "node_modules", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
    ".gradle", "oh_modules", ".hvigor", "DerivedData", "Pods",
)
REF_ALWAYS_PRUNE_PATTERNS = ("*.avd", ".venv*")
REF_IGNORED_PRUNE_DIRS = (
    "dist", "public", "www", "snapshot", "gradle",
    ".astro", ".vite", ".next", ".nuxt", ".turbo", ".cache", ".venv", "venv",
)
REF_IGNORED_BUILD_SUBDIRS = (
    "build/intermediates", "build/outputs", "build/generated", "build/default", "build/tmp",
)
REF_SHADOW_MAX_DEPTH = 7
_REF_IGNORE_CACHE = {}
_REF_IGNORE_TTL = 30.0


def _escape_ignore_seg(seg):
    out = []
    for i, ch in enumerate(seg):
        if ch in "\\[]*?" or (i == 0 and ch in "#!"):
            out.append("\\" + ch)
        else:
            out.append(ch)
    return "".join(out)


def _escape_ignore_rel(rel):
    parts = [p for p in rel.replace("\\", "/").split("/") if p and p != "."]
    return "/".join(_escape_ignore_seg(p) for p in parts)


def _join_rg_path(root, rel):
    if not rel:
        return rel
    if os.path.isabs(rel):
        return rel
    if rel.startswith("./"):
        rel = rel[2:]
    return os.path.join(root, rel)


def _ref_root_stamp(real_root):
    def mt(p):
        try:
            return os.stat(p).st_mtime_ns
        except OSError:
            return 0
    return (mt(real_root), mt(os.path.join(real_root, ".gitignore")), mt(os.path.join(real_root, ".git", "HEAD")))


def _tracked_direct_children(repo_dir):
    """返回 {顶层目录名: {直属已跟踪子项名}}；无提交或非 Git 仓库返回空 dict。"""
    try:
        p = subprocess.run(["git", "-C", repo_dir, "ls-files", "-z"], capture_output=True, timeout=30)
    except (subprocess.TimeoutExpired, OSError):
        return {}
    if p.returncode != 0:
        return {}
    children = collections.defaultdict(set)
    for raw in p.stdout.split(b"\0"):
        if not raw:
            continue
        parts = raw.decode("utf-8", "surrogateescape").split("/", 2)
        if len(parts) >= 2:
            children[parts[0]].add(parts[1])
    return dict(children)


def _has_tracked_child(dir_path, expected):
    if not expected:
        return False
    try:
        with os.scandir(dir_path) as it:
            for e in it:
                if e.name in expected:
                    return True
    except OSError:
        return False
    return False


def ref_ignore_lines(root, extra_exclude_rels=()):
    """为 rg --no-ignore --ignore-file（cwd=root, target='.'）生成剪枝规则。
    1. 全局只跳通用依赖/缓存/模拟器目录（不含手写脚本）；
    2. 仅在 Git 顶层忽略目录内跳过构建输出目录，不碰已跟踪目录下的同名 dist/public；
    3. 在忽略目录内识别与仓库顶层多目录结构及直属子项吻合的影子副本，只跳过吻合子目录，保留旁路脚本。"""
    real_root = os.path.realpath(root)
    now = time.monotonic()
    stamp = _ref_root_stamp(real_root)
    cached = _REF_IGNORE_CACHE.get(real_root)
    if cached and (now - cached[0]) < _REF_IGNORE_TTL and cached[1] == stamp:
        lines = list(cached[2])
    else:
        lines = [d + "/" for d in REF_ALWAYS_PRUNE_DIRS] + [p + "/" for p in REF_ALWAYS_PRUNE_PATTERNS]
        rc, top_out, _ = run(["git", "-C", real_root, "rev-parse", "--show-toplevel"], timeout=10)
        if rc == 0 and top_out.strip():
            real_top = os.path.realpath(top_out.strip())
            tracked_repo_children = _tracked_direct_children(real_top)
            tracked_here = (set(tracked_repo_children) if real_top == real_root
                            else set(_tracked_direct_children(real_root)))
            try:
                direct_dirs = [e.name for e in os.scandir(real_root)
                               if e.is_dir(follow_symlinks=False) and e.name != ".git"]
            except OSError:
                direct_dirs = []
            ign_top = []
            if direct_dirs:
                try:
                    p_ig = subprocess.run(["git", "-C", real_root, "check-ignore", "--stdin"],
                                          input="\n".join(direct_dirs) + "\n",
                                          text=True, capture_output=True, timeout=30)
                    if p_ig.returncode in (0, 1):
                        ign_top = sorted({l for l in p_ig.stdout.splitlines() if l and l not in tracked_here})
                except (subprocess.TimeoutExpired, OSError):
                    ign_top = []
            for t in ign_top:
                et = _escape_ignore_rel(t)
                for a in REF_IGNORED_PRUNE_DIRS:
                    lines.append("/%s/**/%s/" % (et, a))
                for b in REF_IGNORED_BUILD_SUBDIRS:
                    lines.append("/%s/**/%s/" % (et, b))
            walk_skip = set(REF_ALWAYS_PRUNE_DIRS) | set(REF_IGNORED_PRUNE_DIRS)
            if len(tracked_repo_children) >= 2 and ign_top:
                tracked_top = set(tracked_repo_children)
                shadows = []
                for top_name in ign_top:
                    if top_name in walk_skip or top_name.endswith(".avd") or top_name.startswith(".venv"):
                        continue
                    stack = [(os.path.join(real_root, top_name), 1)]
                    while stack:
                        cur, depth = stack.pop()
                        if depth > REF_SHADOW_MAX_DEPTH:
                            continue
                        try:
                            with os.scandir(cur) as it:
                                subs = [e for e in it if e.is_dir(follow_symlinks=False)]
                        except OSError:
                            continue
                        ov = [e for e in subs if e.name in tracked_top]
                        confirmed = ([e for e in ov if _has_tracked_child(e.path, tracked_repo_children[e.name])]
                                     if len(ov) >= 2 else [])
                        if len(confirmed) < 2:
                            confirmed = []
                        confirmed_names = {e.name for e in confirmed}
                        for e in confirmed:
                            shadows.append("/%s/" % _escape_ignore_rel(os.path.relpath(e.path, real_root)))
                        for e in subs:
                            if (e.name in confirmed_names or e.name in walk_skip
                                    or e.name.endswith(".avd") or e.name.startswith(".venv")):
                                continue
                            stack.append((e.path, depth + 1))
                lines.extend(sorted(set(shadows)))
        _REF_IGNORE_CACHE[real_root] = (now, stamp, tuple(lines))
    for rel in extra_exclude_rels or ():
        er = _escape_ignore_rel(rel)
        if er:
            lines.append("/%s/" % er)
    return lines


def write_ref_ignore_file(root, extra_exclude_rels=()):
    fd, path = tempfile.mkstemp(prefix="disk-cleanup-rg-", suffix=".ignore")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write("\n".join(ref_ignore_lines(root, extra_exclude_rels)) + "\n")
    return path


def ledger_registered(path, timeout=30):
    """红线 1：路径名或父级相对片段出现在任一登记文件（如制作台账 sqlite）→ 视为登记在册。
    短/通用目录名（如 dl、v4）改搜两级后缀或相对路径，避免二进制表误中。"""
    p = path.rstrip("/") or path
    base = os.path.basename(p)
    if not base or not LEDGER_GLOBS or not os.path.isdir(COWORK):
        return []
    if len(base) >= 8 and base.lower() not in GENERIC_REF_BASENAMES:
        needle = base
    elif p.startswith(COWORK + "/"):
        needle = os.path.relpath(p, COWORK)
    else:
        parent = os.path.basename(os.path.dirname(p))
        needle = (parent + "/" + base) if parent else base
    if len(needle) < 4:
        return []
    igf = write_ref_ignore_file(COWORK)
    try:
        cmd = ["rg", "-l", "-a", "-F", "--no-ignore", "--hidden", "--ignore-file", igf]
        for g in LEDGER_GLOBS:
            cmd += ["-g", g]
        rc, out, _ = run(cmd + ["-e", needle, "--", "."], timeout=timeout, cwd=COWORK)
    finally:
        try:
            os.remove(igf)
        except OSError:
            pass
    return [_join_rg_path(COWORK, l) for l in out.splitlines() if l]


_REF_CACHE = {}


def prefetch_refs(paths, timeout=180, precomputed_doc_hits=None):
    """性能：把所有候选的引用检查合成一次 rg（--null -o -F -f 模式文件），结果按关键字与路径边界回填缓存。
    语义与 reference_hits 相同（只读）；超时则不填缓存，逐项回退。
    precomputed_doc_hits 可选：{绝对文件路径: {命中字面串}}，由上层合并扫描后直接复用来避免重复扫工作区。"""
    paths = [p for p in paths if p and p.startswith(COWORK + "/")]
    if not paths or not os.path.isdir(COWORK):
        return
    keymap = {}
    path_keys_map = {}
    for p in paths:
        ks = _ref_keys(p)
        path_keys_map[p] = ks
        for k in ks:
            keymap.setdefault(k, set()).add(p)
    if not keymap:
        return
    igf = write_ref_ignore_file(COWORK)
    rc, out = 0, ""
    rc2, out2 = 0, ""
    try:
        if precomputed_doc_hits is None:
            fd, pf = tempfile.mkstemp(prefix="triage-ref-patterns-", suffix=".txt")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write("\n".join(sorted(keymap)) + "\n")
                cmd = ["rg", "--null", "-o", "-F", "-H", "--no-line-number", "--no-ignore", "--hidden",
                       "--max-filesize", "8M", "--ignore-file", igf]
                for g in REF_DOC_GLOBS:
                    cmd += ["-g", g]
                rc, out, _ = run(cmd + ["-f", pf, "--", "."], timeout=timeout, cwd=COWORK)
            finally:
                try:
                    os.remove(pf)
                except OSError:
                    pass
        if LEDGER_GLOBS:
            lkeys = sorted({k for p in paths for k in _ref_keys(p) if "/" in k or (len(k) >= 8 and k.lower() not in GENERIC_REF_BASENAMES)})
            if lkeys:
                lfd, lpf = tempfile.mkstemp(prefix="triage-ledger-patterns-", suffix=".txt")
                try:
                    with os.fdopen(lfd, "w", encoding="utf-8") as fh:
                        fh.write("\n".join(lkeys) + "\n")
                    lcmd = ["rg", "--null", "-o", "-a", "-F", "-H", "--no-line-number", "--no-ignore", "--hidden",
                            "--ignore-file", igf]
                    for g in LEDGER_GLOBS:
                        lcmd += ["-g", g]
                    rc2, out2, _ = run(lcmd + ["-f", lpf, "--", "."], timeout=timeout, cwd=COWORK)
                finally:
                    try:
                        os.remove(lpf)
                    except OSError:
                        pass
    finally:
        try:
            os.remove(igf)
        except OSError:
            pass
    if rc in (124, 127) or rc2 in (124, 127):
        return
    text_hits = {p: set() for p in paths}
    ledger_hits = {p: set() for p in paths}
    raw_doc_by_file = {}
    if precomputed_doc_hits is not None:
        raw_doc_by_file = precomputed_doc_hits
    else:
        for ln in out.splitlines():
            fpath, sep, key = ln.partition("\0")
            if sep and fpath:
                raw_doc_by_file.setdefault(_join_rg_path(COWORK, fpath), set()).add(key)
    all_raw = {rk for rks in raw_doc_by_file.values() for rk in rks}
    all_keys = list(keymap.keys())
    rk_to_keys = {rk: [k for k in all_keys if rk in k or k in rk] for rk in all_raw}
    for fpath, rks in raw_doc_by_file.items():
        for rk in rks:
            for k in rk_to_keys.get(rk, ()):
                for p in keymap.get(k, ()):
                    if not fpath.startswith(p.rstrip("/") + "/"):
                        text_hits[p].add(fpath)
    for ln in out2.splitlines():
        fpath, sep, key = ln.partition("\0")
        if not sep or not fpath:
            continue
        fpath = _join_rg_path(COWORK, fpath)
        for k in (key,) if key in keymap else [kk for kk in all_keys if key in kk or kk in key]:
            for p in keymap.get(k, ()):
                if not fpath.startswith(p.rstrip("/") + "/"):
                    ledger_hits[p].add(fpath)
    file_to_ps = {}
    for p, fs in text_hits.items():
        for f in fs:
            if HISTORY_REF_RX.search(f):
                ledger_hits[p].add(f)
            else:
                file_to_ps.setdefault(f, set()).add(p)
    verified_by_p = {p: set() for p in paths}
    for f, ps in file_to_ps.items():
        cand_keys = sorted({k for p in ps for k in path_keys_map[p]})
        matched = _file_matched_keys(f, cand_keys)
        for p in ps:
            if any(k in matched for k in path_keys_map[p]):
                verified_by_p[p].add(f)
    for p in paths:
        _REF_CACHE[p] = sorted(verified_by_p[p] | ledger_hits[p])


def reference_hits(path, timeout=60):
    if path in _REF_CACHE:
        return _REF_CACHE[path]
    """红线 2：在工作区的 AGENTS.md / README*.md / *.json 台账、脚本与 Skill 指令里搜有效关键字（rg -l -F）。
    返回命中文件列表；超时返回 None（= 引用未查，按“引用、问用户”处理）。"""
    p = path.rstrip("/") or path
    base = os.path.basename(p)
    if not os.path.isdir(COWORK) or not base:
        return []
    keys = _ref_keys(p)
    if not keys:
        return []
    extra = (os.path.relpath(p, COWORK),) if p.startswith(COWORK + "/") and os.path.isdir(p) else ()
    igf = write_ref_ignore_file(COWORK, extra_exclude_rels=extra)
    try:
        cmd = ["rg", "-l", "-F", "--no-ignore", "--hidden", "--max-filesize", "8M", "--ignore-file", igf]
        for g in REF_DOC_GLOBS:
            cmd += ["-g", g]
        for k in keys:
            cmd += ["-e", k]
        rc, out, _ = run(cmd + ["--", "."], timeout=timeout, cwd=COWORK)
    finally:
        try:
            os.remove(igf)
        except OSError:
            pass
    if rc in (124, 127):
        return None
    hits = [f for l in out.splitlines() if l
            for f in (_join_rg_path(COWORK, l),)
            if not f.startswith(p + "/") and _file_has_ref_boundary(f, keys)]
    return hits + ledger_registered(p)


def backup_status(path):
    """红线 4：只有盘外备份才算“可恢复”。盘外备份台账（本机配置 offdisk_backup.state）的键是工作区相对路径。
    同盘存档（cleanup-archive 等）不算备份。外接盘归档无法自动确认，返回“未确认”。"""
    if not BACKUP_STATE:
        return "未确认（未配置盘外备份台账）"
    if not path.startswith(COWORK + "/"):
        return "未确认（不在工作区，%s台账不覆盖）" % BACKUP_LABEL
    rel = os.path.relpath(path, COWORK).rstrip("/")
    if backup_state() is None:
        return "未确认（读不到%s台账）" % BACKUP_LABEL
    n = backup_count(rel)
    fl = [f["path"] for g in (_BACKUP.get("fails") or []) for f in g["failed"] if f["path"].startswith(rel + "/")]
    if fl:
        return "%s %d 项，但有 %d 个上传失败（如 %s）" % (BACKUP_LABEL, n, len(fl), fl[0][-60:])
    return ("%s %d 项（不保证完整，删前仍需核对）" % (BACKUP_LABEL, n)) if n else "无盘外备份（同盘存档不算备份）"


def apply_red_lines(items):
    """把候选项拆成：保持原档 / protected-production / referenced-ask。纯只读。"""
    keep, prod, refd = [], [], []
    prefetch_refs([x.get("path") for x in items if not is_production(x.get("path") or "")])
    for x in items:
        p = x.get("path") or ""
        root = is_production(p)
        if root:
            x["red_line"] = "生产目录（%s）默认保护" % tilde(root)
            x["backup"] = backup_status(p)
            prod.append(x); continue
        if p.startswith(COWORK + "/"):
            h = reference_hits(p)
            active, history = split_ref_hits(h)
            if history:
                x["history_refs"] = len(history)
                x["history_ref_samples"] = [tilde(f) for f in history[:3]]
            if h is None or active:
                x["red_line"] = "引用未查完（超时）" if h is None else "被引用（消费者）：" + "，".join(tilde(f) for f in active[:5])
                x["backup"] = backup_status(p)
                refd.append(x); continue
            x["backup"] = backup_status(p)
        keep.append(x)
    return keep, prod, refd


# tier1 白名单：可再生缓存（类别 → glob 列表 → 说明 → 静默期小时）
# 实际静默期 = max(--quiet-hours 默认 6, 类别阈值)，取较严者。
TIER1 = [
    ("node 编译缓存", [TMP + "/node-compile-cache"], "Node 自动重建", 24),
    ("pytest 临时目录", [TMP + "/pytest-of-*"], "pytest 每次运行重建", None),
    ("视频渲染缓存", [TMP + "/hyperframes-extract-cache*"], "抽帧缓存，渲染时重建", 24),
    ("视频渲染缓存", [TMP + "/c7-input*"], "渲染输入缓存，渲染时重建", None),
    ("Chrome 代码签名克隆", [XDIR + "/com.google.Chrome.code_sign_clone"], "Chrome 更新后的启动克隆；仅未对应运行中进程且满 1 小时的残留可清", None),
    ("Homebrew 缓存", [HOME + "/Library/Caches/Homebrew"], "旧版本下载包；用原生命令", None),
    ("npx 缓存", [HOME + "/.npm/_npx"], "npx 临时安装，下次运行重装", None),
    ("npm 缓存", [HOME + "/.npm/_cacache"], "npm 重新下载；用原生命令清理", None),
    ("uv 缓存", [HOME + "/.cache/uv"], "用原生命令 `uv cache clean`", None),
    ("pip 缓存", [HOME + "/.cache/pip", HOME + "/Library/Caches/pip"], "用原生命令 `pip cache purge`", None),
    ("Codex 运行时安装残留", [HOME + "/.cache/codex-runtimes/codex-runtime-install-*"], "已有 codex-primary-runtime 时为安装中间目录", None),
    ("Gradle 缓存", [HOME + "/.gradle/caches"], "构建时重新下载", None),
    ("bun 缓存", [HOME + "/.bun/install/cache"], "重新下载", None),
    ("应用缓存 Library/Caches", [HOME + "/Library/Caches/*"], "应用缓存，关闭应用后可再生；com.apple.* 不列", 24),
    ("Orca 更新包与浏览器缓存",
     [HOME + "/Library/Caches/orca-updater",
      HOME + "/Library/Application Support/orca/Cache",
      HOME + "/Library/Application Support/orca/Code Cache",
      HOME + "/Library/Application Support/orca/GPUCache",
      HOME + "/Library/Application Support/orca/GraphiteDawnCache",
      HOME + "/Library/Application Support/orca/DawnGraphiteCache",
      HOME + "/Library/Application Support/orca/DawnWebGPUCache"],
     "Orca 自动更新下载包与内置浏览器/GPU 缓存，退出后可再生", 24),
    ("Antigravity 临时媒体缓存 (.tempmediaStorage)",
     [HOME + "/.gemini/antigravity-cli/brain/*/.tempmediaStorage",
      HOME + "/Library/Application Support/orca/agy-sessions/*/brain/*/.tempmediaStorage"],
     "Antigravity 读取音视频/图片时生成的临时解码缓存（非原始素材与对话正文）；仅清理无打开句柄且满静默期的已结束会话", 24),
    ("清理 Skill 旧运行目录", [HOME + "/.sansheng/disk-cleanup/runs/*", HOME + "/.sansheng/disk-cleanup/investigations/*",
                         "/tmp/sansheng-disk-cleanup-ro/runs/*", "/tmp/sansheng-triage/*"],
     "本 Skill 历次扫描/调查的旧运行目录；保护配置在 profile.json，本机配置在 triage-local.json，清理日志在 cleanup-log.md", 168),
]
# 本机经验回流：清理中新认出的位置写进本机配置，下次体检直接认识（不进公开仓）
for _e in LOCAL.get("extra_tier1") or []:
    if _e.get("category") and _e.get("globs"):
        TIER1.append((_e["category"], [os.path.expanduser(g) for g in _e["globs"]],
                      _e.get("note") or "本机配置登记的可再生缓存", _e.get("quiet_hours")))
CHROME_CLONE_ROOT = XDIR + "/com.google.Chrome.code_sign_clone"


def _etime_seconds(s):
    """ps etime：[[dd-]hh:]mm:ss → 秒（与语言环境无关）。"""
    days, _, rest = s.strip().rpartition("-")
    parts = [int(x) for x in rest.split(":")]
    while len(parts) < 3:
        parts.insert(0, 0)
    return (int(days) if days else 0) * 86400 + parts[0] * 3600 + parts[1] * 60 + parts[2]


def chrome_main_starts(ps_output=None, now=None):
    """运行中的 Chrome 主进程（非 Helper）启动时刻列表。每个主进程启动时会建一份 code_sign_clone。"""
    if ps_output is None:
        rc, out, _ = run(["ps", "-axo", "etime=,command="], timeout=20)
        if rc != 0:
            return None
        ps_output = out
    now = time.time() if now is None else now
    out = []
    for ln in ps_output.splitlines():
        et, _, cmd = ln.strip().partition(" ")
        if "/Contents/MacOS/Google Chrome" in cmd and "Helper" not in cmd.split(" --")[0]:
            try:
                out.append(now - _etime_seconds(et))
            except ValueError:
                continue
    return out


def matches_running(birthtime, starts, slack=180):
    """克隆创建时刻与某个运行中 Chrome 主进程的启动时刻相差不到 slack 秒 → 视为该进程的在用克隆。"""
    return any(abs(birthtime - s) <= slack for s in starts)


def chrome_starts():
    return chrome_main_starts()


def clone_birthtime(p):
    try:
        return os.stat(p).st_birthtime
    except (OSError, AttributeError):
        return None


def held_summary(held):
    """子项全部保留时的父项原因：按子项真实理由计数（父目录 mtime/打开文件只是表象）。"""
    reasons = collections.Counter(h.get("reason") or "在用" for h in held)
    return "逐份判断：" + "；".join("%d 份%s" % (n, r) for r, n in reasons.items())


def split_children(ctx, it, hrs, min_bytes, starts=None):
    """整目录因“有 1 个打开文件 / 有写入”被整体判在用时，拆到子项逐个判，闲置子项照常放行。"""
    p = it["path"]
    try:
        kids = [os.path.join(p, n) for n in sorted(os.listdir(p))]
    except OSError:
        return [], []
    ok, held = [], []
    for k in kids:
        if os.path.islink(k) or not os.path.isdir(k):
            continue
        b = ctx.size(k) or 0
        if b < min_bytes:
            continue
        row = {"category": it["category"] + "（子项）", "path": k, "bytes": b, "note": it["note"], "quiet_hours": hrs,
               "open": ctx.open_under(k), "app_running": None, "parent": p}
        if p == CHROME_CLONE_ROOT:
            birth = clone_birthtime(k)
            if starts is None or birth is None:
                row["reason"] = "读不到 Chrome 进程或克隆创建时间，保守保留"; held.append(row); continue
            if matches_running(birth, starts):
                row["reason"] = "对应运行中的 Chrome 进程（启动时刻与克隆创建时刻相差 ≤3 分钟）"; held.append(row); continue
            if time.time() - birth < 3600:
                row["reason"] = "创建不足 1 小时"; held.append(row); continue
            row["note"] = "运行中的 Chrome 对不上这份克隆（异常退出留下的残留）"
        why = ctx.keep_reason(k)
        rec = ctx.recent_write(k, hrs) if p != CHROME_CLONE_ROOT else False
        if why:
            row["reason"] = why
        elif row["open"] is None or rec is None:
            row["reason"] = "信号不全"
        elif row["open"]:
            row["reason"] = "有 %d 个打开文件（在用）" % row["open"]
        elif rec:
            row["reason"] = "%g 小时内有写入（在用）" % hrs
        if row.get("reason"):
            held.append(row); continue
        row["last_write"] = ctx.last_write(k)
        chk, cmd = tier1_commands(it["category"], k)
        row["check_command"] = chk.replace("%MIN%", str(int(hrs * 60)))
        row["command"] = "/usr/bin/find -x %s -delete" % shlex.quote(k)
        ok.append(row)
    return ok, held
SKIP_IN_GENERIC_CACHES = ("pip", "Homebrew")   # 已有专门类别


def effective_hours(default_hours, card_hours):
    """第1档统一规则：默认静默期与类别阈值取较严（更长）者。"""
    return max(float(default_hours), float(card_hours or 0))


def tier1_commands(cat, path):
    """返回 (检查命令, 删除命令)。两条独立命令；删除命令绝不是裸 rm -rf。"""
    q = shlex.quote(path)
    check = "/usr/bin/find -x %s -type f -mmin -%%MIN%% ! -name .DS_Store -print -quit   # 无输出 = 静默期无写入" % q
    if cat in NATIVE_CMD:
        return check, NATIVE_CMD[cat]
    return check, "/usr/bin/find -x %s -mindepth 1 -delete" % q


def running_apps():
    rc, out, _ = run(["ps", "-axo", "comm="], timeout=10)
    return [l.strip() for l in out.splitlines() if l.strip()]


def app_running_for(path, procs):
    """path 对应的 App 若在运行，返回 App 名；否则 None。"""
    for prx, name, crx in APP_RULES:
        if re.search(prx, path, re.I) and any(re.search(crx, c) for c in procs):
            return name
    return None


def growth_gap_note(gap):
    """增长对账：差额 = df 变化 − 已列增长。负 → 已列增长之外有删除抵消；正 → 小增长与未扫区域。"""
    if gap is None:
        return "无可比基线"
    if gap < 0:
        return "差额为负：已列增长之外有删除/清理抵消了约 %s" % human(-gap)
    if gap > 0:
        return "差额为正：低于阈值的零碎增长 + 未扫到/无权限区域，约 %s" % human(gap)
    return "差额为 0"


def display(p):
    """报告显示用：$TMPDIR 缩写、家目录 ~、URL 编码段解码。"""
    t = TMP.rstrip("/")
    if p == t or p.startswith(t + "/"):
        p = "$TMPDIR" + p[len(t):]
    elif p.startswith(HOME + "/"):
        p = "~" + p[len(HOME):]
    if "%" in p:
        p = re.sub(r"/{2,}", "/", unquote(p))   # Grok 会话目录名是 URL 编码的绝对路径，解码后会出现 //
    return p


def denied_top(denied, n=10):
    """无权限位置按目录归类（家目录下取两级）的 Top N。"""
    cnt = {}
    for ln in denied:
        m = re.search(r"(/\S.*?): (Permission denied|Operation not permitted)", ln)
        if not m:
            continue
        p = m.group(1).strip("'\u2018\u2019\"")
        if p.startswith(HOME + "/"):
            parts = p[len(HOME) + 1:].split("/")
            key = "~/" + "/".join(parts[:2])
        else:
            key = "/".join(p.split("/")[:4])
        cnt[key] = cnt.get(key, 0) + 1
    return sorted(cnt.items(), key=lambda x: -x[1])[:n]


# 本机 PATH 里的 find 可能是 GNU findutils（不认 -x，报 unknown predicate、rc=1、输出为空），-x 一律走系统自带的 BSD find
BSD_FIND = "/usr/bin/find"


def run(cmd, timeout=60, cwd=None):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, cwd=cwd)
        return p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        return 124, "", "timeout"
    except OSError as e:
        return 127, "", str(e)


def human(b):
    """GiB 口径（1024 进制）。"""
    if b is None:
        return "?"
    for u in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(b) < 1024 or u == "TiB":
            return ("%.1f %s" % (b, u)) if u in ("GiB", "TiB") else ("%d %s" % (b, u))
        b /= 1024.0


def tilde(p):
    return display(p)


class Ctx:
    def __init__(self, args):
        self.args = args
        self.t0 = time.monotonic()
        self.phase = {}
        self.denied = []
        self.sizes = {}
        self.open = []
        self.profile = None
        if protect:
            try:
                self.profile = protect.load_profile()
            except Exception:  # noqa: BLE001
                self.profile = None

    def mark(self, name, t):
        self.phase[name] = round(time.monotonic() - t, 1)

    # ---- 便宜信号 ----
    def snapshot_lsof(self):
        rc, out, _ = run(["lsof", "-nP", "-w", "-Fpcn"], timeout=90)
        holders, pid, cmd = {}, None, ""
        for ln in out.splitlines():
            if ln.startswith("p"):
                pid, cmd = ln[1:], ""
            elif ln.startswith("c"):
                cmd = ln[1:]
            elif ln.startswith("n/") and pid:
                holders.setdefault(ln[1:], set()).add((pid, cmd))
        self.holders = holders
        self.open = sorted(holders)
        self.lsof_ok = rc in (0, 1) and bool(self.open)
        self._argv = {}

    def who_uses(self, path, limit=3):
        """(b) 持有该路径下文件的进程：[{pid, name, cmdline, files}]（来自 lsof 快照）。"""
        if not getattr(self, "lsof_ok", False):
            return []
        pre = path.rstrip("/") + "/"
        i = bisect.bisect_left(self.open, path)
        cnt = {}
        while i < len(self.open) and (self.open[i] == path or self.open[i].startswith(pre)):
            for pc in self.holders[self.open[i]]:
                cnt[pc] = cnt.get(pc, 0) + 1
            i += 1
        out = []
        for (pid, name), n in sorted(cnt.items(), key=lambda x: -x[1])[:limit]:
            if pid not in self._argv:
                _, a, _ = run(["ps", "-o", "command=", "-p", pid], timeout=5)
                self._argv[pid] = a.strip()[:200]
            out.append({"pid": int(pid), "name": name, "cmdline": self._argv[pid], "files": n})
        return out

    def last_write(self, path):
        """(b) 最近写入时间（目录树内最新 mtime 的文件，忽略 .DS_Store；45s 封顶）。"""
        rc, out, _ = run(["find", path, "-xdev", "-type", "f", "!", "-name", ".DS_Store",
                          "-exec", STAT, "-f", "%m %N", "{}", "+"], timeout=45)
        best = None
        for ln in out.splitlines():
            t, _, f = ln.partition(" ")
            try:
                t = int(t)
            except ValueError:
                continue
            if best is None or t > best[0]:
                best = (t, f)
        if not best:
            # find 失败（权限拒绝、路径消失）且无输出 ≠ “没有写入”：标记未查，调用方显示“未查”
            return {"time": None, "file": "", "partial": False, "unchecked": True} if rc != 0 else None
        return {"time": datetime.fromtimestamp(best[0]).astimezone().isoformat(timespec="minutes"),
                "file": best[1], "partial": rc == 124}

    def open_under(self, path):
        pre = path.rstrip("/") + "/"
        i = bisect.bisect_left(self.open, path)
        n = 0
        while i < len(self.open) and (self.open[i] == path or self.open[i].startswith(pre)):
            n += 1
            i += 1
        return n if self.lsof_ok else None

    def recent_write(self, path, hours=None):
        """静默期内是否有真实文件写入（忽略 .DS_Store / *.lock / index）。返回 True/False/None(未查：超时或 find 失败)。"""
        mins = int((hours or self.args.quiet_hours) * 60)
        rc, out, err = run(["find", path, "-xdev", "-type", "f", "-mmin", "-%d" % mins,
                            "!", "-name", ".DS_Store", "!", "-name", "*.lock", "!", "-name", "index", "-print", "-quit"],
                           timeout=45)
        if out.strip():
            return True
        # rc≠0 且无输出（超时、权限拒绝、路径消失）= 没查成，不能当“静默期内无写入”；返回 None（未查）
        return None if rc != 0 else False

    def size(self, path):
        if path in self.sizes:
            return self.sizes[path]
        rc, out, _ = run(["du", "-xsk", path], timeout=300)
        try:
            v = int(out.split()[0]) * 1024
        except (IndexError, ValueError):
            v = None
        self.sizes[path] = v
        return v

    def keep_reason(self, path):
        for frag in HARD_KEEP:
            if frag in path:
                return "硬保护：路径含 “%s”" % frag
        if protect and self.profile is not None:
            try:
                r = protect.protected_reason(path, self.profile)
                if r:
                    return "profile 保护：" + str(r)
            except Exception:  # noqa: BLE001
                pass
        return None


RENDERING_UNCHECKED = []   # 最近一次 rendering_dirs 中 find 失败、未能确认的目录


def rendering_dirs(minutes=10, timeout=30):
    """“在渲染/波动”：生产目录下（取到第 3 层）最近 N 分钟有真实写入的目录。只读、每目录 -quit 早停。"""
    out = []
    cands = []
    for g in PRODUCTION_GLOBS:
        for root in glob.glob(g):
            for d in glob.glob(root.rstrip("/") + "/*/*") + glob.glob(root.rstrip("/") + "/*/*/*"):
                if os.path.isdir(d) and not os.path.islink(d):
                    cands.append(d)
    def chk(d):
        rc, o, _ = run(["find", d, "-xdev", "-type", "f", "-mmin", "-%d" % minutes, "!", "-name", ".DS_Store", "-print", "-quit"], timeout=timeout)
        if o.strip():
            return d
        if rc != 0:
            unchecked.append(d)   # 没查成：保守按“可能在渲染”处理，同时记入未查清单
            return d
        return None
    unchecked = []
    with ThreadPoolExecutor(8) as ex:
        hit = [d for d in ex.map(chk, cands) if d]
    RENDERING_UNCHECKED[:] = sorted(unchecked)
    # 只保留最深的命中（父目录命中多半因为子目录）
    for d in sorted(hit, key=len, reverse=True):
        if not any(o.startswith(d + "/") for o in out):
            out.append(d)
    return sorted(out)


def under_any(p, roots):
    return any(p == r or p.startswith(r + "/") or r.startswith(p + "/") for r in roots)


ARCHIVE_CACHE = os.path.join(TMP, "sansheng-triage-archive-cache")


def tgz_first_member(t, timeout=20):
    """只读 tgz 开头即可拿到顶层目录名：读到第一行就结束 tar，不解压整个包。"""
    try:
        p = subprocess.Popen(["tar", "-tzf", t], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        line = p.stdout.readline().strip()
        p.kill(); p.wait(timeout=timeout)
        return line
    except Exception:  # noqa: BLE001
        return ""


def tgz_members(t, timeout):
    """完整成员清单（解压流，慢）；按 路径+大小+mtime 缓存到 $TMPDIR，第二次起秒回。"""
    st = os.stat(t)
    key = re.sub(r"[^0-9A-Za-z]+", "_", "%s_%d_%d" % (t[-80:], st.st_size, int(st.st_mtime)))
    cf = os.path.join(ARCHIVE_CACHE, key + ".json")
    try:
        return json.load(open(cf, encoding="utf-8"))
    except (OSError, ValueError):
        pass
    rc, out, _ = run(["tar", "-tvzf", t], timeout=timeout)
    if rc:
        return None
    members = {}
    for ln in out.splitlines():
        f = ln.split(None, 8)
        if len(f) == 9 and not f[0].startswith("d"):
            try:
                members[f[8]] = int(f[4])
            except ValueError:
                pass
    try:
        os.makedirs(ARCHIVE_CACHE, exist_ok=True)
        json.dump(members, open(cf, "w", encoding="utf-8"), ensure_ascii=False)
    except OSError:
        pass
    return members


_DIR_INDEX = {}


def dir_index(timeout=120):
    """工作区 5 层内的目录名 → 第一个路径。整轮只建一次（第三轮根因 7：原来每个 tgz 各跑一次 find，
    每次最长 60 秒，26 个包占了 triage 总耗时 592 秒里的 350 秒）。
    find 失败（rc≠0 或超时）不当成“没找到”：记入 dir_index_unchecked()，调用方在报告里标“未查”；
    已找到的目录名仍可用（部分输出里的命中是真实存在的）。"""
    if "idx" not in _DIR_INDEX:
        rc, out, err = run([BSD_FIND, "-x", COWORK, "-maxdepth", "5", "-type", "d",
                          "(", "-name", ".git", "-o", "-name", "node_modules", "-o", "-name", "cleanup-archive-*", ")", "-prune",
                          "-o", "-type", "d", "-print"], timeout=timeout)
        idx = {}
        for ln in out.splitlines():
            idx.setdefault(os.path.basename(ln), ln)
        _DIR_INDEX["idx"] = idx
        _DIR_INDEX["unchecked"] = None if rc == 0 else ("超时" if rc == 124 else "find rc=%d %s" % (rc, (err or "").strip()[:80]))
    return _DIR_INDEX["idx"]


def dir_index_unchecked():
    """目录索引不完整的原因；None = 索引完整。先调用 dir_index() 才有值。"""
    return _DIR_INDEX.get("unchecked")


def offdisk_card(a):
    """同盘存档已有盘外副本（盘外备份台账同路径同大小）→ 给“本地可删”命令卡。只读生成，不执行。"""
    q = shlex.quote(a["path"])
    a["offdisk_ok"] = True
    a["check_command"] = "/usr/bin/stat -f %%z %s   # 应输出 %d（与%s台账记录的大小一致）" % (q, a["bytes"], BACKUP_LABEL)
    a["command"] = "/usr/bin/find -x %s -maxdepth 0 -type f -delete" % q
    return a


def archive_check(deep=False, timeout=180):
    """同盘存档 tgz：读成员清单（tar -tvzf，只读），对比原路径是否还在、文件数/字节是否一致，
    区分“唯一副本 / 重复件 / 部分重复（tgz 里有原路径已没有的文件）”，并给 tgz 自身的盘外备份状态。"""
    rows = []
    st = backup_state() or {}
    tgzs = {t for g in _under_work(LOCAL["same_disk_archive_globs"]) for t in glob.glob(g + "/**/*.tgz", recursive=True)}
    for t in sorted(tgzs):
        r = {"path": t, "bytes": os.path.getsize(t)}
        rel_t = os.path.relpath(t, COWORK)
        r["tgz_offdisk"] = rel_t in st and st[rel_t].get("size") == r["bytes"]
        r["tgz_backup"] = BACKUP_LABEL + ("已传" if r["tgz_offdisk"] else "有记录但大小不符" if rel_t in st else "无记录")
        first = tgz_first_member(t)
        tops = [first.split("/")[0]] if first else []
        r["top"] = tops
        # 原路径：盘外备份台账里含 “/<top>/” 的键推断父目录；退而在工作区 5 层内按名字找
        orig = None
        if tops:
            needle = "/" + tops[0] + "/"
            for k in _BACKUP.get("keys") or []:
                if needle in k and "cleanup-archive" not in k:
                    orig = os.path.join(COWORK, k[:k.index(needle)], tops[0]); break
            if not orig:
                orig = dir_index().get(tops[0])
        r["orig"] = orig
        if not orig and dir_index_unchecked():
            r["status"] = "原路径未查（目录索引 find 失败：%s；不能据此判为唯一副本，修好后重跑）" % dir_index_unchecked()
        elif not orig or not os.path.isdir(orig):
            r["status"] = "唯一副本（原路径不在；本机仅此一份，删前必须恢复或确认盘外完整）"
        elif not deep:
            r["status"] = "原路径在，但未逐文件比对（加 --archive-deep 用 tar -tvzf 对比；原目录可能已被改动/删减，不能直接当重复件删）"
        elif (members := tgz_members(t, timeout)) is None:
            r["status"] = "原路径在；tar 读取失败/超时，未比对"
        else:
            r["members"], r["member_bytes"] = len(members), sum(members.values())
            base = os.path.dirname(orig)
            missing = [m for m in members if not os.path.isfile(os.path.join(base, m))]
            ms = set(missing)
            diff = [m for m in members if m not in ms and os.path.getsize(os.path.join(base, m)) != members[m]]
            r["missing_files"], r["missing_bytes"] = len(missing), sum(members[m] for m in missing)
            r["size_diff"] = len(diff)
            r["missing_backup"] = sum(1 for m in missing if os.path.relpath(os.path.join(base, m), COWORK) not in st)
            r["missing_samples"] = missing[:5]
            if not missing and not diff:
                r["status"] = "重复件（原路径在，文件与大小一致）"
            else:
                r["status"] = "部分重复：tgz 里 %d 个文件（%s）原路径已没有、%d 个大小不同——不是纯重复，删 tgz 会丢本机唯一副本" % (
                    len(missing), human(r["missing_bytes"]), len(diff))
        if r["tgz_offdisk"]:
            offdisk_card(r)
        rows.append(r)
    return rows


def sampled_hash(p, chunk=1 << 20):
    """头/中/尾各 1MB 的抽样哈希：报告用，执行前由 clone_dedupe.py 全量 sha256 复核。"""
    import hashlib
    h = hashlib.blake2b()
    size = os.path.getsize(p)
    with open(p, "rb") as f:
        for off in (0, max(0, size // 2 - chunk // 2), max(0, size - chunk)):
            f.seek(off); h.update(f.read(chunk))
    return h.hexdigest()


def dup_roots(ctx):
    roots = [COWORK] if os.path.isdir(COWORK) else []
    for r in ((ctx.profile or {}).get("deliverable_roots") or []):
        r = os.path.realpath(os.path.expanduser(r if isinstance(r, str) else (r.get("path") or "")))
        if r and os.path.isdir(r) and not any(r == x or r.startswith(x + "/") for x in roots):
            roots.append(r)
    return roots


def dup_scan(ctx, min_mb=20, top=12):
    """第三轮根因 3：跨目录重复副本（成品库 / 交付 / 分发暂存 / 工作树 各一份，11-03 实测 42G）从未检测。
    这里按大小分组 + 抽样哈希给出名义重复量、已共享量（早就是克隆）与扣除后的可省量；处置用 clone_dedupe.py（APFS 克隆原地替换，不删路径）。"""
    import clone_dedupe as cd
    roots = dup_roots(ctx)
    if not roots:
        return None
    by = cd.collect(roots, int(min_mb * 2 ** 20))
    groups = []
    unknown_n = 0
    for size, ps in by.items():
        if len(ps) < 2:
            continue
        hs = {}
        for q in ps:
            try:
                hs.setdefault(sampled_hash(q), []).append(q)
            except OSError:
                pass
        for grp in hs.values():
            if len(grp) < 2:
                continue
            grp.sort(key=cd.keeper_rank)
            ino = os.stat(grp[0]).st_ino
            dups, shared = [], []
            for q in grp[1:]:
                if os.stat(q).st_ino == ino:
                    continue
                # 已与保留端共享物理块的（早就是 APFS 克隆）不算可省；取不到物理位置按未共享计、标“未知”
                st = cd.share_state(grp[0], q)
                (shared if st == "shared" else dups).append(q)
                if st == "unknown":
                    unknown_n += 1
            if dups or shared:
                groups.append({"size": size, "keep": grp[0], "dups": dups, "shared": shared})
    where = {}
    for g in groups:
        for q in g["dups"]:
            r = next((x for x in roots if q.startswith(x + "/")), "")
            k = "/".join(os.path.relpath(q, r).split("/")[:3]) if r else q
            where[k] = where.get(k, 0) + g["size"]
    shared_files = sum(len(g["shared"]) for g in groups)
    shared_bytes = sum(g["size"] * len(g["shared"]) for g in groups)
    savable = sum(g["size"] * len(g["dups"]) for g in groups)
    nominal = savable + shared_bytes
    groups = [g for g in groups if g["dups"]]
    rq = " ".join("--root %s" % shlex.quote(r) for r in roots)
    return {"roots": roots, "groups": len(groups), "dup_files": sum(len(g["dups"]) for g in groups), "nominal_bytes": nominal,
            # nominal_bytes = 名义重复量（含已共享）；savable_bytes = 扣除已共享后可省；shared_* = 已是克隆、无需处理
            "savable_bytes": savable, "shared_files": shared_files, "shared_bytes": shared_bytes, "unknown_share_files": unknown_n,
            "by_location": sorted(where.items(), key=lambda x: -x[1])[:top],
            "samples": [{"keep": g["keep"], "dup": g["dups"][0], "size": g["size"]} for g in sorted(groups, key=lambda g: -g["size"] * len(g["dups"]))[:5]],
            "plan_command": "python3 scripts/clone_dedupe.py plan %s --out <run目录>/dedupe-plan.json" % rq,
            "dry_command": "python3 scripts/clone_dedupe.py run --plan <run目录>/dedupe-plan.json --receipt <run目录>/dedupe.jsonl --dry-run",
            "command": "python3 scripts/clone_dedupe.py run --plan <run目录>/dedupe-plan.json --receipt <run目录>/dedupe.jsonl"}


def du_tree(ctx, top, depth):
    rc, out, err = run(["du", "-xk", "-d", str(depth), top], timeout=ctx.args.du_timeout)
    res = {}
    for ln in out.splitlines():
        try:
            k, p = ln.split("\t", 1)
            res[p] = int(k) * 1024
        except ValueError:
            continue
    den = [l for l in err.splitlines() if "denied" in l or "not permitted" in l]
    return res, den, rc == 124


def breadth_first(ctx):
    """并行：家目录每个一级子目录各跑一次 du -d 3（一次遍历拿到 4 层），外加 $TMPDIR。"""
    t = time.monotonic()
    tops = [os.path.join(HOME, n) for n in os.listdir(HOME)]
    tops = [p for p in tops if os.path.isdir(p) and not os.path.islink(p)]
    tops.append(TMP.rstrip("/"))
    timeouts = []
    with ThreadPoolExecutor(ctx.args.workers) as ex:
        for top, (res, den, to) in zip(tops, ex.map(lambda p: du_tree(ctx, p, 3 if p != TMP.rstrip("/") else 1), tops)):
            ctx.sizes.update(res)
            ctx.denied += den
            if to:
                timeouts.append(top)
    ctx.du_timeouts = timeouts
    ctx.mark("du_breadth", t)


TOOL_REF_GLOBS = ("*.py", "*.mjs", "*.cjs", "*.js", "*.ts", "*.ps1", "*.psm1", "*.sh", "*.toml", "*.yaml", "*.yml", "*.json")
TOOL_REF_SKIP_RX = re.compile(
    r"/_archive/|/disk-watch/|/\.sansheng/disk-cleanup/|/sansheng-disk-cleanup/"
    r"|/producers\.json$|/build/|/dist/|/\.local/|/_upgrade/"
)
# 代码/配置才算工具状态消费者；普通评测/转写/产出类 *.json（如 asr.json、result.json）里记录的临时路径不算依赖。
TOOL_CODE_EXTS = (".py", ".mjs", ".cjs", ".js", ".ts", ".ps1", ".psm1", ".sh", ".toml", ".yaml", ".yml")
TOOL_CONFIG_JSON_RX = re.compile(
    r"(?:^|/)(?:package|tsconfig(?:\.[^/]+)?|.*config.*|.*settings.*|.*manifest.*"
    r"|mcp[^/]*|tasks|launch|composer|project|deno|bunfig|workspace[^/]*"
    r"|\.?claude[^/]*|codex[^/]*|cursor[^/]*)\.json$",
    re.I,
)


def is_tool_state_consumer(path):
    """判定命中可再生缓存路径的文件是否属于真实代码/配置消费者（排除历史记录与普通数据产出 JSON）。"""
    if not path:
        return False
    if TOOL_REF_SKIP_RX.search(path) or HISTORY_REF_RX.search(path):
        return False
    low = path.lower()
    if low.endswith(".json"):
        return bool(TOOL_CONFIG_JSON_RX.search(path))
    return low.endswith(TOOL_CODE_EXTS)


def tool_state_refs(paths, repo=None, timeout=180):
    """可再生缓存被项目代码或活跃配置按路径引用时，它是工具状态，不是缓存（例：`Path.home()/'.npm/_npx'` 按哈希
    找固定版本的渲染引擎，删了 npx 会重装成新版本，逐字节复核的门禁全部失败）。在工作区 Git 已跟踪的脚本与配置
    里搜家目录相对路径（同时覆盖 ~/ 写法和绝对路径），归档、清理报告与普通数据产出 JSON 不算。返回 {path: [文件…]}；git 出错返回 None。"""
    repo = repo or COWORK
    pats = {}
    for p in paths:
        if p.startswith(HOME + "/"):
            rel = os.path.relpath(p, HOME)
            if "/" in rel:                      # 只按路径搜：单个目录名太容易误中
                pats.setdefault(rel, []).append(p)
    if not pats or not os.path.isdir(repo):
        return {}
    cmd = ["git", "-C", repo, "grep", "-I", "-F", "-o", "-z"]
    for rel in pats:
        cmd += ["-e", rel]
    rc, out, _ = run(cmd + ["--"] + list(TOOL_REF_GLOBS), timeout=timeout)
    if rc not in (0, 1):
        return None
    hits = {}
    for line in out.splitlines():
        f, _, m = line.partition("\0")
        ab = os.path.join(repo, f)
        if not is_tool_state_consumer(ab):
            continue
        for p in pats.get(m.split("\0")[-1], []):
            hits.setdefault(p, [])
            if ab not in hits[p]:
                hits[p].append(ab)
    return hits


def tier1(ctx):
    out = []
    for cat, globs, note, card_h in TIER1:
        for g in globs:
            for p in sorted(glob.glob(g)):
                if not os.path.isdir(p) or os.path.islink(p):
                    continue
                if cat.startswith("应用缓存") and (os.path.basename(p).startswith("com.apple.") or os.path.basename(p) in SKIP_IN_GENERIC_CACHES):
                    continue
                if cat.startswith("Codex 运行时") and not glob.glob(HOME + "/.cache/codex-runtimes/codex-primary-runtime*"):
                    continue
                out.append((cat, p, note, effective_hours(ctx.args.quiet_hours, card_h)))
    items = []
    procs = running_apps()

    def check(c):
        cat, p, note, hrs = c
        size = ctx.size(p)
        return {"category": cat, "path": p, "bytes": size, "note": note, "quiet_hours": hrs,
                "open": ctx.open_under(p), "recent": ctx.recent_write(p, hrs),
                "app_running": app_running_for(p, procs), "last_write": ctx.last_write(p)}
    t = time.monotonic()
    with ThreadPoolExecutor(ctx.args.workers) as ex:
        items = list(ex.map(check, out))
    ctx.mark("tier1_checks", t)
    t1, keep, demoted, wait_app = [], [], [], []
    starts = chrome_starts() if os.path.isdir(CHROME_CLONE_ROOT) else None
    min_b = ctx.args.min_tier1_mb * 1024 * 1024
    t = time.monotonic()
    tool_refs = tool_state_refs([it["path"] for it in items if (it["bytes"] or 0) >= min_b])
    ctx.mark("tier1_tool_refs", t)
    for it in items:
        if (it["bytes"] or 0) < min_b:
            continue
        why = ctx.keep_reason(it["path"])
        refs = None if tool_refs is None else tool_refs.get(it["path"])
        if why:
            it["reason"] = why
            keep.append(it)
        elif tool_refs is None or refs:
            it["reason"] = ("工具状态：项目代码按路径引用它（%s），删了会重装成别的版本，依赖它的证据与门禁对不上"
                            % "，".join(tilde(f) for f in refs[:3])) if refs else "工具引用检查失败（git grep 出错或超时），不进第 1 档"
            it["tool_refs"] = [tilde(f) for f in (refs or [])[:20]]
            keep.append(it)
        elif it["open"] is None or it["recent"] is None:
            it["reason"] = "信号不全（lsof 或写入检查未查/超时），降为 tier3"
            it["tier"] = 3
            keep.append(it)
        elif it["open"] > 0 or it["recent"] or it["path"] == CHROME_CLONE_ROOT:
            it["reason"] = ("有 %d 个打开文件（在用）" % it["open"]) if it["open"] else ("%g 小时内有写入（在用）" % it["quiet_hours"]) if it["recent"] else "逐份判断"
            is_program = any(k.lower() in os.path.basename(it["path"]).lower() for k in PROGRAM_NOT_CACHE)
            ok, held = ([], []) if is_program else split_children(ctx, it, it["quiet_hours"], min_b, starts)
            if it["path"] == CHROME_CLONE_ROOT:
                ctx.chrome_clone_idle = [o["path"] for o in ok]
                ctx.chrome_clone_held = [h["path"] for h in held]
            if ok:
                it["split"] = {"freed_children": len(ok), "held_children": len(held), "held_bytes": sum(h["bytes"] for h in held)}
                it["reason"] += "；已拆到子项：%d 个闲置子项进第 1 档，%d 个在用子项保留" % (len(ok), len(held))
                app = it["app_running"] if it["path"] != CHROME_CLONE_ROOT else None
                for o in ok:
                    o["app_running"] = app
                    if app:
                        o["reason"] = "App 运行中（%s），删前需退出" % app
                        wait_app.append(o)
                    else:
                        t1.append(o)
                it["bytes"] = sum(h["bytes"] for h in held)   # 保留档只计仍在用的部分，避免与第 1 档重复计量
            elif held and it["path"] == CHROME_CLONE_ROOT:
                # 子项全部保留时，原因写子项的真实理由（“6 小时内有写入”只是父目录的表象）
                it["reason"] = held_summary(held)
            keep.append(it)
        elif any(k.lower() in os.path.basename(it["path"]).lower() for k in PROGRAM_NOT_CACHE):
            it["tier"] = 3
            it["category"] = "程序本体（非缓存）"
            it["note"] = "浏览器/运行时程序本体，删后需重装（如 `npx playwright install`）；需用户判断"
            demoted.append(it)
        else:
            chk, cmd = tier1_commands(it["category"], it["path"])
            it["check_command"] = chk.replace("%MIN%", str(int(it["quiet_hours"] * 60)))
            it["command"] = cmd
            if it["app_running"]:
                it["reason"] = "App 运行中（%s），删前需退出" % it["app_running"]
                wait_app.append(it)
            else:
                t1.append(it)
    return t1, keep, demoted, wait_app


def du_many(paths, timeout=300):
    """分批 du -sk，返回 {路径: 字节}。一次进程处理几百个参数，比逐个 du 快一个数量级。"""
    res = {}
    for i in range(0, len(paths), 400):
        rc, out, _ = run(["du", "-xsk", "--"] + paths[i:i + 400], timeout=timeout)
        for ln in out.splitlines():
            k, _, q = ln.partition("\t")
            try:
                res[q] = int(k) * 1024
            except ValueError:
                pass
    return res


def ignored_usage(wt, timeout=180):
    """工作树里被 .gitignore 忽略的内容：[(相对路径, 字节)] 按大小降序、合计、错误。
    第三轮根因：原来用 `git status --ignored=matching --untracked-files=no`，这两个参数在 git 2.4x 里是非法组合，
    git 直接 fatal、输出为空，于是报告“被忽略 0 B”（实际 20G+）且不报错。现在检查退出码，失败写明原因。"""
    rc, out, err = run(["git", "-C", wt, "-c", "core.quotepath=false", "ls-files", "-z", "--others", "--ignored",
                        "--exclude-standard", "--directory"], timeout=timeout)
    if rc:
        return [], None, (err.strip() or "git ls-files 失败/超时")[:120]
    rels = [x.rstrip("/") for x in out.split("\0") if x and os.path.basename(x.rstrip("/")) != ".DS_Store"]
    sizes = du_many([os.path.join(wt, x) for x in rels])
    rows = sorted(((x, sizes.get(os.path.join(wt, x), 0)) for x in rels), key=lambda r: -r[1])
    return rows, sum(b for _, b in rows), None


def stale_subtasks(ctx, wt, depth=6, min_gb=1.0, stale_days=7, timeout=300, min_untracked_gb=0.5):
    """第三轮根因 4：活跃的长期工作树整棵“保留”，里面停写多日的旧子任务（11-03 实测 73G）从不出现。
    只读：du -d depth 找 ≥min_gb 的目录，取“整体 stale_days 天无真实写入”的最外层（至少第 2 层，
    不把顶层目录整个交给 git clean），统计其中 未跟踪+忽略 的体积，给 git clean 命令卡（已跟踪的在仓库里，不动）。"""
    rc, out, _ = run(["du", "-xk", "-d", str(depth), wt], timeout=timeout)
    sz = {}
    for ln in out.splitlines():
        k, _, q = ln.partition("\t")
        try:
            sz[q] = int(k) * 1024
        except ValueError:
            pass
    th = min_gb * GB
    big = {q: b for q, b in sz.items() if b >= th and q != wt and "/.git" not in q and "/node_modules" not in q}
    nodes = []
    for q in sorted(big, key=len):
        if os.path.relpath(q, wt).count("/") < 1:
            continue
        if any(q.startswith(n["path"] + "/") for n in nodes):
            continue
        if under_any(q, getattr(ctx, "rendering", [])) or ctx.recent_write(q, stale_days * 24) is not False:
            continue
        nodes.append({"path": q, "bytes": big[q]})
    rows = []
    cutoff = stale_days * 86400
    for n in nodes:
        q = n["path"]
        rel = os.path.relpath(q, wt)
        rc, o, _ = run(["git", "-C", wt, "-c", "core.quotepath=false", "ls-files", "-z", "--others", "--exclude-standard", "--", rel], timeout=timeout)
        rc2, o2, _ = run(["git", "-C", wt, "-c", "core.quotepath=false", "ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--", rel], timeout=timeout)
        if rc or rc2:
            continue
        files = [os.path.join(wt, x) for x in set(o.split("\0") + o2.split("\0")) if x]
        ub = 0
        for f in files:
            try:
                ub += os.lstat(f).st_blocks * 512
            except OSError:
                pass
        if ub < min_untracked_gb * GB:
            continue
        lw = ctx.last_write(q)
        rows.append({"path": q, "bytes": n["bytes"], "untracked_bytes": ub, "untracked_files": len(files), "last_write": lw,
                     "keep_hint": ctx.keep_reason(q), "backup": backup_status(q),
                     "check_command": "git -C %s clean -n -d -x -- %s   # 预览：只列 Git 不管的文件" % (shlex.quote(wt), shlex.quote(rel)),
                     "command": "git -C %s clean -f -d -x -- %s" % (shlex.quote(wt), shlex.quote(rel))})
    return sorted(rows, key=lambda r: -r["untracked_bytes"])


def find_repos(ctx):
    repos = set()
    for pat in ("/*/.git", "/*/*/.git"):
        for g in glob.glob(HOME + pat):
            if os.path.isdir(g):
                repos.add(os.path.dirname(g))
    return sorted(repos)


def orca_cli_path():
    """按优先顺序找只读可用的 Orca CLI；未安装返回 None。"""
    cands = [
        os.environ.get("ORCA_CLI_COMMAND"),
        "/Applications/Orca.app/Contents/Resources/bin/orca",
        shutil.which("orca"),
    ]
    for c in cands:
        if c and os.path.isfile(c) and os.access(c, os.X_OK):
            return c
    return None


def orca_snapshot(home=None, cli=None):
    """只读采集 Orca 托管工作树状态与自动清理规则（未装 Orca 时静默返回 None）。"""
    home = os.path.expanduser(home or HOME)
    ws_root = os.path.join(home, "orca", "workspaces")
    app_dir = os.path.join(home, "Library", "Application Support", "orca")
    exe = cli if cli is not None else orca_cli_path()
    if not exe and not os.path.isdir(ws_root) and not os.path.isdir(app_dir):
        return None
    info = {
        "cli": exe,
        "workspaces_root": ws_root if os.path.isdir(ws_root) else None,
        "app_data_dir": app_dir if os.path.isdir(app_dir) else None,
        "ps_ok": False,
        "truncated": False,
        "by_path": {},
        "cleanup_rules": None,
    }
    if not exe:
        return info
    rc, out, _ = run([exe, "worktree", "ps", "--json"], timeout=15)
    if rc == 0 and out.strip():
        try:
            res = (json.loads(out) or {}).get("result") or {}
            info["ps_ok"] = True
            info["truncated"] = bool(res.get("truncated"))
            for w in res.get("worktrees") or []:
                if (w.get("hostId") or "local") != "local":
                    continue
                wp = w.get("path")
                if not wp:
                    continue
                addr = (w.get("address") or {}).get("worktree")
                agents = [
                    {
                        "type": a.get("agentType"),
                        "state": a.get("state"),
                        "name": (a.get("conversationName") or a.get("taskTitle") or "")[:40],
                    }
                    for a in (w.get("agents") or [])
                ]
                info["by_path"][os.path.realpath(wp)] = {
                    "display_name": w.get("displayName") or os.path.basename(wp),
                    "workspace_kind": w.get("workspaceKind"),
                    "status": w.get("status"),
                    "workspace_status": w.get("workspaceStatus"),
                    "archived": bool(w.get("isArchived")),
                    "address": addr,
                    "agents": agents,
                    "path": wp,
                }
        except ValueError:
            pass
    rc2, out2, _ = run([exe, "workspace", "cleanup", "rules", "--json"], timeout=15)
    if rc2 == 0 and out2.strip():
        try:
            r = (json.loads(out2) or {}).get("result")
            if isinstance(r, dict):
                info["cleanup_rules"] = r
        except ValueError:
            pass
    return info


def worktrees(ctx):
    t = time.monotonic()
    rows, prune = [], []
    orca_info = getattr(ctx, "orca", None)
    orca_by_path = (orca_info or {}).get("by_path") or {}
    orca_ws_root = os.path.realpath(os.path.join(HOME, "orca", "workspaces"))
    for repo in find_repos(ctx):
        rc, out, _ = run(["git", "-C", repo, "worktree", "list", "--porcelain"], timeout=30)
        if rc:
            continue
        blocks = [b for b in out.strip().split("\n\n") if b.strip()]
        for i, b in enumerate(blocks):
            kv = {}
            for ln in b.splitlines():
                k, _, v = ln.partition(" ")
                kv[k] = v
            path = kv.get("worktree")
            if i == 0 or not path:
                continue  # 主工作树永不删
            if not os.path.exists(path):
                prune.append({"repo": repo, "path": path, "locked": "locked" in kv,
                              "command": "git -C %s worktree prune   # 路径已不存在%s" % (
                                  shlex.quote(repo), "；先 unlock" if "locked" in kv else "")})
                continue
            rows.append({"repo": repo, "path": path, "branch": kv.get("branch", "(detached)").replace("refs/heads/", ""),
                         "head": kv.get("HEAD"), "locked": "locked" in kv})

    def check(r):
        p = r["path"]
        r["bytes"] = ctx.size(p)
        r["open"] = ctx.open_under(p)
        rc, out, _ = run(["git", "-C", p, "status", "--porcelain"], timeout=180)
        dl = [l for l in out.splitlines() if l.strip()]
        r["dirty"] = None if rc else len(dl)
        r["dirty_paths"] = [l[3:] for l in dl[:5]]
        r["dirty_symlink_only"] = bool(dl) and all(l.startswith("?? ") and os.path.islink(os.path.join(p, l[3:].rstrip("/"))) for l in dl)
        r["tag"] = (run(["git", "-C", p, "tag", "--points-at", "HEAD"], timeout=30)[1].split() or [None])[0]
        ign, r["ignored_bytes"], r["ignored_error"] = ignored_usage(p)
        r["ignored_paths"] = [x for x, _ in ign[:10]]
        rc1, _, _ = run(["git", "-C", r["repo"], "merge-base", "--is-ancestor", r["head"] or "HEAD", "origin/main"], timeout=30)
        rc2, out2, _ = run(["git", "-C", r["repo"], "branch", "-r", "--contains", r["head"] or "HEAD"], timeout=60)
        r["on_origin_main"] = rc1 == 0
        r["remote_branches"] = [l.strip() for l in out2.splitlines() if l.strip()][:5]
        r["recent"] = ctx.recent_write(p)
        rp = os.path.realpath(p)
        om = orca_by_path.get(rp)
        if om or rp.startswith(orca_ws_root + "/"):
            r["orca_managed"] = True
            if om:
                r["orca_status"] = om.get("status")
                r["orca_agents"] = om.get("agents") or []
                r["orca_address"] = om.get("address")
                r["orca_display_name"] = om.get("display_name")
                if om.get("address"):
                    r["orca_rm_command"] = "orca worktree rm --worktree %s --json" % shlex.quote(om["address"])
            else:
                r["orca_status"] = "unlisted"
                r["orca_agents"] = []
        return r
    with ThreadPoolExecutor(min(4, ctx.args.workers)) as ex:
        rows = list(ex.map(check, rows))
    t2, keep = [], []
    for r in rows:
        fails = []
        why = ctx.keep_reason(r["path"])
        if why: fails.append(why)
        if r.get("orca_managed"):
            active_agents = [a for a in (r.get("orca_agents") or []) if a.get("state") == "working"]
            if r.get("orca_status") == "working" or active_agents:
                names = "、".join(a.get("name") or a.get("type") or "agent" for a in active_agents[:2])
                fails.append("Orca 活跃工作区（%s）" % (names or "working"))
            elif r.get("orca_address"):
                fails.append("Orca 托管工作树（须在对话确认后走原生 orca worktree rm，不用裸 git worktree remove）")
            else:
                fails.append("Orca 工作树目录（未在 worktree ps 出现，可能隐藏或归档；先核对再移除）")
        if r["locked"]: fails.append("locked")
        if r["dirty"] is None: fails.append("git status 超时/失败")
        elif r["dirty"] and not r["dirty_symlink_only"]:
            fails.append("%d 处未提交改动（%s）" % (r["dirty"], ", ".join(r["dirty_paths"][:3])))
        if r["open"] is None: fails.append("lsof 不可用")
        elif r["open"]: fails.append("%d 个文件被进程打开" % r["open"])
        if r["recent"] is None: fails.append("写入检查未查（超时或 find 失败）")
        elif r["recent"]: fails.append("%g 小时内有写入" % ctx.args.quiet_hours)
        if not (r["on_origin_main"] or r["remote_branches"] or r["tag"]): fails.append("HEAD 不在任何远端分支（可能有未推送提交）")
        big_ign = (r["ignored_bytes"] or 0) >= 500 * 1024 * 1024
        if fails:
            r["reason"] = "；".join(fails)
            keep.append(r)
        else:
            r["command"] = "git -C %s worktree remove %s" % (shlex.quote(r["repo"]), shlex.quote(r["path"]))
            if r["dirty_symlink_only"]:
                r["command"] = r["command"].replace(" worktree remove ", " worktree remove --force ")
            r["note"] = ("唯一改动是未跟踪的符号链接 %s（删链接不删目标）；" % ", ".join(r["dirty_paths"]) if r["dirty_symlink_only"] else "") + (
                "HEAD 有 tag %s 保住；" % r["tag"] if r["tag"] and not (r["on_origin_main"] or r["remote_branches"]) else "") + (
                "%s；" % FLOW_NOTE if flow_artifact(r["path"]) else "") + "不删分支 %s。" % r["branch"] + (
                "注意：忽略文件 %s（%s）会一并删除，先看一眼。" % (human(r["ignored_bytes"]), ", ".join(r["ignored_paths"][:3])) if big_ign else "")
            t2.append(r)
    ctx.mark("worktrees", t)
    ctx.wt_rows = rows
    return t2, keep, prune


TIER3_GLOBS = [
    ("Codex 会话", HOME + "/.codex/sessions/*/*", "按月；未在跑的旧会话按需纳入本轮清理，正在写的不动"),
    ("Codex 生图", HOME + "/.codex/generated_images", "先查成品库或盘外备份是否有副本"),
    ("Codex 归档会话", HOME + "/.codex/archived_sessions", "已归档旧会话"),
    ("Antigravity 会话", HOME + "/.gemini/antigravity-cli/*", "conversations / brain 按需纳入本轮清理，先核查未归档素材"),
    ("Grok 会话", HOME + "/.grok/sessions/*", "工作目录已删的优先，可用 grok sessions delete"),
    ("HF 模型", HOME + "/.cache/huggingface/hub/models--*", "逐模型查引用；删后重下"),
    ("Ollama 模型", HOME + "/.ollama/models", "按模型问（可用 ollama list / ollama rm）"),
    ("LM Studio 模型", HOME + "/.lmstudio/models", "逐模型查引用；删后重下"),
    ("LM Studio 模型", HOME + "/.cache/lm-studio/models", "逐模型查引用；删后重下"),
    ("Whisper 本地模型", HOME + "/.cache/whisper", "旧权重可删，下次自动重下"),
    ("PyTorch 缓存模型", HOME + "/.cache/torch/hub", "PyTorch Hub 权重缓存，删后重下"),
    ("ModelScope 模型", HOME + "/.cache/modelscope/hub", "逐模型查引用；删后重下"),
    ("Android 镜像", HOME + "/Library/Android/sdk/system-images/*", "确认无 AVD 引用后用 sdkmanager --uninstall 卸载"),
    ("Docker 数据", HOME + "/Library/Containers/com.docker.docker/Data", "docker system df"),
    *[("清理存档（同盘）", g, "同盘存档抵消回收：建议搬到外接盘后再删本机副本") for g in _under_work(LOCAL["same_disk_archive_globs"])],
    ("Codex 桌面任务目录", HOME + "/Documents/Codex/*", "产物是否已搬进项目"),
    ("下载目录", HOME + "/Downloads", "旧安装包/大文件"),
    ("清理 Skill 自身工作区", HOME + "/.sansheng/disk-cleanup", "本 Skill 的保护配置、清理日志与旧运行目录；profile.json、triage-local.json、cleanup-log.md 必留"),
    *[(_e["category"], os.path.expanduser(_e["glob"]), _e.get("note") or "本机配置登记") for _e in LOCAL.get("extra_tier3") or []
      if _e.get("category") and _e.get("glob")],
    ("仓库对象库（只算 pack）", HOME + "/*/.git/objects/pack", "只算 .git/objects/pack，不是整个 .git；看 `git count-objects -vH`；新 pack 可能是 repack 残留，由用户决定 `git gc`，Skill 不执行"),
]


AGENT_SESSION_SPECS = [
    ("Claude Code", ".claude/projects", "sessions", r"(^|/)claude$|(^|/)Claude( Helper.*)?$", False,
     "按项目清理旧会话 .jsonl 与子任务；memory/ 与 ~/.claude.json 硬保护，切勿执行 claude purge"),
    ("Codex", ".codex/sessions", "sessions", r"(^|/)codex$|(^|/)Codex$", False,
     "按月/日存放；未在跑的旧会话可用 codex delete <uuid> 或核查后经 quick_act.py 清理"),
    ("Codex", ".codex/archived_sessions", "sessions", r"(^|/)codex$|(^|/)Codex$", False,
     "已归档旧会话，确认无需回溯后可清"),
    ("Codex", ".codex/generated_images", "assets", r"(^|/)codex$|(^|/)Codex$", False,
     "生成图；先核对是否已归档到项目成品或盘外备份"),
    ("Codex", ".codex/state*.sqlite*", "shared_db", r"(^|/)codex$|(^|/)Codex$", True,
     "共享状态库，protect.py 硬保护严禁直删；如需瘦身请先原生删除旧会话"),
    ("Codex", ".codex/thread_history*.sqlite*", "shared_db", r"(^|/)codex$|(^|/)Codex$", True,
     "共享历史库，protect.py 硬保护严禁直删；如需瘦身请先原生删除旧会话"),
    ("Antigravity", ".gemini/antigravity-cli/brain", "sessions", r"(^|/)agy$|antigravity", False,
     "每个子目录为一次对话工作脑；避开当前会话，先核查未归档的用户素材"),
    ("Antigravity", ".gemini/antigravity-cli/conversations", "sessions", r"(^|/)agy$|antigravity", False,
     "对话索引与记录；应用运行中不动，勿在写库时直删"),
    ("Grok", ".grok/sessions", "sessions", r"(^|/)grok$", False,
     "按工作目录分组；可用 grok sessions delete <id> 或清理已删项目对应旧目录"),
    ("Cursor", "Library/Application Support/Cursor/User/workspaceStorage", "sessions", r"(^|/)Cursor( Helper.*)?$", False,
     "工作区状态与聊天索引；退出 Cursor 后可清理已删项目的旧工作区"),
    ("Cursor", "Library/Application Support/Cursor/User/globalStorage", "shared_db", r"(^|/)Cursor( Helper.*)?$", True,
     "含全局共享库 state.vscdb，勿整目录直删"),
    ("Orca (Antigravity)", "Library/Application Support/orca/agy-sessions", "sessions", r"(^|/)Orca( Helper.*)?$|orca-provider-exec", False,
     "Orca 按工作树隔离的 Antigravity 会话脑与 .tempmediaStorage 临时媒体缓存；避开正在跑的会话与未归档素材"),
    ("Orca (临时草稿)", "Library/Application Support/orca/chat-scratch", "sessions", r"(^|/)Orca( Helper.*)?$", False,
     "Orca 聊天临时工作目录；避开当前会话（ORCA_CHAT_SCRATCH_DIR），确认无留存产物后可清"),
    ("Orca (会话附件)", "Library/Application Support/orca/agent-session-attachments", "assets", r"(^|/)Orca( Helper.*)?$", False,
     "聊天上传的截图与附件缓存；确认已归档后按需清理"),
    ("Orca (共享库)", "Library/Application Support/orca/agent-session-domain.db*", "shared_db", r"(^|/)Orca( Helper.*)?$", True,
     "Orca 全局会话共享库，protect.py 硬保护严禁直删"),
    ("Orca (编排库)", "Library/Application Support/orca/orchestration.db*", "shared_db", r"(^|/)Orca( Helper.*)?$", True,
     "Orca 编排状态共享库，protect.py 硬保护严禁直删"),
]


def _shallow_mtime_and_count(path):
    """快速统计直接子项数与浅层（最多两层）最新 mtime，避免对百万文件目录全树递归。"""
    if not os.path.lexists(path):
        return 0, None
    try:
        st = os.lstat(path)
    except OSError:
        return 0, None
    if not os.path.isdir(path) or os.path.islink(path):
        return 1, st.st_mtime
    newest = st.st_mtime
    count = 0
    try:
        with os.scandir(path) as it:
            for e in it:
                count += 1
                try:
                    es = e.stat(follow_symlinks=False)
                    if es.st_mtime > newest:
                        newest = es.st_mtime
                    if e.is_dir(follow_symlinks=False) and count <= 500:
                        with os.scandir(e.path) as sub:
                            for se in sub:
                                try:
                                    ss = se.stat(follow_symlinks=False)
                                    if ss.st_mtime > newest:
                                        newest = ss.st_mtime
                                except OSError:
                                    continue
                except OSError:
                    continue
    except OSError:
        pass
    return count, newest


def agent_sessions(home=None, procs=None, min_mb=50, size_fn=None):
    """只读盘点主流 AI Agent 会话与历史目录，让常规整体扫描自然涵盖会话清理。"""
    home = os.path.expanduser(home or HOME)
    procs = running_apps() if procs is None else list(procs)
    min_bytes = max(0, float(min_mb)) * 1024 * 1024
    db_min_bytes = min(min_bytes, 10 * 1024 * 1024)
    out = []
    seen = set()
    for tool, rel_glob, kind, proc_rx, shared_db, note in AGENT_SESSION_SPECS:
        pat = os.path.join(home, rel_glob)
        matches = sorted(glob.glob(pat)) if any(ch in rel_glob for ch in "*?[") else ([pat] if os.path.lexists(pat) else [])
        rx = re.compile(proc_rx, re.I)
        host_running = any(rx.search(c) for c in procs)
        for p in matches:
            if p in seen or os.path.islink(p):
                continue
            seen.add(p)
            if os.path.isdir(p):
                if size_fn is not None:
                    b = size_fn(p)
                else:
                    rc, sout, _ = run(["du", "-sk", p], timeout=60)
                    b = int(sout.split()[0]) * 1024 if rc == 0 and sout.split() else 0
            else:
                try:
                    b = os.lstat(p).st_blocks * 512 or os.lstat(p).st_size
                except OSError:
                    b = 0
            b = b or 0
            threshold = db_min_bytes if shared_db else min_bytes
            if b < threshold:
                continue
            items, newest = _shallow_mtime_and_count(p)
            out.append({
                "tool": tool,
                "path": p,
                "kind": kind,
                "bytes": b,
                "items": items,
                "newest_mtime": newest,
                "newest_time": datetime.fromtimestamp(newest).isoformat(timespec="minutes") if newest else None,
                "host_running": host_running,
                "shared_db": shared_db,
                "note": note,
            })
    return sorted(out, key=lambda r: -(r["bytes"] or 0))


def active_android_system_images(home=None):
    """读 ~/.android/avd/*.avd/config.ini 的 image.sysdir.1，返回当前 AVD 正在引用的系统镜像目录集合。"""
    home = home or HOME
    sdk = os.path.join(home, "Library", "Android", "sdk")
    refs = set()
    for ini in glob.glob(os.path.join(home, ".android", "avd", "*.avd", "config.ini")):
        try:
            text = open(ini, encoding="utf-8", errors="replace").read()
        except OSError:
            continue
        for ln in text.splitlines():
            k, sep, v = ln.partition("=")
            if sep and k.strip() == "image.sysdir.1":
                rel = v.strip().strip("/")
                if not rel:
                    continue
                cand = os.path.normpath(os.path.join(sdk, rel))
                parts = rel.split("/")
                if len(parts) >= 2 and parts[0] == "system-images":
                    refs.add(os.path.normpath(os.path.join(sdk, "system-images", parts[1])))
                refs.add(cand)
    return refs


def hf_hub_summary(hub_root=None):
    """盘点 HuggingFace hub/ 下各 models--* 的真实占用（解析指向 hub/blobs/ 的共享权重软链，按设备+inode 去重），
    同时统计每个模型下的未下完 .incomplete 残片与 hub/blobs/ 中无任何模型引用的孤立权重。"""
    hub_root = os.path.expanduser(hub_root or os.path.join(HOME, ".cache", "huggingface", "hub"))
    res = {"hub_root": hub_root, "models": {}, "shared_blobs_total": 0, "orphan_blobs_bytes": 0, "orphan_blobs_count": 0}
    if not os.path.isdir(hub_root):
        return res
    real_hub = os.path.realpath(hub_root)
    real_blobs = os.path.join(real_hub, "blobs")
    global_ref_blobs = set()
    for p in sorted(glob.glob(os.path.join(hub_root, "models--*"))):
        if not os.path.isdir(p) or os.path.islink(p):
            continue
        seen_ino = set()
        local_b = shared_b = incomplete_b = 0
        shared_files = set()
        for root, _, files in os.walk(p, followlinks=False):
            for fn in files:
                fp = os.path.join(root, fn)
                try:
                    if os.path.islink(fp):
                        tgt = os.path.realpath(fp)
                        if not (tgt == real_hub or tgt.startswith(real_hub + "/")) or not os.path.isfile(tgt):
                            continue
                        st = os.stat(tgt)
                        key = (st.st_dev, st.st_ino)
                        sz = (st.st_blocks * 512) or st.st_size
                        in_shared = tgt.startswith(real_blobs + "/")
                        if in_shared:
                            global_ref_blobs.add(tgt)
                            shared_files.add(tgt)
                        if key in seen_ino:
                            continue
                        seen_ino.add(key)
                        if in_shared:
                            shared_b += sz
                        else:
                            local_b += sz
                    else:
                        st = os.lstat(fp)
                        if not os.path.isfile(fp):
                            continue
                        key = (st.st_dev, st.st_ino)
                        if key in seen_ino:
                            continue
                        seen_ino.add(key)
                        sz = (st.st_blocks * 512) or st.st_size
                        local_b += sz
                        if fn.endswith(".incomplete"):
                            incomplete_b += sz
                except OSError:
                    continue
        res["models"][p] = {
            "total_bytes": local_b + shared_b,
            "local_bytes": local_b,
            "shared_blob_bytes": shared_b,
            "shared_blob_count": len(shared_files),
            "incomplete_bytes": incomplete_b,
        }
    if os.path.isdir(real_blobs):
        seen_blob_ino = set()
        for root, _, files in os.walk(real_blobs, followlinks=False):
            for fn in files:
                fp = os.path.join(root, fn)
                if os.path.islink(fp):
                    continue
                try:
                    st = os.lstat(fp)
                    if not os.path.isfile(fp):
                        continue
                    key = (st.st_dev, st.st_ino)
                    if key in seen_blob_ino:
                        continue
                    seen_blob_ino.add(key)
                    sz = (st.st_blocks * 512) or st.st_size
                    res["shared_blobs_total"] += sz
                    if os.path.realpath(fp) not in global_ref_blobs:
                        res["orphan_blobs_bytes"] += sz
                        res["orphan_blobs_count"] += 1
                except OSError:
                    continue
    return res


def _first_phys_offset(path):
    """取文件开头物理块偏移（macOS APFS F_LOG2PHYS_EXT）；非 APFS 或失败返回 None。"""
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return None
    try:
        res = fcntl.fcntl(fd, 65, struct.pack("=Iqq", 0, 4096, 0))
        off = struct.unpack("=Iqq", res[:struct.calcsize("=Iqq")])[2]
        return off if off > 0 else None
    except (OSError, struct.error):
        return None
    finally:
        os.close(fd)


def chrome_clone_physical_summary(idle_dirs, held_dirs=(), app_path="/Applications/Google Chrome.app", offset_fn=None):
    """估算 Chrome 启动克隆残留的真实物理占用：排除与安装版 Chrome 及在用克隆共享的 APFS 物理块，
    并对多份闲置克隆间共享的块去重。返回名义体积、删闲置项预计独享释放、以及全部克隆相对 App 的独享体积。"""
    idle_dirs = [d for d in (idle_dirs or ()) if d and os.path.isdir(d)]
    held_dirs = [d for d in (held_dirs or ()) if d and os.path.isdir(d)]
    out = {
        "idle_count": len(idle_dirs),
        "held_count": len(held_dirs),
        "nominal_idle_bytes": 0,
        "nominal_held_bytes": 0,
        "unique_idle_bytes": 0,
        "unique_vs_app_bytes": 0,
        "shared_idle_bytes": 0,
        "probe_ok": True,
    }
    if not idle_dirs and not held_dirs:
        return out
    off_of = offset_fn or _first_phys_offset

    def _collect_offsets(dirs):
        offs = set()
        nominal = 0
        probed = mapped = 0
        for d in dirs:
            if not d or not os.path.isdir(d):
                continue
            for root, _, files in os.walk(d, followlinks=False):
                for fn in files:
                    fp = os.path.join(root, fn)
                    if os.path.islink(fp):
                        continue
                    try:
                        st = os.lstat(fp)
                        if not os.path.isfile(fp):
                            continue
                        b = st.st_blocks * 512
                        nominal += b
                        if b <= 0:
                            continue
                        probed += 1
                        o = off_of(fp)
                        if o:
                            mapped += 1
                            offs.add(o)
                    except OSError:
                        continue
        return offs, nominal, probed, mapped

    app_offs, _, app_probed, app_mapped = _collect_offsets([app_path] if app_path and os.path.isdir(app_path) else [])
    held_offs = set()
    held_unique_vs_app = 0
    probed_total = app_probed
    mapped_total = app_mapped
    for d in held_dirs:
        for root, _, files in os.walk(d, followlinks=False):
            for fn in files:
                fp = os.path.join(root, fn)
                if os.path.islink(fp):
                    continue
                try:
                    st = os.lstat(fp)
                    if not os.path.isfile(fp):
                        continue
                    b = st.st_blocks * 512
                    out["nominal_held_bytes"] += b
                    if b <= 0:
                        continue
                    probed_total += 1
                    o = off_of(fp)
                    if o:
                        mapped_total += 1
                        if o not in app_offs and o not in held_offs:
                            held_unique_vs_app += b
                        held_offs.add(o)
                except OSError:
                    continue

    active_offs = app_offs | held_offs
    seen_idle_offs = set()
    idle_unique = 0
    idle_unmapped = 0
    for d in idle_dirs:
        for root, _, files in os.walk(d, followlinks=False):
            for fn in files:
                fp = os.path.join(root, fn)
                if os.path.islink(fp):
                    continue
                try:
                    st = os.lstat(fp)
                    if not os.path.isfile(fp):
                        continue
                    b = st.st_blocks * 512
                    out["nominal_idle_bytes"] += b
                    if b <= 0:
                        continue
                    probed_total += 1
                    o = off_of(fp)
                    if not o:
                        idle_unmapped += b
                        continue
                    mapped_total += 1
                    if o in active_offs or o in seen_idle_offs:
                        continue
                    seen_idle_offs.add(o)
                    idle_unique += b
                except OSError:
                    continue

    if probed_total > 0 and mapped_total == 0:
        out["probe_ok"] = False
        out["unique_idle_bytes"] = out["nominal_idle_bytes"]
        out["unique_vs_app_bytes"] = out["nominal_idle_bytes"] + out["nominal_held_bytes"]
        return out
    out["unique_idle_bytes"] = idle_unique + idle_unmapped
    out["shared_idle_bytes"] = max(0, out["nominal_idle_bytes"] - out["unique_idle_bytes"])
    out["unique_vs_app_bytes"] = held_unique_vs_app + out["unique_idle_bytes"]
    return out


def apfs_purgeable_bytes(path="/System/Volumes/Data"):
    """纯标准库 ctypes 查 macOS 卷 Purgeable（可清除空间）= ImportantUsage可用 − 普通可用。非 macOS 或失败返回 None。"""
    if sys.platform != "darwin" or not os.path.exists(path):
        return None
    try:
        cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        cf.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
        cf.CFStringCreateWithCString.restype = ctypes.c_void_p
        cf.CFURLCreateFromFileSystemRepresentation.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_long, ctypes.c_bool]
        cf.CFURLCreateFromFileSystemRepresentation.restype = ctypes.c_void_p
        cf.CFURLCopyResourcePropertyForKey.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p)]
        cf.CFURLCopyResourcePropertyForKey.restype = ctypes.c_bool
        cf.CFNumberGetValue.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
        cf.CFNumberGetValue.restype = ctypes.c_bool
        cf.CFRelease.argtypes = [ctypes.c_void_p]
        bpath = path.encode("utf-8")
        url = cf.CFURLCreateFromFileSystemRepresentation(None, bpath, len(bpath), True)
        if not url:
            return None
        try:
            def _prop(key_name):
                key = cf.CFStringCreateWithCString(None, key_name.encode("utf-8"), 0x08000100)
                if not key:
                    return None
                try:
                    val = ctypes.c_void_p()
                    err = ctypes.c_void_p()
                    ok = cf.CFURLCopyResourcePropertyForKey(url, key, ctypes.byref(val), ctypes.byref(err))
                    if err.value:
                        cf.CFRelease(err)
                    if not ok or not val.value:
                        return None
                    try:
                        out = ctypes.c_int64()
                        return out.value if cf.CFNumberGetValue(val, 4, ctypes.byref(out)) else None
                    finally:
                        cf.CFRelease(val)
                finally:
                    cf.CFRelease(key)
            avail = _prop("NSURLVolumeAvailableCapacityKey")
            imp = _prop("NSURLVolumeAvailableCapacityForImportantUsageKey")
            if avail is None or imp is None:
                return None
            return max(0, imp - avail)
        finally:
            cf.CFRelease(url)
    except Exception:  # noqa: BLE001
        return None


def parse_local_snapshots(text):
    """解析 tmutil listlocalsnapshots 输出，返回去重排序后的快照标识列表。"""
    out = []
    for ln in (text or "").splitlines():
        s = ln.strip()
        if s.startswith("com.apple.") and s not in out:
            out.append(s)
    return out


def local_snapshots():
    """只读检查 / 与 /System/Volumes/Data 的 APFS 本地快照（不执行 sudo）。"""
    found = []
    checked = False
    for mount in ("/", "/System/Volumes/Data"):
        if not os.path.exists(mount):
            continue
        rc, out, _ = run(["/usr/bin/tmutil", "listlocalsnapshots", mount], timeout=10)
        if rc == 0:
            checked = True
            for s in parse_local_snapshots(out):
                if s not in found:
                    found.append(s)
    return {"checked": checked, "count": len(found), "snapshots": found}


SPOTLIGHT_INDEX_ERR_RX = re.compile(
    r"corrupt|merging failed|outermerge|ivfvectorindex|repair|rebuild|damaged|fatal|fault|store.*fail", re.I
)
SPOTLIGHT_BENIGN_RX = re.compile(r"No such file or directory|sandbox_extension_issue_file", re.I)


def parse_spotlight_log(text):
    """区分 Spotlight 近 30 分钟日志里的真实索引/合并错误与普通的临时文件消失噪音。"""
    total = index_errs = benign = 0
    samples = []
    for ln in (text or "").splitlines():
        if not re.match(r"^\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}", ln):
            continue
        total += 1
        if SPOTLIGHT_BENIGN_RX.search(ln):
            benign += 1
            continue
        if SPOTLIGHT_INDEX_ERR_RX.search(ln):
            index_errs += 1
            if len(samples) < 5:
                samples.append(ln.strip()[:180])
    return {"total_errors": total, "index_errors": index_errs, "benign_missing": benign, "samples": samples}


def spotlight_health(data_root="/System/Volumes/Data", home=None):
    """免 sudo 只读检查 Spotlight 状态、守护进程 CPU/内存、近 30 分钟错误日志及用户 CoreSpotlight 占用。"""
    home = home or HOME
    res = {"enabled": None, "status_text": "", "daemons": [], "max_cpu": 0.0, "log": None, "user_corespotlight_bytes": 0, "warning": None}
    rc, out, err = run(["/usr/bin/mdutil", "-s", "-v", data_root if os.path.exists(data_root) else "/"], timeout=10)
    if rc == 0:
        res["status_text"] = " ".join(l.strip() for l in out.splitlines() if l.strip())[:200]
        res["enabled"] = "Indexing enabled" in out
    elif err:
        res["status_text"] = err.strip()[:120]
    rc_ps, out_ps, _ = run(["ps", "-axo", "pid=,pcpu=,rss=,comm="], timeout=10)
    if rc_ps == 0:
        for ln in out_ps.splitlines():
            parts = ln.strip().split(None, 3)
            if len(parts) < 4:
                continue
            pid, cpu, rss, comm = parts
            base = os.path.basename(comm)
            if base in ("mds", "mds_stores", "corespotlightd"):
                try:
                    cval = float(cpu)
                    rss_b = int(rss) * 1024
                except ValueError:
                    continue
                res["daemons"].append({"name": base, "pid": int(pid), "cpu": cval, "rss_bytes": rss_b})
                if cval > res["max_cpu"]:
                    res["max_cpu"] = cval
    rc_log, out_log, _ = run([
        "/usr/bin/log", "show", "--last", "30m",
        "--predicate", '(process == "mds" OR process == "mds_stores") AND (messageType == error OR messageType == fault)',
        "--style", "compact",
    ], timeout=12)
    if rc_log == 0:
        res["log"] = parse_spotlight_log(out_log)
    cs = os.path.join(home, "Library", "Metadata", "CoreSpotlight")
    if os.path.isdir(cs):
        rc_du, out_du, _ = run(["/usr/bin/du", "-xsk", cs], timeout=15)
        if rc_du == 0 and out_du.split():
            try:
                res["user_corespotlight_bytes"] = int(out_du.split()[0]) * 1024
            except ValueError:
                pass
    warns = []
    if res["max_cpu"] >= 80.0:
        warns.append("mds/mds_stores CPU 偏高（%.0f%%）" % res["max_cpu"])
    if res["log"] and res["log"]["index_errors"] >= 10:
        warns.append("近 30 分钟出现 %d 条索引/合并错误" % res["log"]["index_errors"])
    if res["user_corespotlight_bytes"] >= 5 * GB:
        warns.append("用户 CoreSpotlight 占 %s" % human(res["user_corespotlight_bytes"]))
    if warns:
        res["warning"] = "；".join(warns)
    return res


def fseventsd_stat(data_root="/System/Volumes/Data"):
    """免 sudo 检查数据卷 .fseventsd 目录元数据（st_nlink 接近 65535 说明事件日志文件已触顶）。"""
    p = os.path.join(data_root, ".fseventsd")
    try:
        st = os.lstat(p)
    except OSError:
        return None
    warn = None
    if st.st_nlink >= 60000:
        warn = ".fseventsd 目录项数 %d（接近 65535 上限，目录元数据 %s），高频读写场景下建议用下方只读 sudo du 核对真实占用" % (
            st.st_nlink, human(st.st_size))
    return {"path": p, "nlink": st.st_nlink, "dir_meta_bytes": st.st_size, "warning": warn}


def parse_lsof_unlinked(text, min_bytes=50 * 1024 * 1024):
    """解析 `lsof -nP -w +L1 -Fpctsin` 输出：按 inode+路径去重，返回 ≥ min_bytes 的已删未释放幽灵文件。"""
    entries = {}
    pid = cmd = ftype = name = ino = None
    size = 0

    def _flush():
        if ftype != "REG" or not size or size < min_bytes or not name:
            return
        key = (ino or "", name)
        cur = entries.get(key)
        if cur is None:
            entries[key] = {"path": name, "bytes": size, "holders": [{"pid": pid, "cmd": cmd}] if pid else []}
        elif pid and not any(h["pid"] == pid for h in cur["holders"]):
            cur["holders"].append({"pid": pid, "cmd": cmd})

    for ln in (text or "").splitlines():
        if not ln:
            continue
        tag, val = ln[0], ln[1:]
        if tag == "p":
            _flush(); ftype = name = ino = None; size = 0
            pid, cmd = val, ""
        elif tag == "c":
            cmd = val
        elif tag == "f":
            _flush(); ftype = name = ino = None; size = 0
        elif tag == "t":
            ftype = val
        elif tag == "s":
            try:
                size = int(val)
            except ValueError:
                size = 0
        elif tag == "i":
            ino = val
        elif tag == "n":
            name = val
    _flush()
    rows = sorted(entries.values(), key=lambda x: -x["bytes"])
    return {"count": len(rows), "total_bytes": sum(r["bytes"] for r in rows), "top": rows[:10]}


def unlinked_open_files(min_mb=50):
    """免 sudo 检查已删除但仍被进程打开占空间的幽灵大文件（lsof +L1）。"""
    rc, out, _ = run(["lsof", "-nP", "-w", "+L1", "-Fpctsin"], timeout=20)
    if rc not in (0, 1):
        return {"checked": False, "count": 0, "total_bytes": 0, "top": []}
    res = parse_lsof_unlinked(out, min_bytes=int(min_mb * 1024 * 1024))
    res["checked"] = True
    return res


SUDO_HIDDEN_DU_CMD = (
    "sudo /usr/bin/du -xsh "
    "/System/Volumes/Data/.Spotlight-V100 "
    "/System/Volumes/Data/.fseventsd "
    "/System/Volumes/Data/.DocumentRevisions-V100 "
    "/private/var/db/AppleIntelligencePlatform "
    "/private/var/db/modelmanagerd "
    "/private/var/folders/zz"
)


def volume_audit(ctx, df, chrome_summary=None, dups=None, data_root="/System/Volumes/Data"):
    """免 sudo 整卷对账与系统隐患自检：比较 /bin/df 数据卷已用空间与顶层可见占用，并核查 Purgeable、快照、Spotlight、.fseventsd 与幽灵大文件。"""
    t = time.monotonic()
    root = data_root if os.path.isdir(data_root) else "/"
    real_home = os.path.realpath(HOME)

    # 1. 复用 breadth_first 已测出的家目录一级子项 + 补统计家目录顶层散文件
    home_bytes = 0
    try:
        with os.scandir(HOME) as it:
            for e in it:
                if e.is_symlink():
                    continue
                if e.is_dir(follow_symlinks=False):
                    b = ctx.sizes.get(e.path)
                    if b:
                        home_bytes += b
                elif e.is_file(follow_symlinks=False):
                    try:
                        home_bytes += e.stat(follow_symlinks=False).st_blocks * 512
                    except OSError:
                        pass
    except OSError:
        pass
    dup_shared = (dups or {}).get("shared_bytes") or 0
    home_effective = max(0, home_bytes - dup_shared)

    # 2. 其余非家目录顶层位置并行 /usr/bin/du -xsk（避开重复计量家目录、$TMPDIR 与 Chrome 克隆）
    tmp_clean = TMP.rstrip("/")
    vf_user = os.path.dirname(tmp_clean)
    extra_targets = []
    for label, p in (
        ("/Applications", os.path.join(root, "Applications")),
        ("/System/Library (Data)", os.path.join(root, "System", "Library")),
        ("/opt", os.path.join(root, "opt")),
        ("/Library", os.path.join(root, "Library")),
        ("/usr (Data)", os.path.join(root, "usr")),
        ("/MobileSoftwareUpdate", os.path.join(root, "MobileSoftwareUpdate")),
        ("/private/var/db", "/private/var/db"),
        ("/private/var/vm", "/private/var/vm"),
        ("/private/var/log", "/private/var/log"),
        ("/private/var/protected", "/private/var/protected"),
        ("/private/tmp", "/private/tmp"),
        ("/private/var/folders (用户缓存 C/0)", os.path.join(vf_user, "C")),
        ("/private/var/folders (用户缓存 C/0)", os.path.join(vf_user, "0")),
    ):
        if os.path.isdir(p) and not os.path.islink(p):
            extra_targets.append((label, p))
    users_dir = os.path.join(root, "Users")
    real_users = os.path.realpath(users_dir) if os.path.isdir(users_dir) else None
    if real_users and real_home.startswith(real_users + "/"):
        try:
            for n in sorted(os.listdir(users_dir)):
                up = os.path.join(users_dir, n)
                if os.path.isdir(up) and not os.path.islink(up) and os.path.realpath(up) != real_home:
                    extra_targets.append(("/Users (其他用户)", up))
        except OSError:
            pass

    def _du_one(item):
        label, p = item
        rc, out, _ = run(["/usr/bin/du", "-xsk", p], timeout=30)
        b = 0
        if out.split():
            try:
                b = int(out.split()[0]) * 1024
            except ValueError:
                b = 0
        return label, p, b, rc == 124

    grouped = collections.OrderedDict()
    grouped["~（当前用户家目录）"] = home_effective
    tmp_bytes = ctx.sizes.get(tmp_clean) or 0
    grouped["$TMPDIR（用户临时目录）"] = tmp_bytes
    if chrome_summary and (chrome_summary.get("idle_count") or chrome_summary.get("held_count")):
        chrome_phys = chrome_summary["unique_vs_app_bytes"] if chrome_summary.get("probe_ok") else (
            chrome_summary["nominal_idle_bytes"] + chrome_summary["nominal_held_bytes"])
        grouped["Chrome 启动克隆（相对 App 独享）"] = chrome_phys

    timeouts = []
    with ThreadPoolExecutor(min(8, ctx.args.workers)) as ex:
        du_fut = [ex.submit(_du_one, item) for item in extra_targets]
        snap_fut = ex.submit(local_snapshots)
        spot_fut = ex.submit(spotlight_health, root, HOME)
        unlinked_fut = ex.submit(unlinked_open_files)
        purgeable = apfs_purgeable_bytes(root)
        fsev = fseventsd_stat(root)
        for fut in du_fut:
            label, p, b, to = fut.result()
            grouped[label] = grouped.get(label, 0) + b
            if to:
                timeouts.append(p)
        snaps = snap_fut.result()
        spot = spot_fut.result()
        unlinked = unlinked_fut.result()

    visible_total = sum(grouped.values())
    df_used = (df or {}).get("used") or 0
    unaccounted = df_used - visible_total
    gap_after_purgeable = (unaccounted - purgeable) if purgeable is not None else unaccounted
    need_sudo_hint = (
        gap_after_purgeable >= 10 * GB
        or bool(spot.get("warning"))
        or bool((fsev or {}).get("warning"))
    )
    breakdown = [{"label": k, "bytes": v} for k, v in grouped.items() if v > 0]
    breakdown.sort(key=lambda x: -x["bytes"])
    ctx.mark("volume_audit", t)
    return {
        "data_root": root,
        "df_used_bytes": df_used,
        "visible_bytes": visible_total,
        "home_nominal_bytes": home_bytes,
        "home_dup_shared_deducted": dup_shared,
        "unaccounted_bytes": unaccounted,
        "purgeable_bytes": purgeable,
        "gap_after_purgeable_bytes": gap_after_purgeable,
        "breakdown": breakdown,
        "timeouts": timeouts,
        "local_snapshots": snaps,
        "spotlight": spot,
        "fseventsd": fsev,
        "unlinked_open": unlinked,
        "need_sudo_hint": need_sudo_hint,
        "sudo_du_command": SUDO_HIDDEN_DU_CMD if need_sudo_hint else None,
    }


def tier3(ctx, claimed):
    out = []
    android_active = active_android_system_images(HOME)
    hf_sum = hf_hub_summary(os.path.join(HOME, ".cache", "huggingface", "hub"))
    for cat, g, note in TIER3_GLOBS:
        if HOME != _INIT_HOME and g.startswith(_INIT_HOME + "/"):
            g = HOME + g[len(_INIT_HOME):]
        for p in sorted(glob.glob(g)):
            if not os.path.isdir(p) or any(p == c or p.startswith(c + "/") or c.startswith(p + "/") for c in claimed):
                continue
            item_note = note
            if cat == "HF 模型" and p in hf_sum["models"]:
                info = hf_sum["models"][p]
                b = info["total_bytes"]
                extras = []
                if info["shared_blob_bytes"] > 0:
                    extras.append("含 hub/blobs 共享权重 %s，删除需一并清对应 blob" % human(info["shared_blob_bytes"]))
                if info["incomplete_bytes"] > 0:
                    extras.append("含未下完残片 .incomplete %s" % human(info["incomplete_bytes"]))
                if extras:
                    item_note += "（" + "；".join(extras) + "）"
            else:
                b = ctx.sizes.get(p)
                if b is None:
                    b = ctx.size(p)
            if (b or 0) >= ctx.args.min_gb * GB:
                kh = ctx.keep_reason(p)
                if not kh and cat == "Android 镜像" and os.path.normpath(p) in android_active:
                    kh = "AVD 正在引用该系统镜像（在用）"
                out.append({"category": cat, "path": p, "bytes": b, "note": item_note,
                            "keep_hint": kh})
    hb = os.path.join(HOME, ".cache", "huggingface", "hub", "blobs")
    if os.path.isdir(hb) and hf_sum["orphan_blobs_bytes"] >= ctx.args.min_gb * GB:
        out.append({
            "category": "HF 孤立共享权重",
            "path": hb,
            "bytes": hf_sum["orphan_blobs_bytes"],
            "note": "hub/blobs 中未被任何 models--* 软链引用的孤立权重（%d 个文件，共享总池 %s）；确认无外部引用后可清" % (
                hf_sum["orphan_blobs_count"], human(hf_sum["shared_blobs_total"])),
            "keep_hint": ctx.keep_reason(hb),
        })
    # 程序本体参考：/opt/homebrew（不在家目录，du 不覆盖，以前漏列）
    if os.path.isdir("/opt/homebrew"):
        out.append({"category": "程序本体（非缓存）", "path": "/opt/homebrew", "bytes": ctx.size("/opt/homebrew"),
                    "note": "Homebrew 安装的程序本体，只读参考；缩小用 `brew autoremove` / 卸载不用的包", "keep_hint": "程序本体，只列参考"})
    # 特殊文件：Codex 共享数据库
    for pat in (HOME + "/.codex/state*.sqlite", HOME + "/.codex/thread_history*.sqlite"):
        for f in sorted(glob.glob(pat)):
            out.append({"category": "Codex 共享库", "path": f, "bytes": os.path.getsize(f),
                        "note": "文件本身硬保护严禁手删；要缩小只能先决定删哪些 Codex 会话（`codex delete`），之后由原生回收", "keep_hint": "共享数据库，严禁直删"})
    if os.path.isdir(HOME + "/.sansheng/disk-cleanup"):
        for x in out:
            if x["path"] == HOME + "/.sansheng/disk-cleanup":
                parts = []
                for sub in ("runs", "quarantine", "history"):
                    b = ctx.size(os.path.join(x["path"], sub)) if os.path.isdir(os.path.join(x["path"], sub)) else None
                    if b:
                        parts.append("%s %s" % (sub, human(b)))
                zips = glob.glob(x["path"] + "/*.zip")
                if zips:
                    parts.append("候选 zip %d 个 %s" % (len(zips), human(sum(os.path.getsize(z) for z in zips))))
                x["note"] += "（" + "，".join(parts) + "）" if parts else ""
    return out


VIDEO_ROOT = os.path.join(COWORK, LOCAL["video_root"]) if LOCAL["video_root"] else None
VIDEO_CLASSES = [("作废", r"作废"), ("已交付/交付", r"已交付|交付|final|定稿"),
                 ("试做/重制/v1-v3/旧版", r"试做|试片|试播|重制|旧版|(^|[^0-9a-z])v[1-3]([^0-9]|$)|验证|对比|test")]


def classify_video(rel, mtime, now=None):
    """先看最近写入再看名字（第三轮根因 5：今天还在写的“新项目试播”因名字含“试播”被归进“试做/旧版”）。
    “作废”是明确标记，优先级最高。"""
    if re.search(VIDEO_CLASSES[0][1], rel, re.I):
        return VIDEO_CLASSES[0][0]
    now = now or time.time()
    if mtime and now - mtime < 86400:
        return "进行中（24 小时内有写入）"
    for name, rx in VIDEO_CLASSES[1:]:
        if re.search(rx, rel, re.I):
            return name
    if mtime and datetime.fromtimestamp(mtime).date() == datetime.fromtimestamp(now).date():
        return "当日产出"
    return "其他"


def voided_dirs(root, timeout=120):
    """任意深度带“作废”标记的目录（取最外层）。第三轮：只列第二层时，第五层的 .作废-重叠（3.2G、0 引用）看不见。"""
    rc, out, err = run([BSD_FIND, "-x", root, "-type", "d", "-name", "*作废*", "-prune"], timeout=timeout)
    # 第二个返回值：None = 查完；否则是“未查”的原因（rc≠0 或超时），不能当成“没有作废目录”
    unchecked = None if rc == 0 else ("超时" if rc == 124 else "find rc=%d %s" % (rc, (err or "").strip()[:80]))
    return sorted(set(l for l in out.splitlines() if l.strip())), unchecked


def video_products(ctx, root=VIDEO_ROOT, ref_root=None, timeout=120):
    """成品目录（本机配置 video_root）整体仍硬保护；这里只把第二层拆开列出，供用户判断。不产生删除命令。"""
    if not root or not os.path.isdir(root):
        return None
    t = time.monotonic()
    rows = []
    vd, vd_unchecked = voided_dirs(root)
    for a in sorted(os.listdir(root)):
        pa = os.path.join(root, a)
        if not os.path.isdir(pa) or os.path.islink(pa) or a.startswith("__"):
            continue
        kids = [os.path.join(pa, b) for b in sorted(os.listdir(pa)) if os.path.isdir(os.path.join(pa, b)) and not b.startswith(".DS")]
        for q in (kids or [pa]):
            rows.append({"path": q, "rel": os.path.relpath(q, root)})
    have = {r["path"] for r in rows}
    for q in vd:
        if q not in have:
            rows.append({"path": q, "rel": os.path.relpath(q, root), "deep_void": True})
    def fill(r):
        r["bytes"] = ctx.sizes.get(r["path"]) or ctx.size(r["path"])
        lw = ctx.last_write(r["path"])
        r["last_write"] = lw
        try:
            mt = datetime.fromisoformat(lw["time"]).timestamp() if lw and lw.get("time") else None
        except ValueError:
            mt = None
        r["class"] = classify_video(r["rel"], mt)
        return r
    with ThreadPoolExecutor(ctx.args.workers) as ex:
        rows = list(ex.map(fill, rows))
    # 引用次数：一次 rg，在工作区（排除成品目录自身、.git、node_modules）里搜每项的“区分度够的名字”
    pats = {}
    for r in rows:
        base = os.path.basename(r["path"])
        # 用“上级/本级”相对路径做键：runtime、assets 这类通用名单独搜会被大量误计
        key = r["rel"] if "/" in r["rel"] else base
        pats[key] = r
        r["ref_key"] = key
    ref_root = ref_root or os.path.dirname(root)
    partial = False
    counts = {}
    if pats:
        pf = os.path.join(ctx.args.out, "video-ref-patterns.txt")
        open(pf, "w", encoding="utf-8").write("\n".join(pats) + "\n")
        rc, out, _ = run(["rg", "-o", "-F", "--no-filename", "--no-line-number", "-f", pf, "--max-filesize", "4M",
                          "-g", "!" + os.path.basename(root) + "/**", "-g", "!.git", "-g", "!node_modules",
                          "-g", "!*.mp4", "-g", "!*.mov", "-g", "!*.png", "-g", "!*.jpg", ref_root], timeout=timeout)
        partial = rc == 124 or rc == 127
        for ln in out.splitlines():
            counts[ln] = counts.get(ln, 0) + 1
    for r in rows:
        r["refs"] = counts.get(r["ref_key"], 0) if not partial or counts else None
        r["suggest"] = "建议用户确认（作废且 0 引用）" if r["class"] == "作废" and r["refs"] == 0 else ""
    ctx.mark("video_products", t)
    for r in rows:   # 深层作废目录的体积已含在它所属的第二层目录里，合计时不重复
        r["nested"] = bool(r.get("deep_void"))
    return {"root": root, "rows": sorted(rows, key=lambda x: -(x["bytes"] or 0)), "refs_partial": partial, "void_partial": bool(vd_unchecked), "void_unchecked": vd_unchecked}


def worktree_breakdown(ctx, rows, prefer=LOCAL["prefer_worktree"], timeout=120):
    """最大（优先名字含 prefer）的链接 worktree 拆解，只读。"""
    cand = [r for r in rows if r.get("path") and os.path.isdir(r["path"])]
    if not cand:
        return None
    pick = [r for r in cand if prefer and prefer in r["path"]] or cand
    w = max(pick, key=lambda r: r.get("bytes") or 0)
    p, repo = w["path"], w["repo"]
    t = time.monotonic()
    res = {"path": p, "repo": repo, "bytes": w.get("bytes"), "partial": [], "backup": backup_status(p)}
    rc, out, _ = run(["git", "-C", p, "status", "--porcelain", "--untracked-files=all"], timeout=timeout)
    if rc == 124:
        res["partial"].append("git status 超时")
    ls = [l for l in out.splitlines() if l.strip()]
    res["tracked_changes"] = sum(1 for l in ls if not l.startswith("??"))
    res["untracked"] = sum(1 for l in ls if l.startswith("??"))
    rc, out, _ = run(["git", "-C", p, "count-objects", "-vH"], timeout=60)
    res["count_objects"] = dict(l.split(": ", 1) for l in out.splitlines() if ": " in l) if rc == 0 else None
    res["ignored_bytes"] = w.get("ignored_bytes")
    res["ignored_paths"] = w.get("ignored_paths")
    res["ignored_error"] = w.get("ignored_error")
    ts = time.monotonic()
    res["stale_subtasks"] = stale_subtasks(ctx, p, stale_days=getattr(ctx.args, "stale_days", 7))
    ctx.mark("stale_subtasks", ts)
    tops = []
    for n in sorted(os.listdir(p)):
        q = os.path.join(p, n)
        if n == ".git" or os.path.islink(q):
            continue
        b = ctx.sizes.get(q)
        if b is None:
            rc, o, _ = run(["du", "-xsk", q], timeout=timeout)
            b = int(o.split()[0]) * 1024 if o.split() else None
            if rc == 124:
                res["partial"].append("du %s 超时" % n)
        m = os.path.join(repo, n)
        mb = None
        if os.path.exists(m):
            mb = ctx.sizes.get(m)
            if mb is None:
                rc, o, _ = run(["du", "-xsk", m], timeout=timeout)
                mb = int(o.split()[0]) * 1024 if o.split() else None
        tops.append({"name": n, "bytes": b, "main_bytes": mb, "measured_at": datetime.now().strftime("%H:%M:%S"),
                     "rendering": under_any(m, getattr(ctx, "rendering", []))})
    res["tops"] = sorted(tops, key=lambda x: -(x["bytes"] or 0))[:20]
    ctx.mark("worktree_breakdown", t)
    return res


def unclassified(ctx, claimed):
    """du 结果里最深、≥ min-gb、未被任何档覆盖的目录（先宽后深的“最大处”）。"""
    big = {p: b for p, b in ctx.sizes.items() if b is not None and b >= ctx.args.min_gb * GB and p != HOME and p.startswith(HOME + "/")}
    leaves = []
    for p, b in big.items():
        if any(p == c or p.startswith(c + "/") or c.startswith(p + "/") for c in claimed):
            continue
        kids = [q for q in big if q.startswith(p + "/")]
        if kids and sum(big[k] for k in kids if os.path.dirname(k) == p) >= 0.6 * b:
            continue  # 主要体积在子目录里，报更深的那层
        if "/huggingface/hub/blobs" in p or p.endswith("/huggingface/hub"):
            continue  # HF 共享 blob 存储：与“HF 模型”行重复计量，只在模型行旁注明
        leaves.append({"path": p, "bytes": b, "open": ctx.open_under(p), "keep_hint": ctx.keep_reason(p)})
    return sorted(leaves, key=lambda x: -x["bytes"])[:40]


def _leaf_growth(rows):
    """去掉被子项覆盖的父项（父增长主要来自已列子项时只报子项），避免合计重复。"""
    rows = sorted(rows, key=lambda x: len(x["path"]), reverse=True)
    keep = []
    for r in rows:
        kids = [k for k in keep if k["path"].startswith(r["path"] + "/")]
        rest = r["delta"] - sum(k["delta"] for k in kids)
        if kids and rest < 0.5 * GB:
            continue
        if kids:
            r = dict(r, delta=rest, note="除已列子项外")
        keep.append(r)
    return sorted(keep, key=lambda x: -x["delta"])


def growth(ctx, prev_path, df):
    """(a) 对比 --prev：新出现目录 + 已有目录增长（≥ min-gb），并给已列合计 vs 磁盘变化差额。"""
    if not prev_path or not os.path.exists(prev_path):
        return None
    try:
        pj = json.load(open(prev_path, encoding="utf-8"))
    except (OSError, ValueError):
        return None
    prev = pj.get("du_sizes", {})
    th = ctx.args.min_gb * GB
    new = [{"path": p, "bytes": b, "delta": b, "kind": "new"} for p, b in ctx.sizes.items()
           if b and b >= th and p not in prev and os.path.dirname(p) in prev]
    grown = [{"path": p, "bytes": b, "before": prev[p], "delta": b - prev[p], "kind": "grown"}
             for p, b in ctx.sizes.items() if b and p in prev and b - prev[p] >= th]
    # 新目录的父目录增长里已含新目录，先从父增长里扣掉
    rows = _leaf_growth(new + grown)
    rend = getattr(ctx, "rendering", [])
    for r in rows:
        if under_any(r["path"], rend):
            r["rendering"] = True
            r["note"] = ((r.get("note") or "") + "；在渲染（波动），不计入增长").lstrip("；")
    listed = sum(r["delta"] for r in rows if not r.get("rendering"))
    pdf = (pj.get("df") or {}).get("used")
    ddf = df["used"] - pdf if pdf is not None else None
    gap = (ddf - listed) if ddf is not None else None
    return {"prev": prev_path, "prev_at": pj.get("created_at"), "new": [r for r in rows if r["kind"] == "new"],
            "grown": [r for r in rows if r["kind"] == "grown"], "listed_bytes": listed,
            "df_used_delta": ddf, "gap": gap, "gap_note": growth_gap_note(gap),
            "rendering_bytes": sum(r["delta"] for r in rows if r.get("rendering"))}


def df_both(path):
    """统一口径：/bin/df（BSD，本数据卷已用）。另记 PATH 里 GNU df 的值并解释差异。"""
    rc, out, _ = run(["/bin/df", "-k", path])
    f = out.splitlines()[-1].split()
    d = {"used": int(f[2]) * 1024, "avail": int(f[3]) * 1024, "total": int(f[1]) * 1024, "source": "/bin/df -k " + path, "device": f[0]}
    rc, out, _ = run(["df", "-k", path])   # PATH 里的 df（可能是 GNU coreutils），仅供参考
    try:
        g = out.splitlines()[-1].split()
        d["path_df"] = {"device": g[0], "used": int(g[2]) * 1024, "avail": int(g[3]) * 1024, "size": int(g[1]) * 1024, "mount": g[-1]}
    except (IndexError, ValueError):
        d["path_df"] = None
    return d


def df_note(df):
    """只陈述事实，不下未证实的因果结论。"""
    s = "口径：全报告统一用 `/bin/df`（BSD）读数据卷 %s 的已用/可用，单位 GiB。" % df["device"]
    g = df.get("path_df")
    if g and g["used"] != df["used"]:
        s += ("PATH 里的 df（%s，常为 Homebrew GNU coreutils）显示已用 %s，与 /bin/df 相差 %s；"
              "GNU df 的 Used ≈ Size − Avail，与 BSD df 口径不同，仅供参考，差异根因未证实，本报告不据此下结论。") % (
            g["device"], human(g["used"]), human(g["used"] - df["used"]))
    return s


def phases_text(ph):
    names = {"lsof": "lsof", "du_breadth": "并行 du", "tier1_checks": "第1档核对", "worktrees": "工作树",
             "video_products": "成品目录拆分", "worktree_breakdown": "worktree 拆解", "rendering": "在渲染探测", "archives": "存档核对",
             "stale_subtasks": "旧子任务", "dups": "重复副本", "archive_index": "存档定位索引",
             "chrome_clones": "Chrome 克隆物理去重", "volume_audit": "整卷对账", "orca": "Orca 工作区"}
    return "、".join("%s %ss" % (names.get(k, k), v) for k, v in ph.items())


def quarantine_summary(home=None, cowork=None):
    """汇总历次回执中未清除且仍在磁盘上的 .待删-* 隔离项（含已满 7 天可清除数量与体积）。"""
    home = home or HOME
    cowork = cowork or COWORK
    globs = [os.path.join(home, ".sansheng", "disk-cleanup", "**", "quick-receipt.jsonl")]
    if cowork and os.path.isdir(cowork):
        globs.append(os.path.join(cowork, "_workspace", "disk-watch", "**", "quick-receipt.jsonl"))
    now = time.time()
    cut_7d = now - 7 * 86400
    seen_targets = {}
    for g in globs:
        for rf in sorted(glob.glob(g, recursive=True)):
            rows = []
            try:
                for ln in open(rf, encoding="utf-8", errors="replace"):
                    if ln.strip():
                        rows.append(json.loads(ln))
            except (OSError, ValueError):
                continue
            purged = {r.get("moved_to") for r in rows if r.get("status") == "purged"}
            for r in rows:
                if r.get("status") != "quarantined":
                    continue
                q = r.get("moved_to")
                if not q or q in purged or q in seen_targets or not os.path.lexists(q):
                    continue
                try:
                    at = datetime.fromisoformat(r["at"]).timestamp()
                except (KeyError, ValueError):
                    at = now
                seen_targets[q] = {"bytes": r.get("bytes") or 0, "expired": at <= cut_7d}
    return {
        "count": len(seen_targets),
        "bytes": sum(v["bytes"] for v in seen_targets.values()),
        "expired_7d_count": sum(1 for v in seen_targets.values() if v["expired"]),
        "expired_7d_bytes": sum(v["bytes"] for v in seen_targets.values() if v["expired"]),
    }


def cold_ledger_summary(ledger_path=None):
    """只读汇总 ~/.sansheng/netdisk/cold-ledger.json 各状态批次数与字节数。"""
    p = ledger_path or os.path.join(HOME, ".sansheng", "netdisk", "cold-ledger.json")
    if not os.path.isfile(p):
        return None
    try:
        batches = (json.load(open(p, encoding="utf-8")).get("batches") or {}).values()
    except (OSError, ValueError):
        return None
    out = {}
    for st in ("planned", "staged", "partial", "offloaded"):
        bs = [b for b in batches if b.get("status") == st]
        out[st] = {"count": len(bs), "bytes": sum(b.get("bytes") or 0 for b in bs)}
    return out


def handoff_paths(explicit):
    patterns = list(LOCAL.get("production_manifest_globs") or [])
    patterns.extend(os.path.join(g, "production-handoff.json") for g in LOCAL.get("production_globs") or [])
    return production_handoff.discover(COWORK, patterns, explicit)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default="/tmp/sansheng-triage/" + datetime.now().strftime("%Y%m%d-%H%M%S"))
    ap.add_argument("--quiet-hours", type=float, default=6, help="第1档默认静默期；卡片有更严阈值时取较严者")
    ap.add_argument("--min-gb", type=float, default=0.5)
    ap.add_argument("--min-tier1-mb", type=float, default=20)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--du-timeout", type=int, default=600)
    ap.add_argument("--prev", help="上次 triage.json，用于列“本次新出现的大目录”")
    ap.add_argument("--no-video", action="store_true", help="跳过成品目录拆分")
    ap.add_argument("--no-wt-breakdown", action="store_true", help="跳过最大 worktree 拆解")
    ap.add_argument("--stale-days", type=int, default=7, help="活跃工作树里多少天无写入的子任务算“停写的旧子任务”")
    ap.add_argument("--no-dups", action="store_true", help="跳过重复副本扫描")
    ap.add_argument("--no-volume-audit", action="store_true", help="跳过整卷对账与系统隐患自检（Spotlight/Purgeable/快照/幽灵文件）")
    ap.add_argument("--archive-deep", action="store_true", help="同盘存档 tgz 逐文件对比原路径（解压流，慢；结果缓存在 $TMPDIR）")
    ap.add_argument("--update-latest", help="显式给出 latest-triage.json 链接路径时，指向本次 --out/triage.json（唯一的写操作，默认不写）")
    ap.add_argument("--production-manifest", action="append", default=[], help="项目生产交付清单，可重复")
    args = ap.parse_args()
    if os.path.realpath(args.out).startswith(os.path.realpath(HOME) + "/") and "--out" not in " ".join(sys.argv):
        sys.exit("只读模式拒绝写家目录")
    os.makedirs(args.out, exist_ok=True)
    ctx = Ctx(args)
    t = time.monotonic(); ctx.snapshot_lsof(); ctx.mark("lsof", t)
    df = df_both(HOME)
    t = time.monotonic(); ctx.rendering = rendering_dirs(); ctx.mark("rendering", t)
    breadth_first(ctx)
    t = time.monotonic(); ctx.orca = orca_snapshot(HOME); ctx.mark("orca", t)
    t1, k1, t1_demoted, t1_wait = tier1(ctx)
    t2, k2, prune = worktrees(ctx)
    backup_state(); _BACKUP["fails"] = backup_failures()
    for r in t2 + k2:
        r["backup"] = backup_status(r["path"])
    claimed = [x["path"] for x in t1 + k1 + t1_wait + t2 + k2]
    t3_all = t1_demoted + tier3(ctx, claimed + [x["path"] for x in t1_demoted])
    t3 = [x for x in t3_all if not x.get("keep_hint")]
    t3_ref = [x for x in t3_all if x.get("keep_hint")]   # 受保护：只读参考，不与“需决定”混在一起
    un = unclassified(ctx, claimed + [x["path"] for x in t3_all])
    # 防误删红线：任何可删/待决定档都过一遍生产目录保护与引用检查
    t1, p1, r1 = apply_red_lines(t1)
    t2, p2, r2 = apply_red_lines(t2)
    t3, p3, r3 = apply_red_lines(t3)
    un, p4, r4 = apply_red_lines(un)
    protected_production, referenced_ask = p1 + p2 + p3 + p4, r1 + r2 + r3 + r4
    handoffs = [production_handoff.read(p) for p in handoff_paths(args.production_manifest)]
    for group in (t1, t1_wait, t2, t3, un):
        kept = []
        for row in group:
            why = production_handoff.protection(row["path"], handoffs)
            if why:
                protected_production.append(dict(row, red_line=why))
            else:
                kept.append(row)
        group[:] = kept
    gr = growth(ctx, args.prev, df)
    nd = gr["new"] if gr else None
    vp = None if args.no_video or not VIDEO_ROOT else video_products(ctx)
    wb = None if args.no_wt_breakdown else worktree_breakdown(ctx, getattr(ctx, "wt_rows", []))
    keep_all = k1 + k2
    def enrich(x):
        if (x.get("bytes") or 0) >= ctx.args.min_gb * GB:
            x["holders"] = ctx.who_uses(x["path"])
            if "last_write" not in x:
                x["last_write"] = ctx.last_write(x["path"])
        if flow_artifact(x["path"]):
            x["flow_artifact"] = True
        return x
    with ThreadPoolExecutor(min(4, ctx.args.workers)) as ex:
        keep_all = list(ex.map(enrich, keep_all))
    flows = [x for x in keep_all + t2 + t3 + un if flow_artifact(x["path"])]
    t = time.monotonic(); ag_sessions = agent_sessions(HOME, running_apps(), size_fn=ctx.size); ctx.mark("agent_sessions", t)
    t = time.monotonic(); arch = archive_check(deep=args.archive_deep); ctx.mark("archives", t)
    t = time.monotonic(); dups = None if args.no_dups else dup_scan(ctx); ctx.mark("dups", t)
    t = time.monotonic()
    cc_idle = [x["path"] for x in t1 if x.get("parent") == CHROME_CLONE_ROOT]
    cc_held = getattr(ctx, "chrome_clone_held", [])
    chrome_sum = chrome_clone_physical_summary(cc_idle, cc_held) if (cc_idle or cc_held) else None
    if chrome_sum:
        ctx.mark("chrome_clones", t)
    va = None if args.no_volume_audit else volume_audit(ctx, df, chrome_summary=chrome_sum, dups=dups)
    # 第三轮根因 8：扫描期间出现又消失的临时目录（如 App 内容更新快照 7.2G）不能当“新增大目录”或“未归类”
    vanished = []
    if gr:
        for k in ("new", "grown"):
            for r in gr[k]:
                if not os.path.exists(r["path"]):
                    r["vanished"] = True; vanished.append(r["path"])
        gone = sum(r["delta"] for k in ("new", "grown") for r in gr[k] if r.get("vanished") and not r.get("rendering"))
        if gone:
            gr["listed_bytes"] -= gone
            if gr["df_used_delta"] is not None:
                gr["gap"] = gr["df_used_delta"] - gr["listed_bytes"]
                gr["gap_note"] = growth_gap_note(gr["gap"])
    un_gone = [x["path"] for x in un if not os.path.exists(x["path"])]
    un = [x for x in un if os.path.exists(x["path"])]
    vanished += un_gone
    for x in t3 + t3_ref:
        x.setdefault("backup", backup_status(x["path"]))
    df_end = df_both(HOME)
    elapsed = round(time.monotonic() - ctx.t0, 1)
    dtop = denied_top(ctx.denied)
    qsum = quarantine_summary()
    csum = cold_ledger_summary()
    orca_worktrees = [r for r in getattr(ctx, "wt_rows", []) if r.get("orca_managed")]
    res = {"schema": "triage/2", "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
           "units": "GiB (1024^3)", "elapsed_seconds": elapsed, "phases": ctx.phase, "df": df, "tmpdir": TMP,
           "df_end": df_end, "rendering": ctx.rendering, "rendering_unchecked": list(RENDERING_UNCHECKED), "archives": arch, "backup_failures": _BACKUP.get("fails"),
           "cleanup_log": CLEANUP_LOG if CLEANUP_LOG and os.path.isfile(CLEANUP_LOG) else None,
           "quarantine_summary": qsum, "cold_ledger_summary": csum,
           "production_handoffs": handoffs, "agent_sessions": ag_sessions, "chrome_clone_summary": chrome_sum, "volume_audit": va,
           "orca": (dict(ctx.orca, worktrees=orca_worktrees) if ctx.orca else ({"worktrees": orca_worktrees} if orca_worktrees else None)),
           "tier1": t1, "tier1_wait_app": t1_wait, "tier2": t2, "tier2_prune": prune, "tier3": t3, "tier3_protected_ref": t3_ref, "protected_production": protected_production, "referenced_ask": referenced_ask,
           "keep": keep_all, "flow_artifacts": [x["path"] for x in flows], "growth": gr, "unclassified": un,
           "video_products": vp, "worktree_breakdown": wb, "duplicates": dups, "vanished_during_scan": sorted(set(vanished)),
           "new_dirs": nd, "coverage": {"denied_count": len(ctx.denied), "denied_samples": ctx.denied[:15], "denied_top": dtop,
                                        "du_timeouts": ctx.du_timeouts, "lsof_ok": ctx.lsof_ok},
           "du_sizes": {p: b for p, b in ctx.sizes.items() if b and b >= 100 * 1024 * 1024}}
    json.dump(res, open(os.path.join(args.out, "triage.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    md = render(res, args)
    open(os.path.join(args.out, "triage.md"), "w", encoding="utf-8").write(md)
    print(os.path.join(args.out, "triage.md"))
    if args.update_latest:   # 显式要求才写：让 latest 指向“本次输出目录”，避免指错日期
        lk = os.path.abspath(os.path.expanduser(args.update_latest))
        tmp = lk + ".tmp-%d" % os.getpid()
        os.symlink(os.path.relpath(os.path.join(args.out, "triage.json"), os.path.dirname(lk)), tmp)
        os.replace(tmp, lk)
        print("latest 链接 → %s" % os.readlink(lk))
    s = lambda xs: sum((x.get("bytes") or 0) for x in xs)
    t1_eff = tier1_effective_bytes(t1, chrome_sum)
    t1_txt = ("%s（名义 %s）" % (human(t1_eff), human(s(t1)))) if (chrome_sum and chrome_sum.get("shared_idle_bytes")) else human(s(t1))
    print("耗时 %ss；第1档 %s（%d 项，另 %d 项待 App 退出）；第2档 %s（%d 项）；AI 会话 %s（%d 项）；第3档 %s；保留 %d 项" % (
        elapsed, t1_txt, len(t1), len(t1_wait), human(s(t2)), len(t2), human(s(ag_sessions)), len(ag_sessions), human(s(t3)), len(keep_all)))
    print("下一步：阅读报告并按需深查后，向用户汇报方案；获本轮确认后经 scripts/quick_act.py plan → run 安全执行。")


def _lw(x):
    w = x.get("last_write")
    return ("%s `%s`%s" % (w["time"].replace("T", " ")[:16], display(w["file"])[-50:], "（超时，可能更晚）" if w["partial"] else "")) if w and not w.get("unchecked") else ("未查" if w else "—")


def _who(x):
    hs = x.get("holders") or []
    return "<br>".join("%s PID %d（%d 个文件）`%s`" % (h["name"], h["pid"], h["files"], h["cmdline"][:90].replace("|", "\\|")) for h in hs) or "—"


def render_dups(dp):
    """重复副本一节（名义重复 / 已共享 / 扣除后可省 分开写）；无内容返回空列表。"""
    L = []
    if dp and (dp["dup_files"] or dp.get("shared_files")):
        L += ["", "## 重复副本（APFS 克隆去重，不删任何路径）· 名义重复 %s，已共享 %s（无需处理），扣除后可省 %s（%d 组、%d 个副本，≥20MB）" % (
            human(dp["nominal_bytes"]), human(dp.get("shared_bytes", 0)), human(dp.get("savable_bytes", dp["nominal_bytes"])), dp["groups"], dp["dup_files"]), "",
              "同一内容在多个目录各存一份（常见：成品库 / 交付 / 分发暂存 / 工作树）。删副本会破坏交付目录和流水线路径；"
              "改成 APFS 克隆后每个路径照常可用，磁盘只占一份。这里是抽样哈希，`plan` 会全量 sha256 复核。"
              "**已共享**指副本与保留端在抽样点（开头/中间/结尾，>256MiB 的大文件取 8 处）上的物理块相同（抽样判定、非全量；早就是克隆，%d 个、%s），不计入可省量；"
              "取不到物理位置的 %d 个按未共享计、共享状态未知，可省量以执行后磁盘实测为准。" % (
                  dp.get("shared_files", 0), human(dp.get("shared_bytes", 0)), dp.get("unknown_share_files", 0)), "",
              "| 副本所在位置 | 可省（未共享） |", "|---|---|"]
        if dp["dup_files"]:
            L += ["| `%s` | %s |" % (k, human(v)) for k, v in dp["by_location"]]
            L += ["", "示例（保留 ← 副本）："] + ["- `%s` ← `%s`（%s）" % (display(x["keep"]), display(x["dup"]), human(x["size"])) for x in dp["samples"]]
            L += ["", "命令（用户批准后按顺序跑）：", "", "1. 计划（只读，全量哈希）：`%s`" % dp["plan_command"],
                  "2. 预演：`%s`" % dp["dry_command"], "3. 执行：`%s`" % dp["command"]]
        else:
            L += ["| （无可省副本，全部已共享） | 0 |"]
    return L


def tier1_effective_bytes(t1, chrome_summary=None):
    """计算第 1 档预计真实释放体积：Chrome 克隆残留按 APFS 物理块去重后的独享体积计，其余按 du 体积计。"""
    if not chrome_summary or not chrome_summary.get("probe_ok") or not chrome_summary.get("idle_count"):
        return sum((x.get("bytes") or 0) for x in t1)
    non_chrome = sum((x.get("bytes") or 0) for x in t1 if x.get("parent") != CHROME_CLONE_ROOT)
    return non_chrome + (chrome_summary.get("unique_idle_bytes") or 0)


def render_volume_audit(va):
    """渲染免 sudo 整卷对账与系统隐患自检一节。"""
    if not va:
        return []
    df_u = va.get("df_used_bytes") or 0
    vis = va.get("visible_bytes") or 0
    unacc = va.get("unaccounted_bytes") or 0
    purg = va.get("purgeable_bytes")
    gap = va.get("gap_after_purgeable_bytes")
    L = ["", "## 整卷对账与系统隐患自检（免 sudo 只读）", ""]
    gap_str = "%s%s" % ("+" if unacc >= 0 else "-", human(abs(unacc)))
    purg_str = human(purg) if purg is not None else "未知"
    rem_str = ("%s%s" % ("+" if gap >= 0 else "-", human(abs(gap)))) if gap is not None else "?"
    L.append("- **对账总览**：`/bin/df` 数据卷已用 **%s** vs 可见顶层合计 **%s** → 未见差额 **%s**；其中 macOS Purgeable（可清除空间）**%s**，扣减后剩余差额 **%s**" % (
        human(df_u), human(vis), gap_str, purg_str, rem_str))
    if unacc < 0:
        L.append("  - 差额为负通常说明家目录或应用内存在未计入去重的 APFS 克隆共享块或稀疏文件，并非异常。")
    if va.get("home_dup_shared_deducted"):
        L.append("  - 顶层合计已扣除重复副本扫描识别出的已共享 APFS 克隆 %s。" % human(va["home_dup_shared_deducted"]))
    L += ["", "| 顶层区域 | 可见估算 |", "|---|---|"]
    L += ["| `%s` | %s |" % (r["label"], human(r["bytes"])) for r in (va.get("breakdown") or [])]
    snaps = va.get("local_snapshots") or {}
    if snaps.get("checked"):
        if snaps.get("count"):
            L.append("")
            L.append("- **APFS 本地快照**：发现 **%d 个**（会锁住已删文件物理块，如确认无需回滚可由用户手动执行 `sudo tmutil deletelocalsnapshots <日期>`）：%s" % (
                snaps["count"], "、".join("`%s`" % x for x in snaps["snapshots"][:5])))
        else:
            L.append("")
            L.append("- **APFS 本地快照**：0 个")
    spot = va.get("spotlight") or {}
    if spot:
        s_state = "启用" if spot.get("enabled") is True else ("禁用" if spot.get("enabled") is False else "未查")
        d_txt = "、".join("%s CPU %.0f%% / %s" % (d["name"], d["cpu"], human(d["rss_bytes"])) for d in (spot.get("daemons") or [])) or "无活跃守护进程"
        log_info = spot.get("log") or {}
        log_txt = "近 30 分钟索引/合并错误 %d 条（另普通文件消失 %d 条）" % (
            log_info.get("index_errors", 0), log_info.get("benign_missing", 0)) if log_info else "日志未查"
        warn_tag = " ⚠ **%s**" % spot["warning"] if spot.get("warning") else ""
        L.append("- **Spotlight 健康度**：索引%s；%s；%s；用户 CoreSpotlight %s%s" % (
            s_state, d_txt, log_txt, human(spot.get("user_corespotlight_bytes") or 0), warn_tag))
    fsev = va.get("fseventsd")
    if fsev:
        f_warn = " ⚠ **%s**" % fsev["warning"] if fsev.get("warning") else "（正常）"
        L.append("- **`.fseventsd` 元数据**：目录项数 %d / 目录表 %s%s" % (fsev["nlink"], human(fsev["dir_meta_bytes"]), f_warn))
    ul = va.get("unlinked_open") or {}
    if ul.get("checked"):
        if ul.get("count"):
            top_u = "；".join("`%s`（%s，%s）" % (display(r["path"]), human(r["bytes"]), ",".join(h["cmd"] for h in r["holders"][:2])) for r in ul.get("top", [])[:5])
            L.append("- **已删未释放幽灵文件（≥50 MiB）**：%d 个，合计 %s — %s" % (ul["count"], human(ul["total_bytes"]), top_u))
        else:
            L.append("- **已删未释放幽灵文件（≥50 MiB）**：0 个")
    if va.get("sudo_du_command"):
        L.append("- **系统黑盒只读排查命令（Skill 不代跑 `sudo`，需核实时请在终端手动执行）**：`%s`" % va["sudo_du_command"])
    return L


def render_orca_workspaces(orca):
    """渲染 Orca 托管工作树与自动清理策略（仅在检测到 Orca 时输出，非 Orca 用户零干扰）。"""
    if not orca:
        return []
    wts = sorted(orca.get("worktrees") or [], key=lambda x: -(x.get("bytes") or 0))
    rules = orca.get("cleanup_rules") or {}
    if not wts and not rules:
        return []
    total_b = sum((w.get("bytes") or 0) for w in wts)
    L = ["", "## Orca 托管工作树与自动清理策略（只读）· 工作树合计 %s（%d 棵）" % (human(total_b), len(wts)), ""]
    L.append("每个非稀疏 `git worktree` 都会在磁盘上独立写出一份完整仓库副本（非 APFS 克隆）；确认移除时优先走原生 `orca worktree rm`，不绕过 Orca 用裸 `git worktree remove` 或 `rm`。")
    if wts:
        L += ["", "| 工作区 | 大小 | Orca 状态 | Git / 远端状态 | 原生处置建议 |", "|---|---|---|---|---|"]
        for w in wts:
            active_agents = [a for a in (w.get("orca_agents") or []) if a.get("state") == "working"]
            ost = ("运行中（%s）" % "、".join(a.get("name") or a.get("type") or "agent" for a in active_agents[:2])) if (w.get("orca_status") == "working" or active_agents) else (w.get("orca_status") or "—")
            gparts = []
            if w.get("dirty"):
                gparts.append("%d 处未提交" % w["dirty"])
            elif w.get("dirty") == 0:
                gparts.append("工作树干净")
            if w.get("on_origin_main"):
                gparts.append("已入 origin/main")
            elif w.get("remote_branches") or w.get("tag"):
                gparts.append("已在远端/tag")
            else:
                gparts.append("含未合并提交")
            can_rm = (
                w.get("orca_rm_command")
                and not active_agents
                and w.get("orca_status") != "working"
                and not w.get("dirty")
                and (w.get("on_origin_main") or w.get("remote_branches") or w.get("tag"))
                and not w.get("open")
            )
            advice = ("用户确认后可执行：`%s`" % w["orca_rm_command"]) if can_rm else (
                "运行中不动" if (w.get("orca_status") == "working" or active_agents) else (
                    "含未合并提交，等汇合后再移除" if not (w.get("on_origin_main") or w.get("remote_branches") or w.get("tag")) else "有未提交或打开文件，先核对"
                )
            )
            L.append("| `%s` | %s | %s | %s | %s |" % (
                display(w["path"]), human(w.get("bytes")), ost, "；".join(gparts), advice))
    if isinstance(rules, dict) and rules:
        rule_keys = ("orchestrationWorkers", "merged", "inactive", "unchanged", "botWorkspaces", "automationRuns")
        on_list = [k for k in rule_keys if isinstance(rules.get(k), dict) and rules[k].get("enabled")]
        off_list = [k for k in rule_keys if isinstance(rules.get(k), dict) and not rules[k].get("enabled")]
        L.append("")
        if not on_list and off_list:
            L.append("- **Orca 自动清理规则**：当前全部关闭（`%s`），完工工作树会持续累积；可用 `orca workspace cleanup preview --json` 预览，由用户决定是否按需开启。" % " / ".join(off_list))
        else:
            L.append("- **Orca 自动清理规则**：已开启 `%s`；未开启 `%s`（只读预览：`orca workspace cleanup preview --json`）。" % (
                " / ".join(on_list) or "无", " / ".join(off_list) or "无"))
    return L


def render(res, args):
    s = lambda xs: sum((x.get("bytes") or 0) for x in xs)
    df, t1, tw, t2, t3, t3r = res["df"], res["tier1"], res["tier1_wait_app"], res["tier2"], res["tier3"], res["tier3_protected_ref"]
    keep_all, gr, un, vp, wb = res["keep"], res["growth"], res["unclassified"], res["video_products"], res["worktree_breakdown"]
    cov = res["coverage"]
    cc = res.get("chrome_clone_summary")
    t1_eff = tier1_effective_bytes(t1, cc)
    if cc and cc.get("idle_count") and cc.get("probe_ok"):
        t1_head = "预计实释 %s（名义合计 %s；其中 %d 份 Chrome 克隆残留为 APFS 共享块，删完独享约 %s）" % (
            human(t1_eff), human(s(t1)), cc["idle_count"], human(cc["unique_idle_bytes"]))
    elif cc and cc.get("idle_count") and not cc.get("probe_ok"):
        t1_head = "名义合计 %s（含 %d 份 Chrome 克隆残留，APFS 物理块不可测，实释通常远小于名义值）" % (human(s(t1)), cc["idle_count"])
    else:
        t1_head = "合计 %s" % human(s(t1))
    L = ["# 叁笙清理 · 快速分档体检（只读）", "",
         "时间 %s；耗时 %ss（%s）；数据卷已用 %s / 可用 %s（/bin/df）" % (
             res["created_at"], res["elapsed_seconds"], phases_text(res["phases"]), human(df["used"]), human(df["avail"])),
         "", df_note(df),
         "", "**开头/结尾 df**：开头已用 %s / 可用 %s → 结尾已用 %s / 可用 %s（扫描期间变化 %s%s）" % (
             human(df["used"]), human(df["avail"]), human(res["df_end"]["used"]), human(res["df_end"]["avail"]),
             "+" if res["df_end"]["used"] >= df["used"] else "-", human(abs(res["df_end"]["used"] - df["used"]))),
         "", "**在渲染/波动**（最近 10 分钟有写入的生产目录，大小与增长不可信、不计入增长）：" + ("；".join("`%s`" % display(d) for d in res["rendering"]) or "无")
         + (("；其中 %d 个目录 find 失败、**未查**（权限拒绝或路径消失），保守按在渲染处理" % len(res["rendering_unchecked"])) if res.get("rendering_unchecked") else ""),
         "", ("清理日志：`%s` 存在" % display(res["cleanup_log"])) if res.get("cleanup_log") else "**⚠ 清理日志 `%s` 不存在（红线 5 未落地）**" % display(CLEANUP_LOG or ""), "",
         "隔离区（`.待删-*` 回执在盘项）：%d 项 / %s（其中满 7 天可立即 `quick_act.py purge --all`：%d 项 / %s）" % (
             (res.get("quarantine_summary") or {}).get("count", 0),
             human((res.get("quarantine_summary") or {}).get("bytes", 0)),
             (res.get("quarantine_summary") or {}).get("expired_7d_count", 0),
             human((res.get("quarantine_summary") or {}).get("expired_7d_bytes", 0))),
         *(["冷存台账健康摘要：" + "；".join("%s %d 批（%s）" % (k, v["count"], human(v["bytes"])) for k, v in (res.get("cold_ledger_summary") or {}).items())] if res.get("cold_ledger_summary") else []),
         *render_volume_audit(res.get("volume_audit")),
         "",
         "第1档统一规则：白名单类别 + 无进程打开 + 对应 App 未运行 + 静默期无写入（默认 %g 小时；卡片更严时取较严者，如视频渲染/Library/Caches 24 小时）。"
         "每项先跑“检查”命令（无输出才继续），再跑“删除”命令；删除命令原生优先，其余为 `/usr/bin/find -x DIR -mindepth 1 -delete`（保留目录本身、不跟随链接），不使用 `rm -rf`。" % args.quiet_hours,
         "", "## 第 1 档 可再生缓存 · %s（用户批准后执行）" % t1_head, "",
         "| 类别 | 路径 | 大小 | 最近写入 | 静默期 | 检查（先跑） | 删除（后跑） |", "|---|---|---|---|---|---|---|"]
    L += ["| %s | `%s` | %s | %s | %gh | `%s` | `%s` |" % (x["category"], display(x["path"]), human(x["bytes"]), _lw(x), x["quiet_hours"],
          x["check_command"].replace(x["path"], display(x["path"])).replace("|", "\\|"), x["command"]) for x in sorted(t1, key=lambda x: -(x["bytes"] or 0))] or ["| — | 无 | | | | | |"]
    L += ["", "### 待 App 退出后（App 运行中，删前需退出；不在一键清单里）· 合计 %s" % human(s(tw)), ""]
    L += ["- %s `%s` — **App 运行中（%s），删前需退出**；最近写入 %s；退出后：检查 `%s`，删除 `%s`" % (
        human(x["bytes"]), display(x["path"]), x["app_running"], _lw(x), x["check_command"], x["command"]) for x in sorted(tw, key=lambda x: -(x["bytes"] or 0))] or ["- 无"]
    L += ["", "## 第 2 档 工作树 · 合计 %s（locked/未提交/进程/写入/远端 全部通过；不删分支）" % human(s(t2)), "",
          "| 路径 | 大小 | 分支 | 命令 | 备注 |", "|---|---|---|---|---|"]
    L += ["| `%s` | %s | %s | `%s` | %s；备份：%s |" % (display(x["path"]), human(x["bytes"]), x["branch"], x["command"], x["note"], x.get("backup", "?")) for x in t2]
    L += ["- `%s`" % x["command"] for x in res["tier2_prune"]]
    L += render_orca_workspaces(res.get("orca"))
    if wb:
        L += ["", "### 最大 worktree 拆解：`%s`（只读%s）" % (display(wb["path"]), "；**部分**：" + "、".join(wb["partial"]) if wb["partial"] else ""), "",
              "- 总大小 %s；已跟踪变更 %d 个；未跟踪 %d 个；被忽略 %s（%s）" % (
                  human(wb["bytes"]), wb["tracked_changes"], wb["untracked"],
                  ("未算出：" + wb["ignored_error"]) if wb.get("ignored_error") else human(wb["ignored_bytes"]), ", ".join(wb["ignored_paths"] or [])[:120]),
              "- `git count-objects -vH`（对象库与主仓共享）：%s" % ("、".join("%s=%s" % (k, v) for k, v in (wb["count_objects"] or {}).items() if k in ("count", "size", "in-pack", "size-pack", "garbage")) or "—"),
              "- 备份：%s" % wb.get("backup", "?"),
              "", "| 一级目录 | worktree | 主仓同名 | 比值 | 量取时间 |", "|---|---|---|---|---|"]
        L += ["| %s | %s | %s%s | %s | %s |" % (t["name"], human(t["bytes"]), human(t["main_bytes"]) if t["main_bytes"] is not None else "主仓无",
              "（在渲染，波动）" if t.get("rendering") else "",
              ("%.1f" % (t["bytes"] / t["main_bytes"])) if t["bytes"] and t["main_bytes"] else "—", t.get("measured_at", "")) for t in wb["tops"]]
    if wb and wb.get("stale_subtasks"):
        st = wb["stale_subtasks"]
        L += ["", "### 活跃工作树里停写的旧子任务 · Git 不管的部分合计 %s（工作树整体仍保留；已跟踪文件在仓库里，不动）" % human(sum(x["untracked_bytes"] for x in st)), "",
              "判据：≥1 GiB、最近 %d 天无真实写入、不在渲染。只给 `git clean -x` 命令卡：先跑预览，确认列出的都是过程件，再跑删除。问创建它的 Agent 或用户。" % getattr(args, "stale_days", 7), "",
              "| 目录 | 总大小 | 可清（未跟踪+忽略） | 最近写入 | 预览（先跑） | 删除（后跑） | 备注 |", "|---|---|---|---|---|---|---|"]
        L += ["| `%s` | %s | %s（%d 个文件） | %s | `%s` | `%s` | %s；备份：%s |" % (
            display(x["path"]), human(x["bytes"]), human(x["untracked_bytes"]), x["untracked_files"], _lw(x),
            x["check_command"].replace("|", "\\|"), x["command"], x["keep_hint"] or "—", x["backup"]) for x in st]
    ag = res.get("agent_sessions") or []
    if ag:
        L += ["", "## AI Agent 会话与历史（只读盘点，按需纳入本轮清理）· 合计 %s" % human(s(ag)), "",
              "与其余空间占用一并在对话里决定去留；细则见 `references/agent-sessions.md`。标注「共享库」的文件受硬保护严禁直删。", "",
              "| 工具 | 路径 | 大小 | 条目数 | 最近写入 | 宿主状态 | 说明 |", "|---|---|---|---|---|---|---|"]
        for x in ag:
            flag = "共享库（禁直删）" if x.get("shared_db") else ("运行中" if x.get("host_running") else "未运行")
            L.append("| %s | `%s` | %s | %d | %s | %s | %s |" % (
                x["tool"], display(x["path"]), human(x["bytes"]), x.get("items") or 0,
                (x.get("newest_time") or "—").replace("T", " "), flag, x["note"]))
    L += ["", "## 第 3 档 需用户判断 · 合计 %s" % human(s(t3)), "", "| 类别 | 路径 | 大小 | 说明 | 备份 |", "|---|---|---|---|---|"]
    L += ["| %s | `%s` | %s | %s%s | %s |" % (x["category"], display(x["path"]), human(x["bytes"]), x["note"],
          "；仅历史记录提到 %d 处（不算依赖）" % x["history_refs"] if x.get("history_refs") else "", x.get("backup", "?")) for x in sorted(t3, key=lambda x: -(x["bytes"] or 0))]
    if t3r:
        L += ["", "### 只读参考（受保护，不给删除，只帮你看清占用）", ""]
        L += ["- %s `%s` — %s（%s）；备份：%s" % (human(x["bytes"]), display(x["path"]), x["note"], x["keep_hint"], x.get("backup", "?")) for x in sorted(t3r, key=lambda x: -(x["bytes"] or 0))]
    if res.get("archives"):
        L += ["", "### 同盘存档 tgz 核对（tar -tvzf 对比原路径；同盘 tgz 不算备份）", "",
              "| tgz | 大小 | 原路径 | 判定 | tgz 盘外备份 |", "|---|---|---|---|---|"]
        L += ["| `%s` | %s | %s | %s | %s |" % (display(a["path"]), human(a["bytes"]), "`%s`" % display(a["orig"]) if a.get("orig") else "—",
              a["status"] + ("（缺失文件中 %d 个盘外备份无记录）" % a["missing_backup"] if a.get("missing_backup") else ""), a["tgz_backup"]) for a in res["archives"]]
    od = [a for a in (res.get("archives") or []) if a.get("offdisk_ok")]
    if od:
        L += ["", "### 盘外已备份的同盘存档 · 合计 %s（本地这份可删）" % human(sum(a["bytes"] for a in od)), "",
              "同盘存档本身不腾空间（规则：存档必须放外接盘或云端，不得留在本盘）。这些 tgz 在盘外备份台账里有同路径、同大小的副本，"
              "本地删除后从网盘同路径取回。先跑检查（输出应等于台账大小），再跑删除；用户批准后执行。", "",
              "| tgz | 大小 | 检查（先跑） | 删除（后跑） |", "|---|---|---|---|"]
        L += ["| `%s` | %s | `%s` | `%s` |" % (display(a["path"]), human(a["bytes"]), a["check_command"], a["command"]) for a in od]
    if vp:
        L += ["", "### 需用户判断的成品清单（`%s` 整体仍受保护；只列，不给删除命令）%s" % (display(vp["root"]), ("；引用计数**部分**（搜索超时）" if vp["refs_partial"] else "")
              + ("；深层“作废”目录**未查**（%s），不代表没有" % vp["void_unchecked"] if vp.get("void_unchecked") else "")), "",
              "| 分类 | 目录 | 大小 | 最近写入 | 被引用次数 | 提示 |", "|---|---|---|---|---|---|"]
        order = {"作废": 0, "试做/重制/v1-v3/旧版": 1, "已交付/交付": 2, "进行中（24 小时内有写入）": 3, "当日产出": 4, "其他": 5}
        for x in sorted(vp["rows"], key=lambda x: (order.get(x["class"], 9), -(x["bytes"] or 0))):
            L.append("| %s | `%s` | %s | %s | %s | %s |" % (x["class"] + ("（深层）" if x.get("deep_void") else ""), x["rel"], human(x["bytes"]), _lw(x),
                     "?" if x["refs"] is None else x["refs"], x["suggest"]))
        L += ["", "合计（按分类；深层作废目录已含在上级目录里，不重复计）：" + "；".join("%s %s" % (c, human(sum(r["bytes"] or 0 for r in vp["rows"] if r["class"] == c and not r.get("nested")))) for c in order if any(r["class"] == c for r in vp["rows"]))]
        dv = [r for r in vp["rows"] if r.get("deep_void")]
        if dv:
            L += ["", "其中深层“作废”目录 %d 个、合计 %s（名字带作废标记；0 引用的可请用户确认后删除）。" % (len(dv), human(sum(r["bytes"] or 0 for r in dv)))]
    L += render_dups(res.get("duplicates"))
    pp, ra = res.get("protected_production") or [], res.get("referenced_ask") or []
    if pp:
        L += ["", "## 受保护·生产目录（只展示，不可删；红线 1）", ""]
        L += ["- %s `%s` — %s；备份：%s" % (human(x.get("bytes")), display(x["path"]), x["red_line"], x.get("backup", "?")) for x in pp]
    if ra:
        L += ["", "## 被引用·需逐项问用户（红线 2；不给删除命令）", ""]
        L += ["- %s `%s` — %s；备份：%s" % (human(x.get("bytes")), display(x["path"]), x["red_line"], x.get("backup", "?")) for x in ra]
    L += ["", "## 保留（在用/受保护，绝不进 1/2 档）", "", "| 路径 | 大小 | 原因 | 谁在用（lsof 快照） | 最近写入 |", "|---|---|---|---|---|"]
    L += ["| `%s` | %s | %s%s | %s | %s |" % (display(x["path"]), human(x.get("bytes")), x["reason"],
          "；**%s**" % FLOW_NOTE if x.get("flow_artifact") else "", _who(x), _lw(x))
          for x in sorted(keep_all, key=lambda x: -(x.get("bytes") or 0))]
    flows = [x for x in keep_all + t2 + t3 + un if flow_artifact(x["path"])]
    L += ["", "## 正在合并/部署的临时 worktree 与构建槽（流程产物，流程结束后应由创建者删除）", ""]
    L += ["- %s `%s` — %s；谁在用：%s；最近写入：%s" % (human(x.get("bytes")), display(x["path"]),
          ("可删：`%s`" % x["command"]) if x.get("command") else ("保留：" + (x.get("reason") or x.get("note") or "")),
          _who(x).replace("<br>", "；"), _lw(x)) for x in sorted(flows, key=lambda x: -(x.get("bytes") or 0))] or ["- 无"]
    L += ["", "## 未归类大目录（先宽后深的最大处，需调查/身份卡）", ""]
    L += ["- %s `%s`%s%s" % (human(x["bytes"]), display(x["path"]), "（%d 个打开文件）" % x["open"] if x["open"] else "", "（%s）" % x["keep_hint"] if x["keep_hint"] else "") for x in un]
    if gr is not None:
        L += ["", "## 增长来源（对比 --prev %s）" % (gr["prev_at"] or gr["prev"]), "", "### 新出现的大目录", ""]
        L += ["- %s `%s`%s" % (human(x["bytes"]), display(x["path"]), "（已消失：扫描中的临时产物，不计入合计）" if x.get("vanished") else "") for x in gr["new"][:30]] or ["- 无"]
        L += ["", "### 已有目录的增长（≥ %g GiB）" % args.min_gb, ""]
        L += ["- +%s `%s`（%s → %s%s）" % (human(x["delta"]), display(x["path"]), human(x["before"]), human(x["bytes"]),
              "，" + x["note"] if x.get("note") else "") for x in gr["grown"][:30]] or ["- 无"]
        sg = lambda v: ("%s%s" % ("+" if v >= 0 else "-", human(abs(v)))) if v is not None else "?"
        L += ["", "**已列合计 +%s vs 磁盘变化（/bin/df 已用）%s；差额 %s** —— %s" % (
            human(gr["listed_bytes"]), sg(gr["df_used_delta"]) if gr["df_used_delta"] is not None else "（基线无 df）",
            sg(gr["gap"]), gr.get("gap_note") or growth_gap_note(gr["gap"]))]
        if gr.get("rendering_bytes"):
            L += ["", "另有在渲染目录的波动 %s 未计入上面的合计。" % human(gr["rendering_bytes"])]
    else:
        L += ["", "本次新出现的大目录：无可比基线（未给 --prev）。"]
    if res.get("vanished_during_scan"):
        L += ["", "扫描期间出现又消失的目录（临时产物，不计入增长与未归类）：" + "；".join("`%s`" % display(v) for v in res["vanished_during_scan"][:10])]
    bf = res.get("backup_failures") or []
    L += ["", "## 盘外备份失败清单（只读解析日志）", ""]
    for g in bf:
        L += ["- `%s`：%s" % (display(g["log"]), g["summary"] or "无汇总行")]
        L += ["  - 失败：`%s` — %s" % (f["path"], f["error"][:80]) for f in g["failed"]]
    if not bf:
        L += ["- 未配置或未找到备份日志"]
    L += ["", "## 覆盖缺口", "", "- 无权限 %d 处（这些不是 0）。**给终端“完全磁盘访问”（系统设置 › 隐私与安全性）后重扫**。按目录归类 Top 10：" % cov["denied_count"]]
    L += ["  - `%s` × %d" % (display(k) if k.startswith("/") else k, n) for k, n in cov.get("denied_top") or []] or ["  - 无"]
    L += ["- du 超时：%s；lsof：%s" % (", ".join(map(display, cov["du_timeouts"])) or "无", "正常" if cov["lsof_ok"] else "不可用")]
    L += ["", "## 下一步", "", "- 按需下钻未归类大目录与 AI Agent 会话后，在对话里给出方案；获本轮确认后经 `scripts/quick_act.py plan` → `run` 安全执行。"]
    for handoff in res.get("production_handoffs", []):
        L += ["", "## 生产交付清单", "", "`%s`" % display(handoff["manifest"]), ""]
        for row in handoff["entries"]:
            decision = "待复核" if row["decision"] == "review" else "保留"
            L.append("- %s · %s · `%s` · %s" % (decision, row["role"], row["path"], row.get("hold", row["reason"])))
    return "\n".join(L) + "\n"


if __name__ == "__main__":
    main()
