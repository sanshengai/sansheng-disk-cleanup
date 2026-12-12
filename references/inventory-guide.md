# 快速体检与本机保护配置

命令和行内路径均相对 Skill 根目录。文档链接相对本页。

## 目标与默认流程（2026-10 改造，先读）

**目标指标**：同一台机器、同一时刻，Skill 扫描耗时 ≤ 手工（≈9 分钟）；对手工独立核实的可回收条目核对漏项；按同一保留条件比较净减量；误报（把不该删的列进 1/2 档）= 0。改扫描器时按[固定样本对照方法](why-manual-beat-skill.md#固定样本对照方法)分别验收判断和耗时。

**本机配置**：工作区根、生产目录、制作台账、成品目录、盘外备份台账因人而异，写在 `~/.sansheng/disk-cleanup/triage-local.json`（示例见 [references/triage-local.example.json](triage-local.example.json)，字段含义见 `triage.py` 的 `LOCAL_DEFAULTS`）。没配置时，依赖它们的红线检查、成品拆分、存档核对自动跳过并在报告里写明，其余照常；第一次使用时按用户的回答帮他写好这份文件。

**第一步永远是快速分档体检（只读、默认写 /tmp、不写家目录）**：
```sh
python3 scripts/triage.py --out /tmp/<目录> [--prev <上次 triage.json>]
```
并行 du 先宽后深 → [agent-junk-locations](cards/agent-junk-locations.md) 白名单直查 → 便宜信号（一次 lsof 快照、`find -mmin` 最近写入、git status、merge-base）。输出：

| 档 | 内容 | 条件 | 交付 |
|---|---|---|---|
| 1 | 可再生缓存/临时文件（node 编译缓存、pytest-of-*、渲染缓存、Chrome 代码签名克隆、Homebrew/npm/uv/pip/gradle/bun、Library/Caches〔含 Google、baoyu-skills〕、codex 运行时安装残留） | 见下方「第 1 档统一规则」 | 检查命令 + 删除命令，**用户批准后**执行；App 运行中的放“待 App 退出后” |
| 2 | 链接 worktree | 非 locked、0 未提交改动、无打开文件、静默期无写入、HEAD 在 origin/main 或任一远端分支 | `git worktree remove <path>` 命令卡（不加 --force，不删分支）；路径已不存在的给 `git worktree prune` |
| 3 | 会话、生图、模型、镜像、构建暂存、同盘存档、未归类大目录 | — | 大小 + 最小定位 + 问谁 |
| 保留 | 在用或受保护（含原因） | 任一信号失败即落此档 | 说明原因 |

### 第 1 档统一规则（唯一出处，卡片只引用这里）

1. **条件**：白名单类别 + 无进程打开（lsof 快照）+ 对应 App 未运行（`ps`/`pgrep`：CodexBar、cmux、Codex、Google Chrome、Cursor、Claude、brew 等）+ 静默期内无真实写入 + 不在保护名单。
2. **静默期**：默认 6 小时（`--quiet-hours`）；知识卡写了更严（更长）的阈值时取较严者：视频渲染缓存 `hyperframes-extract-cache*` 24 小时、`~/Library/Caches/*` 24 小时（macos-system 卡）、node 编译缓存 24 小时（专用入口自带）。阈值登记在 `triage.py` 的 `TIER1` 表第 4 列，报告“静默期”列显示实际采用值。
3. **命令**：每项两条独立命令——先“检查”（`/usr/bin/find -x DIR -type f -mmin -N … -print -quit`，无输出才继续），再“删除”。删除原生优先：Homebrew `brew cleanup`、npm `npm cache clean --force`、uv `uv cache clean`、pip `pip cache purge`（本机写 `python3 -m pip cache purge`）；有专用入口的走入口（node 编译缓存 `node_compile_cache.py`、Chrome 克隆 `chrome_clones.py`）；其余“删除目录内容”统一写 `/usr/bin/find -x DIR -mindepth 1 -delete`（保留目录本身、不跟随符号链接、不跨卷）。**不写 `rm -rf`**（见硬约束）。
4. **App 运行中**：命中第 1–3 条但对应 App 在跑时，标“App 运行中，删前需退出”，移出一键清单，列入“待 App 退出后”小节。
5. scan.py / plan.py 流程里的“24 小时内有改动就保留”是第 3 档和卡片判断的默认，不是第 1 档的阈值；两者冲突时按本节。

Skill 自己不执行任何删除或 `worktree remove`。之后需要逐项深挖（会话归组、成品引用、done-evidence）时再走下面的 `scan.py` 流程；**只读体检用 `scan.py scan --read-only`**（运行目录落 `/tmp/sansheng-disk-cleanup-ro/runs`，只读家目录历史当基准），不往 `~/.sansheng` 写。引用检查只给少数疑难项补查（`probe item-refs`），大 git 树默认跳过，汇总会列出“引用未查”的目录。

**本机坑**：PATH 里的 `stat`/`sed` 可能是 GNU 版，一律写 `/usr/bin/stat`、`/usr/bin/sed`。

**反复出现的增长源**：Agent 每次修复新建整仓 worktree（每个 ~20G，10/9、10/25 各 +80G 级）——建议 Agent 用稀疏检出、合并后立刻 remove；清理存档放同一块盘会抵消回收——**禁止往本盘归档**：要留就搬外接盘或上云并核对上传，再删本地；已在本盘的存档，盘外有同路径同大小副本（盘外备份台账）的，triage 给“本地可删”命令卡。

**增长对比**：`growth.json` 里“本次新出现的大目录”计入合计并单列；同时给 df 口径（本卷已用）变化和“已列出合计 vs df 变化”差额（= df 变化 − 已列增长）：**差额为负 = 已列增长之外有删除/清理抵消；差额为正 = 低于阈值的小增长与未扫区域**；基准没有 df 口径时写“无可比基线”，不用容器口径数字下结论。

**口径（triage 报告）**：统一用 `/bin/df` 读数据卷（本机 `disk3s5`）的已用/可用，全程 GiB（1024³）。PATH 里的 GNU df（Homebrew coreutils）Used ≈ Size − Avail，与 BSD df 相差约 30 GiB，根因未证实（“~ 映射到系统快照卷”的解释已被实测反驳），只作参考，不下因果结论。scan.py 摘要是十进制 GB（shutil.disk_usage），不和 triage 数字直接相减。仓库体积要写明“只算 pack”（`.git/objects/pack`）还是“整个 .git”。

**成品目录等硬保护大目录**：`video_root` 整体仍硬保护（不进 1/2 档），triage 把第二层逐项列进“需用户判断的成品清单”：大小、最近写入、在工作区里被引用次数（一次 rg，超时标“部分”），先看写入再看命名：明确“作废”标记最优先，其次 24 小时内有写入的标“进行中”（不因名字含“试播/验证”被归进旧版），再按命名分“试做·重制·v1–v3·旧版 / 已交付·交付 / 当日产出 / 其他”；另在任意深度找 `*作废*` 目录单列（深层作废目录体积已含在上级，不重复计）。只列不给删除命令；作废且 0 引用也只写“建议用户确认”。

**最大 worktree 拆解**：triage 对最大链接 worktree（优先名字含 `prefer_worktree` 的）只读给出已跟踪变更数、未跟踪数、被忽略体积（`git ls-files --others --ignored --directory` + 批量 du；失败写明原因，不再静默报 0）、`git count-objects -vH`、各一级目录体积与主仓同名目录对比；单步超时标“部分”。**活跃工作树里停写的旧子任务**：工作树整体仍保留，但 ≥1 GiB、`--stale-days`（默认 7）天无写入、不在渲染的最外层子目录单列，统计其中未跟踪+忽略体积，给 `git clean -n -d -x -- <目录>`（预览）/`git clean -f -d -x -- <目录>`（删除）命令卡——只清 Git 不管的文件，已跟踪的在仓库里不动；问创建它的 Agent 或用户。

**2026-11-03 审计改进（triage）**：
- **开头/结尾各读一次 df**，报告给出扫描期间变化；**在渲染/波动**：生产目录下最近 10 分钟有写入的目录标“在渲染”，其大小与增长不计入增长合计（单列波动量），worktree 拆解每行带量取时间并标波动，主仓数字不再当作稳定值。
- **同盘存档 tgz 核对**：对 `same_disk_archive_globs` 下的 `**/*.tgz` 读首个成员定位原路径，判“唯一副本（原路径不在）/原路径在未比对”；`--archive-deep` 用 `tar -tvzf` 逐文件对比（文件数、大小、缺失文件是否在盘外备份台账），判“重复件/部分重复”，结果缓存在 `$TMPDIR`。**原路径在 ≠ 重复件**：2026-11-03 实测两个“已恢复”的 tgz 仍各有 24/68 个成片文件（2.5/1.9 GiB）原路径已没有。删存档前必须跑 deep 对比。
- **备份状态全覆盖**：worktree、受保护生产目录、第 3 档（含只读参考）、存档行都给 `backup_status`；只读解析 `offdisk_backup.logs` 的最终失败项（重试 N/N）并入“盘外备份失败清单”，落在失败前缀下的目录在备份状态里标出。
- 报告检查清理日志是否存在，缺失时报警（红线 5）。
- `/opt/homebrew` 列为程序本体只读参考；HF 共享 `hub/blobs` 不再进“未归类”，只在模型行旁注明；Grok 会话 URL 编码路径解码后合并 `//`。
- `--update-latest <链接>`：显式给出时把 latest-triage.json 指向本次 `--out/triage.json`（唯一写操作，默认不写），避免指错日期目录。
- 性能（仍只读）：盘外备份台账只加载一次并二分查前缀；引用检查合成一次批量 rg（`-o -F -f`），超时则逐项回退。

**2026-11-03 第三轮对比改进（triage）**，依据见 [why-manual-beat-skill.md](why-manual-beat-skill.md) 第三轮：
- **第 1 档拆到子项**：整目录因“有打开文件/近期写入”不过时，逐个子项复核，闲置子项进第 1 档、在用子项留在保留档（保留档只计在用部分）。程序本体目录不拆。Chrome 代码签名克隆逐份判：对应运行中 Chrome 主进程（`ps etime` 推算启动时刻，与克隆创建时刻差 ≤3 分钟）的保留，其余（含与安装版同版本、异常退出留下的残留）走 `chrome_clones.py`。
- **重复副本**：`--no-dups` 可关。对工作区与 profile 的成品目录里 ≥20MB 文件按大小 + 抽样哈希找重复，报名义可共享量与分布；处置用 `scripts/clone_dedupe.py plan/run`：全量 sha256、保留端按“成品库 > 一般目录 > 交付 > 分发暂存 > 临时 > 工作树”选定，其余副本 `cp -c -p` 原地换成 APFS 克隆（路径、内容、mtime 不变，不删任何路径）；执行时复核身份、打开、6 小时写入与保护名单。已是克隆的再克隆不腾空间；“已共享”是抽样判定（开头/中间/结尾，>256MiB 取 8 处），不是全量，以磁盘实测为准。
- **存档定位一次建索引**（原来每个 tgz 各跑一次 find，占总耗时六成）；盘外已备份的同盘存档单列命令卡。
- **扫描中出现又消失的目录**（临时快照等）标“临时产物”，不计入增长合计与未归类。
- 本 Skill 自己 7 天未写的旧运行目录（`runs/`、`investigations/`、`/tmp` 只读运行目录）进第 1 档。

**报告可读性**：第 1 档带“最近写入”与“静默期”列；`$TMPDIR` 显示为 `$TMPDIR/...`；URL 编码路径（如 `~/.grok/sessions`）解码显示；无权限位置按目录归类给 Top 10 并提示给终端完全磁盘访问后重扫；第 3 档里受保护的只读参考单列，不和“需决定”混写。triage 末尾提示运行 `probe projects`（它依赖 scan.py 的 facts.json 并写 projects.json，triage 不代跑）。

## 本任务收尾与习惯养成

用户说“清理本对话 / 阶段结束”时，先读 [references/task-housekeeping.md](task-housekeeping.md)，利用当前上下文盘点本任务产物，不先跑全盘扫描。创建时设置临时文件生命周期，阶段交付前主动收尾；第三方扫描用于发现遗漏。把稳定边界、扫描观察、具体文件账本分开，观察不自动变成删除权限，也不自动写入各家 Agent 的记忆。常驻提醒需安装到用户现有共享规则并核验加载；Skill 更新本身不代表所有 Agent 已养成习惯。
