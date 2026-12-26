# AI Agent 会话与历史清理

AI Agent 会话记录**不再单独做重型专场流程**，而是作为常规磁盘体检的一部分自然涵盖：运行 `scripts/triage.py` 时会自动产出「AI Agent 会话与历史」只读盘点表，让你和其余缓存、工作树、过程目录一并在同一次对话里评估和清理。

## 1. 主流 Agent 存储位置与硬边界

| 工具 | 常见位置 | 可按需清理 | 硬保护 / 注意事项 |
|---|---|---|---|
| **Claude Code** | `~/.claude/projects/<项目编码>/` | 旧会话 `.jsonl`、`subagents/`、工具输出暂存 | `~/.claude/projects/*/memory`、`~/.claude.json` 由 `protect.py` 硬保护；**严禁推荐 `claude purge`**（会连记忆与配置一起删） |
| **Codex** | `~/.codex/sessions/`、`archived_sessions/`、`generated_images/` | 未在跑的旧会话文件、已归档会话、已有项目/盘外副本的生成图 | `~/.codex/auth.json`、`~/.codex/state*.sqlite*`、`thread_history*.sqlite*` 由 `protect.py` 硬保护，**严禁直删共享 SQLite 库**；单线程优先用原生 `codex delete --force <uuid>` |
| **Antigravity** | `~/.gemini/antigravity-cli/brain/`、`conversations/` | 已结束的旧对话 `brain/<会话ID>/` 目录，及已结束会话下的 `.tempmediaStorage/` 临时媒体解码缓存（已纳入第 1 档，24h 静默期） | 避开当前会话与近期活跃对话；`brain/` 里常含生成的图片/视频/文档，先核查是否已归档；`conversations/` 含索引库，应用运行中勿直删 |
| **Orca** | `~/orca/workspaces/`、`~/Library/Application Support/orca/`（`agy-sessions/`、`chat-scratch/`、`agent-session-attachments/`）、`~/Library/Caches/orca-updater/` | 已完工且已合并的 Orca 托管工作树（须走原生 `orca worktree rm`）、已结束会话的 `agy-sessions/*/brain/*/.tempmediaStorage`、闲置 `chat-scratch/` 与退出后的更新/浏览器缓存 | `ai-vault`、`orca-e2ee-keypair.json`、`agent-session-authority.key`、`agent-session-domain.db*`、`orchestration.db*`、`agent-session-journal.db*`、`bot-items.sqlite*` 与当前 `ORCA_AGENT_SESSION_ID` / `ORCA_CHAT_SCRATCH_DIR` 由 `protect.py` 硬保护严禁直删；托管工作树不走裸 `git worktree remove` |
| **Grok** | `~/.grok/sessions/<工作目录编码>/` | 对应项目已删除或已结束的旧会话 | 支持原生 `grok sessions delete <id>`；运行中会话不动 |
| **Cursor** | `~/Library/Application Support/Cursor/User/workspaceStorage/` | 退出 Cursor 后，清理已删除项目对应的旧工作区目录 | `globalStorage/state.vscdb` 是全局共享库，勿整目录直删 |

## 2. 自由筛查与判断原则

把判断空间留给模型，按现场灵活下钻，但必须核清以下四点：

1. **绝不碰当前会话与正在跑的会话**：对照 `triage.py` 的宿主运行状态、`lsof` 打开文件、最近 `mtime` 与环境变量会话 ID（`CLAUDE_SESSION_ID` / `CODEX_THREAD_ID` / `ORCA_AGENT_SESSION_ID` / `ORCA_CHAT_SCRATCH_DIR`）。
2. **先看大头再看明细**：对体积大的会话根目录按子目录/月份或项目分组排序，快速识别是**少量大附件/图片/视频**撑大，还是**几百个旧任务记录**日积月累。
3. **核查未归档的用户素材**：AI 生成图（`generated_images/`、`brain/` 内媒体）、用户上传的参考素材可能只在会话目录里存了一份；确认已落进项目成品或盘外备份再删，拿不准就先留着或走隔离。
4. **和常规清理合并拍板**：不必单开一场“会话清理会”，把拟清理的旧会话与本轮的缓存、工作树、旧构建放进同一份分档提案，注明时间范围、体积与恢复方式，由用户一次拍板。

## 3. 执行方式

- **文件/目录级清理**：直接纳入本轮 `items.json`，走 `scripts/quick_act.py plan` → `run`：
  - 未核对盘外备份的旧会话目录默认用 `kind="process"`（改名隔离 `<名>.待删-YYYYMMDD`，7 天反悔期）；
  - 已有盘外备份用 `kind="backed_up"`；
  - 在对话里列清清单并获用户本轮同意（如“同意”“同意删除”）后可用 `kind="verified_obsolete"` 直接永久删除，无需让用户复述完整路径。
- **原生 CLI 清理**：Codex 单线程需要同步更新状态库时，优先用 `codex delete --force <uuid>`（让工具自己维护索引，事后如需压缩数据库由原生机制处理）；Grok 单会话可用 `grok sessions delete <id>`。
- **控制源头增长**：若发现某工具长期不清理导致反复撑满，可在清理完成后给用户提一句保留策略建议，但未经同意不擅自修改工具配置。
