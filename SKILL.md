---
name: sansheng-disk-cleanup
description: 面向 AI 重度用户的 macOS 磁盘清理：快速体检与自由深查（含 Agent 会话/生成图/Orca 与 Git 工作树/构建与模型缓存），经对话确认后安全执行并复核实际释放。腾空间、磁盘满或阶段收尾时用。
metadata:
  version: "1.2.0"
---

# 叁笙清理

**模型负责查清与判断，脚本只负责采集事实与安全执行。** 不绑离线看板、不发长问卷、不做独立重型会话清理流程；先把磁盘实况查透，把常规占用与 AI Agent 会话历史一并纳入对话拍板，再走受保护执行器安全落地并核对实际释放。不装常驻进程、不设定时任务、不用 `sudo`。

## 四条硬红线（任何场景不得绕过）

1. **本轮确认才执行**：只执行用户在当前对话里明确批准的范围；历史授权不覆盖新对象。只要求排查时，查完即止。清单在对话里列清后，用户回一句明确同意（如“同意”“同意删除”“ok”）即可执行，**不要逼用户手抄或复制完整路径原话**。
2. **严守保护边界与删前复核**：`scripts/protect.py` 保护的系统/凭证/记忆/共享数据库、Git 跟踪文件与真实 `.git`、代码引用的工具状态缓存、运行中进程/App 占用、静默期内真实写入及封存篡改均不得绕过；不用裸 `rm -rf`，不用 `sudo`（需 `sudo` 的系统快照或系统级缓存只给用户命令），**不推荐 `claude purge`**（会连带删记忆与配置）。
3. **按风险选直删或隔离**：已登记可再生缓存、经盘外核对一致的对象，以及在对话里查清并获用户明确同意删除的冗余过程件（`kind=verified_obsolete`）可直接删除；拿不准或用户希望留反悔期时改名隔离（`kind=process`，`<名>.待删-YYYYMMDD`，满 7 天 `purge` 再删）。同盘存档不算备份。
4. **留痕与实测对账**：批量清理统一经 `scripts/quick_act.py` 执行（自动写清理日志、回执与恢复命令），完工报告同时给条目估算与 `/bin/df` 实测余量变化，说明 APFS 克隆、快照或并发任务导致的差额。

## 三步流程

1. **只读探明事实**：先运行 `python3 scripts/triage.py --out /tmp/sansheng-triage/now` 拿分档全景（覆盖整卷对账与系统隐患自检、可再生缓存含 `.tempmediaStorage` 与 Orca 缓存、Git 与 Orca 托管工作树、AI Agent 会话与历史、本地模型与大目录、增长差额），再按需用只读命令自由深查疑点目录，回答“谁产的 / 做完没 / 还有谁在用 / 删后能否恢复”。
2. **在对话里拍板**：将常规占用与 AI Agent 旧会话合并呈报，按风险分档列清体积、依据、后果和恢复办法，直接请用户一句话拍板或点名取舍。正在运行的并发 Agent 任务产生的过程件，优先由对应会话自行清理，不背后硬删。
3. **安全执行与复核**：将已批准条目写成 `items.json`，通过 `scripts/quick_act.py plan` → `run --pilot` → `run` 执行（`--run` 放持久目录，不放 `/tmp`）。重复大文件需保留原路径时用 `scripts/clone_dedupe.py` 做 APFS 克隆去重；冷数据外移用 `scripts/cold_store.py`。

## 按需查阅（渐进式披露）

- **排查空间去向与并发原则**（`triage.py` 参数、APFS `df` vs `du` 差额、多 Agent 并发自清、本机配置）：读 [references/investigation.md](references/investigation.md)
- **涵盖 AI Agent 会话与历史清理**（Claude Code / Codex / Antigravity / Grok / Cursor 位置、安全红线与自由筛查法）：读 [references/agent-sessions.md](references/agent-sessions.md)
- **执行、隔离、恢复与辅助工具**（`quick_act.py` 清单格式、`purge`、恢复核对、`clone_dedupe.py`、`cold_store.py`、`disk_watch.py`）：读 [references/execution.md](references/execution.md)
- **生产任务交付清单协议**（`production-handoff.json` 与 `quick-space.jsonl` 空间观测）：读 [references/production-handoff.md](references/production-handoff.md)
- **本机保护与盘外备份配置示例**：见 [references/triage-local.example.json](references/triage-local.example.json)
