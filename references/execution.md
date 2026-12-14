# 执行、隔离、恢复与辅助工具

## 1. 统一执行器：`scripts/quick_act.py`

获得用户本轮明确授权后，**不要临时拼 shell 脚本删除**，把批准项写成 `items.json` 交给 `quick_act.py`：

```sh
RUN=~/.sansheng/disk-cleanup/runs/$(date +%Y%m%d-%H%M%S)
python3 scripts/quick_act.py plan  --items "$RUN/items.json" --user-text '<用户本轮原话>' --run "$RUN"
python3 scripts/quick_act.py run   --run "$RUN" --seal <封存码> --pilot   # 先试点第一项
python3 scripts/quick_act.py run   --run "$RUN" --seal <封存码>           # 确认无误后跑完其余项
```

- `--run` 必须放在持久目录（如 `~/.sansheng/disk-cleanup/runs/...`），拒绝 `/tmp` 或 `$TMPDIR`，避免隔离回执和恢复命令重启丢失。
- 常用参数：
  - `--isolate-authorized`：清单已获用户授权时，若其他会话近期仅提及过某过程件路径，记入日志后仍按可恢复隔离处理，无需反复让用户拼路径。
  - `--upload-missing`：`kind=backed_up` 缺盘外副本时先调适配器补传并抽样回读。
  - `--production-manifest <路径>`：附带 `production-handoff.json` 保护成品、原料与验收证据。
  - `--self-transcript <路径>`：自动识别不到当前会话记录时显式指定（须含用户原话）。

### `items.json` 格式

数组，每项字段如下：

```json
[
  {
    "id": "简短标识",
    "path": "/绝对/路径",
    "scope": "all | children | files | untracked",
    "kind": "regenerable | backed_up | process | verified_obsolete",
    "reason": "为什么可清理（一句话依据）",
    "quiet_hours": 6,
    "keep_names": ["仅 scope=children 可选，保留的白名单直属名"],
    "files": ["仅 scope=files 必填，须在 path 之内"],
    "app": "可选，对应 App 进程名",
    "cold_batch": "可选，冷存批次号"
  }
]
```

- **`kind` 语义与硬门禁**：
  - `regenerable`：仅当路径落在已登记可再生缓存（`triage.TIER1`、本机 `extra_tier1` 或 `node_modules`/`__pycache__`/`.pytest_cache` 等）才直接删；否则自动降级为 `process`（隔离）。
  - `backed_up`：调用本机 `offdisk_backup.adapter` 逐文件核对台账并抽样回读，全部一致才直接删。
  - `process`：需留 7 天反悔期的过程件，改名隔离（`<名>.待删-YYYYMMDD`，瞬时可撤销，满 7 天 `purge` 才删）。
  - `verified_obsolete`：已查清冗余或已交付的过程件，在对话里列清清单并获用户本轮明确同意（如“同意”“同意删除”“ok”）后直接永久删除，**无需让用户复制完整路径或“不用隔离”**；空文本、拒绝语或纯查看请求仍严格拦截。
- **执行器内建防误删复核（`plan`、`run` 与逐目标删除前各核一次）**：
  - 硬保护永不放行：`protect.py` 保护名单、家目录/工作区第一层目录、Git 跟踪文件与真实 `.git`（自动豁免 `pytest-of-*/pytest-N/` 与 `.pytest-tmp/` 内的单测假 `.git`）、代码引用的可再生工具状态缓存、`lsof` 打开文件、对应 App/Chrome 运行状态、静默期内真实内容写入（`mtime`）、封存后新增的其他 Agent 对话及 O(1) 流式 `file_digest`/inode 篡改；
  - 软提示可随本轮同意放行并留痕：生产目录、普通过程件的代码/文档引用、同级已跟踪脚本、近期提交与封存前其他 Agent 提及，核查后随用户本轮同意记入 `notes` 与清理日志，不再强制用户复述目录名。

## 2. 隔离区清理与恢复

### 到期清理隔离项（`purge`）

```sh
python3 scripts/quick_act.py purge --all --days 7 --dry-run   # 先预演
python3 scripts/quick_act.py purge --all --days 7             # 满 7 天且无写入、无占用、原路径未重建才删
```

对历史上没有回执的遗留隔离目录，可加 `--orphan-scan <目录>`；提前清空（`--days < 7`）须传用户同意原话（`--user-text`，如“同意”）。

### 恢复核对

1. 先查清理日志（默认 `~/.sansheng/disk-cleanup/cleanup-log.md`）和对应 `quick-receipt.jsonl`，核对原路径、隔离名或盘外取件方式。
2. 隔离项恢复：`[ -e 原路径 ] || mv -n 隔离名 原路径`（严禁覆盖原位置新生成的文件）。
3. 盘外备份/冷存项恢复：按回执中的 `restore` 说明或 `scripts/cold_store.py restore <路径>` 原路径取回。

## 3. 辅助工具

### APFS 重复副本克隆去重（不删任何路径）

```sh
python3 scripts/clone_dedupe.py plan --root <目录> --out <run>/dedupe-plan.json [--min-mb 20]
python3 scripts/clone_dedupe.py run  --plan <run>/dedupe-plan.json --receipt <run>/dedupe.jsonl --dry-run
python3 scripts/clone_dedupe.py run  --plan <run>/dedupe-plan.json --receipt <run>/dedupe.jsonl
```

全量 SHA-256 核对后把重复副本原地替换为 APFS 克隆，路径照常可读可写；会改变副本 inode，跳过打开中、最近 6 小时改过或受保护路径，不用于云同步目录或资源库内部。

### 冷数据外移与取回（需配置 `cold_storage`）

```sh
python3 scripts/cold_store.py candidates --from-triage <triage.json> [--min-idle-days 14] [--min-gib 1]
python3 scripts/cold_store.py offload <目录> --user-text '<用户原话>'
python3 scripts/cold_store.py where <路径>
python3 scripts/cold_store.py restore <路径>
```

先核验反向软链与活跃消费者，经盘外工具上传校验后，仍交回 `quick_act.py`（`kind=backed_up`）复核删除本地并留取件说明。

### 一秒空间巡检（不装定时任务）

```sh
python3 scripts/disk_watch.py [--notify] [--triage]
```

一秒读 `/bin/df` 余量并与约 7 天前对比，仅在低于阈值或骤降时提醒；可按需挂进你自己的定时任务。

## 4. 实测空间汇报

`quick_act.py run` 会同步写入 `quick-space.jsonl`（每项操作前后卷余量与 APFS 容器余量）。向用户汇报结果时：

- **条目估算**（删了多少文件体积）与 **实测余量变化**（`/bin/df` 前后差额）分开写，不把克隆名义体积报成净释放；
- 仅改名隔离的条目空间估算为 0；
- 并行任务写入导致无法单独归因时如实说明。
