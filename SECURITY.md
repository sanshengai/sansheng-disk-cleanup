# 安全边界与问题报告

当前支持范围为 macOS，Windows 暂不支持。本 Skill 不安装常驻进程、不设定时任务、不用 `sudo`、不主动上传任何数据。

## 硬保护边界

- `scripts/protect.py` 强制保护系统路径、虚拟内存、卷根与废纸篓、他人用户目录、常见个人资料目录（Desktop / Documents / Pictures / Mail / Messages / Keychains / Photos / iOS 备份）、凭证与密钥（`~/.ssh`、`~/.gnupg`、`~/.aws`、`~/.config`、`~/.netrc`、`~/.claude.json`、`~/.codex/auth.json`）、Claude 记忆（`~/.claude/projects/*/memory`）、Codex 共享数据库（`~/.codex/state*.sqlite*`、`thread_history*.sqlite*`）、当前会话 ID 所在目录以及本机 `~/.sansheng/disk-cleanup/profile.json` 里用户登记的保护路径。
- 符号链接穿透防护：对词法路径与解析后的真实物理路径各检查一次，任一命中即拒绝；删除不跟随符号链接。
- 排查与执行均遵循隐私边界：不读取钥匙串、浏览器登录数据、私钥与凭证；所有发给模型分析的目录信息都会经由你当前使用的 AI 服务商处理，请知悉这一事实。

## 执行封存与防误删复核

- 体检脚本 `scripts/triage.py` 默认纯只读、输出到 `/tmp`，不改写任何文件。
- 批量执行统一走 `scripts/quick_act.py`：`plan` 按当前清单、用户原话、目标 inode 与流式 `file_digest` 生成封存码，`run` 在执行前和逐目标删除瞬间再次核对保护名单、生产目录、Git 跟踪文件与真实 `.git`、代码/文档消费者引用、近期提交、其他 Agent 近期对话、打开文件（`lsof`）、对应 App 状态、静默期内真实内容修改（`mtime`）与文件完整性；任何检查失败或封存后内容变化均立即拒绝。
- 无盘外备份的过程件默认只做同卷改名隔离（`<名>.待删-YYYYMMDD`），满 7 天且无人恢复、无写入、无占用时才经 `purge` 彻底删除；只有用户原话同时明确写出路径/目录名与直删意图时才允许 `verified_obsolete` 直接删除。
- 盘外备份（`kind=backed_up`）与冷存（`scripts/cold_store.py`）先查反向软链与活跃消费者，再通过本机适配器逐文件核对远端台账并抽样回读验证一致后才删本地。
- 每次执行自动记录清理日志（默认 `~/.sansheng/disk-cleanup/cleanup-log.md`）、JSONL 回执（`quick-receipt.jsonl`）与卷余量观测（`quick-space.jsonl`）。进程中断或失败时请勿删除回执或覆盖原位置，按回执中的恢复命令核实后恢复。

## 局限说明

文件身份校验、隔离改名与内容摘要不是针对同一账户下恶意程序的安全沙箱，也无法从内核层面阻止检查与删除之间微秒级的并发写入。运行回执与本机配置不加密，应保留在本机受限用户目录下。

## 报告安全问题

如发现保护绕过、误删风险、范围越界或封存校验失效，请立即停止清理并保留运行目录与回执，优先通过 GitHub 仓库的私密漏洞报告入口提交；公开 Issue 请勿附带真实目录清单、对话记录、数据库、私钥或私有配置，仅提供脱敏复现步骤与版本信息。
