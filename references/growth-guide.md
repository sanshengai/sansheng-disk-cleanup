# 增长调查与空间巡检

命令和行内路径均相对 Skill 根目录。文档链接相对本页。

## 空间巡检（不装定时任务）

`python3 scripts/disk_watch.py [--notify] [--triage]`：一秒读完磁盘余量，和约一周前比；余量低于阈值或一周少得太多才算异常（退出码 10），`--notify` 弹通知，`--triage` 顺带跑一次分档体检。阈值写在本机配置 `watch`。Skill 不安装定时任务；用户想每天看一次，挂进他已有的定时任务。

清理中新认出的缓存或大目录，写回本机配置 `extra_tier1`（可再生缓存）/ `extra_tier3`（要问人的大目录），下次体检直接认识；只写本机配置，不改公开仓。

## 空间记录与增长调查

每次 `scan.py scan` 自动保存精简的空间记录点，并生成 `growth.json` / `growth.html`；只复用本次已测的目录元信息，不增加一轮遍历、不保存文件内容。正式清理后的磁盘实测余量另记一点，预演不记。记录保存在 `~/.sansheng/disk-cleanup/history/`，即使移走旧运行目录也能比较。

看板首页以容量条、已用空间构成和分类占用为主；已用与剩余只在双色容量条内标注，扫描时间单独显示、不换行。增长详情放左侧“空间变化”，设置详情默认收起，避免长段说明占据首页。

用户问“最近为什么少了几十 GB / 谁在快速占空间”时，直接调查增长，不必先进入删除流程：

```bash
python3 scripts/space_history.py import                         # 一次性补入既有扫描与正式回执
python3 scripts/space_history.py list
python3 scripts/space_history.py compare --run <本次运行目录>    # 自动跳过不可比的局部扫描
python3 scripts/space_history.py compare --run <本次运行目录> --baseline <指定scan_id>
```

默认比较最近一次同电脑、同磁盘容量、同主要根范围和扫描配置的记录；调查一周增长时可指定更早基准。旧记录缺少磁盘设备身份时只依据已有电脑、路径与容量，不能声称已核验卷身份。两次都实际量到、且无扫描缺口的同一目录才计算增减；上次未单列不能按零，父子目录不能重复累计。将磁盘余量变化、已定位目录净变化和尚未归因的差额分开说，别把差额推断成系统垃圾。清理后若只记了磁盘余量，不能冒充目录也重新扫描过。

调查不能止于已知目录清单：先对齐整盘、卷和目录统计口径；差额大时检查本轮未覆盖的位置（包括由系统发现的用户临时区）、APFS 共享块、快照、已删除但仍打开的文件，以及扫描期间运行的构建。发现大量重复应用克隆时按 browsers 卡追到启动与退出流程，不能只说“系统缓存”或把名义体积当成可释放量。发现新位置只增加只读调查，不自动开放删除。

从增长最大的目录追到产生它的任务、工具与用途，读取仍走 `peek.py`。可将已经查证的解释写入本轮 `growth-notes.json`（`{"绝对目录路径":"解释与证据"}`）后重跑 compare，随报告展示。新增占用不等于垃圾，不改项目状态、不授予删除权限。用户选择“继续查”后继续核查并交付证据，不重复问已回答的同一道题。

已核查项可写本轮 `review-status.json`（`schema: review-status/1`、`scan_id`、`entries: [{id,status:"investigated",summary}]`），并交付本轮 `review.html`，再生成看板。看板会展示已核查数量，不再重复询问这些方向；该文件仅用于展示，不能改变 verdict、封存或删除授权。

## 知识卡

`references/cards/` 中，每张卡说明一类对象：存储位置、怎么判断还在用、原生清理方式、不能做的事、通常只需问用户的那一句话。

| 卡 | 对象 |
|---|---|
| claude-code、codex、grok、gemini-antigravity、cursor | AI Agent 的会话、生成图、版本与状态 |
| model-caches、package-managers | 模型权重、浏览器内核、各类包缓存 |
| android、xcode、docker | 模拟器、SDK、镜像、构建缓存 |
| git-worktree-build、pipelines | 工作树、构建产物、自建流水线的中间稿与快照 |
| macos-system、chat-netdisk | 系统快照与缓存、聊天软件与网盘 |
| browsers、app-updaters-installers、creative-media | 浏览器、更新暂存与安装包、剪辑设计音乐游戏 |
| large-old-files | 下载、桌面、文稿、影片里长期不用的大文件 |
| agent-junk-locations | 各家 Agent 与自建流水线固定落盘位置、工作树 ignored 目录比对、完成标记 |

本机私有信息写在 `~/.sansheng/disk-cleanup/profile.json`，不放进本 Skill：引用检查目录、保护路径、设置页答案、项目台账、认下的目录、记忆等。格式见 contract.md 第 1 节。
