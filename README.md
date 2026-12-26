# 叁笙清理 · sansheng-disk-cleanup

**中文** | [English](./README_EN.md)

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/logo-dark.png">
  <img src="assets/logo.png" alt="叁笙早安 AI" width="220">
</picture>

**最懂「AI 垃圾」的 macOS 磁盘清理 Skill**

Codex、Claude Code、Antigravity、Cursor 跑了几个月，磁盘动辄暴涨上百 GB 却不知道满在哪？通用清理软件只认浏览器缓存和日志，对 AI 会话历史、批量生成图、工作树中间稿、构建缓存和模型权重既不认识也不敢动。

叁笙清理 `v1.0` 回归最轻、最顺手的设计：**把判断自由还给大模型，让脚本死守安全底线。** 没有繁琐问卷，没有离线 HTML 看板，也不单开重型会话清理专场——一次体检全景覆盖常规占用与主流 AI Agent 会话历史，模型按线索自由深查后在对话里讲清方案，你拍板后交由受保护执行器安全落地。

觉得有用，欢迎到 [GitHub 仓库](https://github.com/sanshengai/sansheng-disk-cleanup) 点个 Star。安装只要把这句话发给你的 AI（Claude Code、Codex、Antigravity 等支持 `SKILL.md` 的 Agent）：

```text
请从 https://github.com/sanshengai/sansheng-disk-cleanup 安装这个 Skill，然后帮我查清磁盘空间都去哪了。
```

当前正式版本见 [GitHub Releases](https://github.com/sanshengai/sansheng-disk-cleanup/releases/latest)。仅支持 macOS；需要 Python 3.9+（纯标准库，装有 `rg` 时引用检查更快）。

## 三个核心原则

### 1. 一次全景体检，自然涵盖 AI Agent 会话

运行只读的 `scripts/triage.py`，几分钟内把整机占用分清：

- **整卷对账与系统隐患自检（免 `sudo`）**：自动对比 `/bin/df` 数据卷已用与顶层可见占用，并核查 macOS Purgeable 可清除空间、APFS 本地快照、Spotlight 索引健康度、`.fseventsd` 元数据与 `lsof +L1` 已删未释放幽灵大文件；遇到系统黑盒差额偏大时给出只读 `sudo du` 排查命令卡。
- **第 1 档可再生缓存**：白名单缓存 + 无进程打开 + 静默期无写入（附先检查、再删除命令，App 运行中单独标出；自动通过 `DARWIN_USER_TEMP_DIR` 还原真实每用户临时目录不被宿主覆写的 `TMPDIR` 遮蔽；Chrome 启动克隆残留按 APFS 物理块去重，并覆盖 Orca 更新/浏览器缓存与 Antigravity `.tempmediaStorage` 临时媒体缓存）。
- **第 2 档可移除工作树与 Orca 托管工作树**：常规工作树核对 locked、未提交改动、进程占用与远端提交后给 `git worktree remove`；检测到 Orca 时只读查询 `orca worktree ps` 与 `orca workspace cleanup rules`，展示各工作树体积、运行态与未合并提交状态，仅对用户确认的闲置已合并项给出原生 `orca worktree rm` 命令。
- **AI Agent 会话与历史**：自动盘点 Claude Code、Codex、Antigravity、Grok、Cursor 与 Orca（`agy-sessions` / `chat-scratch` / 附件与共享库）的会话目录、生成图与共享数据库，和其余大目录一起纳入同一次对话决策；硬保护记忆、保险库密钥与共享 SQLite 库。
- **第 3 档本地模型、大目录、增长对比与重复副本**：覆盖 HuggingFace（含 `hub/blobs` 共享权重软链与孤立权重）、Ollama、LM Studio、Whisper、PyTorch、ModelScope 模型缓存；支持 `--prev` 对比历史体检列出暴涨来源并核对 `/bin/df` 差额；列出 ≥20 MB 的重复大文件分布。

### 2. 模型自由深查，对话里直接拍板

不绑死固定知识卡、问卷或离线看板。大模型拿到体检全景后，按真实线索自由下钻大目录、文件数暴涨和活跃并发任务，回答四个关键问题：**谁产的、为哪个任务、结束没有、还有谁在用**——查清后直接在对话里按风险分档汇报，并把多 Agent 并发任务交回对应会话自清。

### 3. 单一安全执行器，死守防误删红线

用户本轮拍板后，Agent 不临时拼 shell 脚本，而是把清单交给 `scripts/quick_act.py`：

- **硬保护不可绕过**：`scripts/protect.py` 强制保护系统路径、个人目录、凭证密钥、Claude `memory/`、Codex 共享 SQLite 库、当前会话 ID 与用户自定义保护路径。
- **删前多层机械复核**：`plan` 封存清单与流式 `file_digest`，`run` 先 `--pilot` 试点第一项，并在删除每个目标瞬间复核生产目录、Git 跟踪文件、真实 `.git`（自动豁免 `pytest-of-*` 单测假 `.git`）、代码/文档消费者引用、近期提交、其他 Agent 近期对话、`lsof` 打开句柄与静默期真实内容写入（`mtime`）。
- **对话同意即删，硬保护不松口**：清单在对话里列清后，回一句“同意 / 同意删除”即可通过 `verified_obsolete` 直接释放空间（不再逼用户手抄或复制完整路径与“不用隔离”）；拿不准时也支持同卷改名隔离（`<名>.待删-YYYYMMDD`，7 天反悔期）。系统、凭证、记忆、共享数据库、Git 跟踪文件、打开句柄、运行中 App 与封存后篡改仍全线硬拦截；每次执行自动写入清理日志（`cleanup-log.md`）、回执与 `/bin/df` 实测余量观测（`quick-space.jsonl`）。

## 配套工具

- **APFS 克隆去重（`scripts/clone_dedupe.py`）**：全量 SHA-256 核对后将重复大文件原地改为 APFS 克隆，不删任何路径，磁盘只占一份。
- **冷数据外移与取回（`scripts/cold_store.py`）**：配合本机盘外工具筛选长期闲置大目录，校验反向软链与消费者后上传并经 `quick_act.py` 安全释放本地，随时按原路径取回。
- **一秒空间巡检（`scripts/disk_watch.py`）**：一秒读余量并与一周前对比，仅在过低或骤降时提醒；不安装常驻程序或定时任务。
- **生产交付清单（`scripts/production_handoff.py`）**：读取任务目录的 `production-handoff.json`，在体检与执行阶段自动保护成品、原料与验收证据。

## 手动安装与常用命令

```sh
git clone https://github.com/sanshengai/sansheng-disk-cleanup ~/.claude/skills/sansheng-disk-cleanup
```

GitHub 打不开时，可在[官网详情页](https://sanshengai.top/tools/github/repo/sanshengai/sansheng-disk-cleanup/)下载同版本压缩包。

```sh
# 1. 只读分档体检（含 AI Agent 会话与大目录）
python3 scripts/triage.py --out /tmp/sansheng-triage/now

# 2. 用户批准后：复核封存 → 试点一项 → 正式执行
RUN=~/.sansheng/disk-cleanup/runs/$(date +%Y%m%d-%H%M%S)
python3 scripts/quick_act.py plan  --items "$RUN/items.json" --user-text '<用户原话>' --run "$RUN"
python3 scripts/quick_act.py run   --run "$RUN" --seal <封存码> --pilot
python3 scripts/quick_act.py run   --run "$RUN" --seal <封存码>

# 3. 隔离满 7 天后彻底清理（先预演）
python3 scripts/quick_act.py purge --all --days 7 --dry-run
python3 scripts/quick_act.py purge --all --days 7

# 4. APFS 克隆去重 / 冷存外移 / 一秒空间巡检
python3 scripts/clone_dedupe.py plan --root <目录> --out "$RUN/dedupe-plan.json"
python3 scripts/clone_dedupe.py run  --plan "$RUN/dedupe-plan.json" --receipt "$RUN/dedupe.jsonl" --dry-run
python3 scripts/cold_store.py candidates --from-triage /tmp/sansheng-triage/now/triage.json
python3 scripts/disk_watch.py --notify
```

可选本机配置（不进公开仓）：

- `~/.sansheng/disk-cleanup/triage-local.json`：工作区、生产目录、台账、盘外备份适配器、冷存工具与巡检阈值（模板见 [references/triage-local.example.json](references/triage-local.example.json)）。
- `~/.sansheng/disk-cleanup/profile.json`：额外的永不触碰路径 `{"protect": [...]}`。

## 文档索引（渐进式披露）

- [SKILL.md](SKILL.md)：Agent 入口规则、四条硬红线与三步节奏
- [references/investigation.md](references/investigation.md)：体检用法、自由深查、APFS 对账差额与多 Agent 并发自清原则
- [references/agent-sessions.md](references/agent-sessions.md)：主流 AI Agent 会话位置、安全红线与自然纳入清理的方法
- [references/execution.md](references/execution.md)：`quick_act.py` 清单协议、隔离与恢复、APFS 去重、冷存与巡检
- [references/production-handoff.md](references/production-handoff.md)：生产任务交接清单协议与实测空间观测
- [SECURITY.md](SECURITY.md)：安全边界与问题报告
- [CHANGELOG.md](CHANGELOG.md)：版本变化

## 关于作者与许可

由[叁笙早安 AI](https://sanshengai.top)开发，来自高频使用多 Agent 工程环境下的真实磁盘治理经验。

代码与文档采用 [MIT License](LICENSE)。正式 Logo 与品牌权利单独保留，使用范围见 [BRAND.md](BRAND.md)。
