# 磁盘排查与并发原则

## 1. 快速分档体检（只读）

```sh
python3 scripts/triage.py --out /tmp/sansheng-triage/now [--prev 上次/triage.json] [--quiet-hours 6] [--min-gb 0.5]
```

- 默认纯只读，输出 `triage.md` 和 `triage.json`，不写家目录。
- 分七块呈现：**整卷对账与系统隐患自检**（免 `sudo` 核对 `/bin/df` vs 顶层可见占用、Purgeable、本地快照、Spotlight 健康度、`.fseventsd` 与已删未释放幽灵大文件；通过 `getconf DARWIN_USER_TEMP_DIR` 还原真实每用户 `T/X/C`，不被宿主覆写的 `TMPDIR` 遮蔽）、**第 1 档可再生缓存**（白名单 + 无进程占用 + 静默期无写入；含 Chrome 启动克隆 APFS 物理块去重、Orca 更新/浏览器缓存与 Antigravity `.tempmediaStorage` 临时媒体缓存）、**第 2 档可移除工作树**（HEAD 已在远端/无未提交/无占用）、**Orca 托管工作树与自动清理策略**（检测到 Orca 时只读查询 `orca worktree ps` 与 `orca workspace cleanup rules`，不把托管工作树交给裸 `git worktree remove`）、**AI Agent 会话与历史**（独立只读盘点，哪怕单目录低于 `--min-gb` 也会出现）、**第 3 档需判断大目录与本地模型**（含 HuggingFace `hub/blobs` 共享权重软链解析、孤立权重及 Ollama / LM Studio / Whisper / PyTorch / ModelScope）、**保留/受保护**。
- 追求极速初查时可加 `--no-dups --no-video --no-volume-audit`；查空间暴涨原因时传 `--prev <上次 triage.json>`，自动列出新增与增长目录并核对 `/bin/df` 差额。

## 2. 自由深查（发挥模型推理）

`triage.py` 只给全景入口，**真正查清来源靠你按线索自由下钻**：

- **先宽后深**：对未归类大目录逐级 `du -hd 2`，同时留意文件数（inode）暴涨（`df -i`、`find DIR -maxdepth 2`），几百万小文件会拖慢遍历且吃紧 inode。
- **四个核心问题**：对每个拟清理的大目录弄清——① 谁产生的、② 属于哪个任务/阶段、③ 任务结束没有（看日志、交付件、Git 状态、最新 `mtime`）、④ 现在还有谁在引用或占用（脚本、配置、进程）。
- **区分真实消费者与历史记录**：代码脚本、Agent/Skill 规则、`README`、活跃配置里的引用算消费者；往期体检报告、回执、快照对照、日志里的路径提及只算历史记录，不算依赖。
- **尊重隐私边界**：排查不读取密钥、钥匙串、浏览器登录数据、`.env` 与私钥文件，只在必要时查目录结构、时间戳、任务说明或日志摘要。

## 3. macOS APFS 常见对账差额

汇报磁盘空间时，**整盘真实余量永远以 `/bin/df -h`（数据卷 `/System/Volumes/Data`）为准**，不要拿 `du` 之和直接当可释放量：

- **APFS 克隆共享块**：多个目录间做了克隆（如 `cp -c`、工作树或 `clone_dedupe.py`）时，`du` 会重复计入物理体积，删掉其中一份并不会释放全部名义体积。
- **APFS 异步回收**：删除几十 GB 或数百万文件后，`/bin/df` 可用空间可能需要几分钟才逐步回落。
- **本地快照**：Time Machine 或系统升级产生的本地快照会锁住已删文件的物理块；`triage.py` 自动用 `tmutil listlocalsnapshots` 只读核查，需清理时把 `sudo tmutil deletelocalsnapshots ...` 命令交给用户自行执行。
- **系统级隐藏占用与黑盒差额**：`triage.py` 的「整卷对账与系统隐患自检」会免 `sudo` 对比 `/bin/df` 已用与数据卷顶层可见目录合计，并查 macOS Purgeable 可清除空间、Spotlight 状态与近 30 分钟索引日志、`.fseventsd` 目录项是否接近 65535 上限，以及 `lsof +L1` 已删未释放大文件。扣除 Purgeable 后差额仍 ≥ 10 GiB 或出现异常信号时，报告直接给出纯只读 `sudo /usr/bin/du -xsh ...` 命令卡供用户在终端自查，不越权执行 `sudo`。

## 4. 多 Agent 并发原则（谁产谁自清）

当本机同时跑着多个 AI Agent 会话时：

- **绝不背后硬删活跃任务目录**：检查目标目录的最新 `mtime`、进程打开句柄（`lsof`）与同源会话状态；仍在运行的任务哪怕占了几十 GB，也不要直接替它删现场。
- **谁产谁自清**：若某个仍在运行的会话攒了大量旧轮次过程件，整理出它的白名单与旧轮次清单，给用户一段可直接发给那个会话的简短自清指令，由生产者自己按内部状态收尾。
- **只清确认已停摆的旧阶段**：经核实已结束、无进程占用且过了静默期的旧阶段或已交付过程件，才纳入本轮 `quick_act.py` 执行清单。
- **Orca 托管工作树走原生命令**：每个非稀疏 `git worktree` 都会在磁盘上独立占一份完整仓库体积（非 APFS 克隆）；确认移除已完工且已合并的 Orca 工作树时，应使用 `orca worktree rm --worktree <address> --json`，不要绕过 Orca 直接 `git worktree remove` 或删目录。若 Orca 自动清理规则全关，可向用户提供只读 `orca workspace cleanup preview --json`，由用户决定是否开启。

## 5. 本机配置（可选，不进公开仓）

- `~/.sansheng/disk-cleanup/triage-local.json`：配置工作区根 `work_root`、生产目录 `production_globs`、台账 `ledger_globs`、盘外备份适配器 `offdisk_backup`、冷存 `cold_storage`、额外可再生缓存 `extra_tier1`、巡检阈值 `watch` 与清理日志位置 `cleanup_log`。模板见 [triage-local.example.json](triage-local.example.json)；不配置时依赖它们的检查自动跳过。
- `~/.sansheng/disk-cleanup/profile.json`：可选的本机永不触碰名单 `{"protect": ["/绝对/路径"]}`，由 `scripts/protect.py` 强制执行。
