# 深查引用、备份与授权

命令和行内路径均相对 Skill 根目录。文档链接相对本页。

## 深度调查与授权

大型目录必须下钻到子任务；小于扫描阈值的文件也按类型、创建/修改时间和用途聚合，避免数百个小目录合计几十 GB 却全部漏掉。用 `scripts/deep_inventory.py ROOT --out FILE` 采集只读清单；时间只作线索。重复文件须逐字节哈希、明确保留副本及依赖；重复统计不能直接当作可释放空间。

大量旧执行现场、登记副本或中断初始化构建树，按 [task-retirement.md](task-retirement.md) 追踪具体阶段与实际生产脚本。通过窄 checkpoint 证明已退役副本，仍走完整保护与封存执行；不能因为父项目进行中而停止调查。怀疑 Agent 宿主在别处先生成再复制时，按 [工作区落盘链](cards/git-worktree-build.md#从-agent-宿主追到真正的落盘位置) 核对活跃配置、准备区、专属与原生 Agent home、最终交付位置；只扫描软件同名目录不能证明没有副本。

当前用户系统临时区中的 Node 编译缓存，使用 [包管理与构建缓存卡](cards/package-managers.md#当前用户的-node-编译缓存) 的 `scripts/node_compile_cache.py` 专用入口；它从系统发现根目录、封存精确文件，按 plan → check → dry-run → pilot → run 执行，不开放任意临时路径清理。

**Agent 过程资料的固定扫描位置**：每轮都按 [agent-junk-locations 卡](cards/agent-junk-locations.md) 逐项量 Codex / Gemini / Grok 会话与生图、`~/Documents/Codex/<date>/task-N`、`$TMPDIR` 的同步工作树与渲染缓存、`build-tmp` 暂存槽、`locked initializing` 的登记残留和模型权重；工作树内按“跟踪 / 未跟踪+忽略”分开计量，并与主仓同名目录比体积和活跃度。

**新鲜度检查要说清改了什么**：“24 小时内有改动”只看真实内容写入，忽略 `.DS_Store`、`*.lock`、`index`、`*.pyc`、目录 mtime/ctime 和只改元信息的文件（如 `.agent_harnesses.json`）；报告时列出最近改动的文件名和时间，而不是只给一个计数。仅元信息变化不再当作“正在使用”，但仍走进程与引用检查。

**估算释放量要扣掉共享块**：先用 `/usr/bin/stat -f %l`（必须写全路径） 找硬链接，同 inode 只计一次；APFS 克隆无法用 du 区分，标“可能为克隆、实际释放待实测”。同一轮里把旧目录打包成 tgz 放在同一磁盘会抵消释放量；并发的构建、同步工作树和渲染也会吃掉余量。报告按“条目核算 / 打包新增 / 并发增长 / 磁盘实测”四项分开写。

**看不见的地方要说出来**：终端没有“完全磁盘访问”时，`~/Library/Containers`、`Group Containers`、Mail、Messages 等只能量到极小值；报告里写明“未覆盖，需在系统设置给终端完全磁盘访问后重扫”，不要把它们算成 0。

**问谁**：会话与生图问用户；正在跑的项目子任务问创建它的 Agent（看 README、交接说明、进程命令行里的工作目录）；部署槽位和同步工作树问持有部署锁的 Agent；定时任务相关目录问维护它的 Agent；需要 sudo 或系统设置的事给用户命令。卡片的 `question` 写明对象。

**审计要收敛为处理结论**：按占用从大到小核查本轮范围，每个已查组给出“推荐删除 / 保持路径去重 / 明确保留 / 具体缺口”之一，附实际文件范围、依据与影响。明确保留写出仍需它的消费者；缺口写出尚未取得的证据和下一步，不用笼统的“在用”“其他资料”结束。已获授权且通过现有校验的项继续执行，不等无关组全部查完。父项目活跃时，仍可核验并退休其中已完成的登记、测试、渲染或构建子阶段，保持父项目状态不变。

汇总前把跨目录候选按实际文件去重，并固定全批次的保留副本；同一文件不能同时计入删除和共享块，两个候选也不能互为唯一保留端。分别报告候选量、执行成功的条目核算量和磁盘实测余量变化；名义重复量、已扫描体积不算已释放。具体方法见 [agent-artifacts.md](agent-artifacts.md)。

会话分别记录文件是否存在、父子关系、最后一轮状态、归档标记、运行进程与项目交付状态。最后一轮 completed、归档为 false、没有进程或很久没动，都不单独证明任务结束。Codex 的 `.jsonl.zst` 也计入；压缩文件的元信息优先从只读数据库读取，读不到必须标 unknown，不直接解压巨型文件。

会话退休前按[会话内嵌素材核验](session-materials.md)检查可能只有一份的附件。执行入口须能复核原件和保留副本，无法读取的部分标明范围。

用户追问“对话怎么只有这么大”时，同时盘点普通和压缩会话、分页历史库及其 WAL、生图与工具输出、任务工作目录、构建与渲染暂存。逐组写出本机现存量、活跃或唯一副本、可处置范围；父目录与子项只计一次。查前次回执解释已经移走的部分，历史回收量另列。

用户已经明确授权清理本轮证据充分的冗余内容时，不重复索要同一授权，不伪造看板导出。保存用户原话和实际清单，照常经过 check、seal、dry-run、pilot、run；仍有唯一副本、依赖或用途疑问的对象保留并单独说明。用户要求腾空间时，清理授权覆盖清单内的永久删除；不得顺便清空整个废纸篓。

进行中项目默认继续保护；对单个临时 Git 索引提供机器可证的例外：`checkpoint={kind:"git_index", repo:"绝对路径", commit:"完整提交号", retain_ref:"refs/remotes/origin/main", sha256:"文件哈希"}`。条目必须 method=delete、scope=all、单个被忽略的普通 `.index` 文件，完整索引树必须匹配保留分支中的提交；校验和执行都重验。仍须确认生产脚本会重新初始化索引、该旧步骤不会继续消费它，并通过引用、24 小时和打开文件检查；不自动改项目状态，不清理 Git 管理目录。

本轮明确允许清理近期文件时，先写好精确 items JSON 数组，再运行：

```sh
python3 scripts/run_authorization.py --run <run目录> --items <精确条目数组.json> \
  --user-text '<用户实际原话>' --allow-recent
```

将输出的 `run_authorization` 引用放入每个对应 item。账本绑定本轮扫描、文件身份及 SHA；check、执行和删除瞬间重验。它只允许越过默认时间保护，不能越过进程占用、保护路径、Git 跟踪或仍需核实的依赖；不要修改 mtime 或把其他会话改成已完成。用户同时明确退休已完成的构建输出时可加 `--retire-completed-outputs`，并提供 `completed_output_stage` checkpoint：网站装配使用保留的 manifest/receipt 和真实消费者代码，旧 APK 使用原始 version 回执及明确保留包；结构与要求见 [阶段退役说明](task-retirement.md#已完成的网站装配与旧安装包)。缺证明仍保留，不能仅以“可再生”代替。永久删除继续走原有 `--no-trash --trash-reason '<用户原话>'`，不改变个人设置。

另支持 `git_blob_copy`：已完成子任务中的测试或发布候选复制件，可用合入提交、带哈希的任务回执及完整 Git blob 恢复证明逐文件清理。不得把整个项目改成已完成，不放行受保护项目、正在使用的文件、真实 Git 管理文件或唯一成果。恢复仓库、回执不能同时出现在删除清单中。字段及反例见 [references/agent-artifacts.md](agent-artifacts.md)。

**Agent 过程资料占大头时，必须执行 [深挖与存储去向核对](agent-artifacts.md)**：分析大目录和小文件聚合、具体任务的完成证据、同内容副本、网页内嵌媒体、发布与备份覆盖。为每组说明留本地、部署到 VPS、公开对象存储、私有备份或删除的理由；不把“已上线”当成“原素材已备份”。用户要求独立模型复核时，先保存自己的结论，再经已授权 API 提交脱敏证据，比较分歧并保留实际模型回执；模型意见不能替代本机验证。

旧验收 HTML 重复内嵌 MP4 可用 `scripts/compact_review.py` 改成同目录树的媒体引用；只支持脚本明确识别的格式，完整哈希验证和恢复演练通过才执行。页面将依赖旁边的视频，交付单文件网页前须恢复。命令、保留清单及验收见上述 reference。

## 扫描与判断

1. **扫描**（只读）：
   ```sh
   python3 scripts/scan.py scan [--read-only]   # 默认阈值 500MB、引用检查 900 秒；大 git 树跳过引用扫描
   python3 scripts/scan.py probe projects --run <run目录>   # 每次必跑
   ```
   读脚本打印的摘要。出现“引用检查有 N 个搜索根没查完”时，先加大预算重扫（`--refs-seconds 1800`）；出现“没有可搜的引用检查目录”时，节点显示“引用未查”，只能保留或待定，先补成品目录再用 `probe item-refs` 补查。`/private/tmp/claude-<uid>`（Claude Code 会话临时目录）存在时默认也会扫，当前会话继续保护，24 小时内有改动默认保留；用户明确授权本轮近期文件时，按下文的精确清单授权核验，不改时间或全局默认。每个前沿节点带 git 角色、是否被打开、24 小时改动数、引用命中数、知识卡名、与上次的增长量，认下的目录还带 `identity`。

   **`probe projects` 每次扫描后都要跑**：台账里有“进行中”或“别碰”的项目而这次没有它的结果时，`check` 会让所有卡片降为保留。

2. **逐组判断**：节点的 `producer.card` 就是知识卡名，读 `references/cards/<card>.md`；没有 card 的节点按 judgment.md 四个问题自己判断，拿不准写 `decide`。需要逐项事实时运行探针：
   ```sh
   python3 scripts/scan.py probe codex-groups            # Codex 会话按来源归组；--trace N --emit <run目录>/items 逐线程核对并出条目文件，一次一组
   python3 scripts/scan.py probe codex | claude | android | grok   # 各家专项
   python3 scripts/scan.py probe worktrees --repo <仓库>  # 只接受 git 仓库
   python3 scripts/scan.py probe system | updaters | leftovers | bigfiles
   python3 scripts/scan.py probe done-evidence --run <run目录> --path <目录>
   ```
   **AI 工具的会话不能只看单个体积**：批量脚本每次只留几 MB，却能累积几十 GB，必须先归组再判断。**交互对话一律逐个出卡、逐个问**，不能因为没出图、没被引用就批量判 `clean`。

3. **按用户设置写计划**：先读 `profile.json`（各字段含义见 contract.md 第 1 节，各设置怎么影响判断见 judgment.md 第 15 节）；台账状态见第 8 节。在 run 目录写 `plan.json`，格式见 contract.md 第 4 节；条目多时用 `items_file` 引用探针生成的文件，不要手抄。同一软件或同一任务合成一张卡。卡片文字给用户看，用用户认得出的说法：`title` 写“这是什么”，`summary` 写“为什么会有”，`impact` 写“删了会怎样”，不出现节点、前沿、引用样本等内部词。`cards_used` 第一项决定类别；每张 `clean`/`decide` 卡写 `preset`（`safe` / `recommended` / `all`）。结束证据用对象形式（`merged / delivered / copy_verified`，`user_stated` 不算），引用核对用 `refs_reviewed`。

## 校验、封存、提案

```sh
python3 scripts/scan.py probe item-refs --run <run目录>   # 计划写好后：落在大目录内部的条目按自己的路径补查引用（通常一两分钟）
python3 scripts/plan.py check   --run <run目录>
python3 scripts/plan.py seal    --run <run目录>
python3 scripts/plan.py propose --run <run目录>     # 写 proposal.json，打印“方式”、一段给用户的话和三档对应的命令
```

`check` 把不满足条件的卡降级并写明原因（缺结束证据、含交互会话、被引用未核对、受保护、正在使用等，条件见 contract.md 第 4 节），降级原因要如实告诉用户；`item-refs` 查到引用的条目，打开 `item_refs.json` 看样本，只是历史记录的在卡片 evidence 里写 `refs_reviewed(history_only)` 再 check，还在用的写 `depends`。

**先预查，再承诺**（2026-11-04 两次再犯后加）：给用户可复制的授权句、或说“回一句话能腾 X”之前，先用同一份清单跑执行器的计划阶段：看板链跑 `plan.py check`，对话授权链跑 `quick_act.py plan`（不带 `--upload-missing`）；两者都不删东西。授权句只写通过的和“需点名”的条目，并写出要点名的目录名；硬保护的（如成品目录）只说明原因，不写进删除授权句。调查结论里有“已被取代”“没人用了”“旧脚本”这类话，先打开消费者脚本，看它属于哪条流程，再复述。

**按 `propose` 打印的“方式”走，不自己改判**：
- **在对话里确认**（`mode=chat`）：把它打印的那段话原样发给用户；回“好 / 稳妥 / 都删”就运行对应那一行 `act.py go --choice`；要看细节再发看板。发看板的提案 `go --choice` 一律拒绝。
- **发清理看板**：要用户看的项超过 3 项、含交互会话、或用户设了“每次都发看板”。运行 `python3 scripts/plan.py board --run <run目录>`，把路径交给用户，用几句话说能腾出多少、要用户决定什么。看板顶部写着“按你的设置……”，新项目和久没动的项目是单题卡，待确认规则每条两个按钮，卡片选项是删 / 留 / 归档（选归档要填外接硬盘路径）。用户点“复制清单，发给 Agent”后，把整段文字存成文件交给 `act.py go --from-board`。
- **新项目与久未活动**：`proposal.project_questions` 在对话里用一句话问，用户回答后 `plan.py project --key <项目键> --status done|active|archived|protected`。用户要“项目还在做，但里面的 AI 对话逐个问我”时用 `--conversations ask`（只放开按会话归属的单个 AI 对话记录；带生成图的对话、整目录、项目目录里的文件照旧保护；放开的卡只在看板上由用户一张张确认，不预填、不进对话档位，档位按钮也不勾它们），不要改成“做完了”。含交互对话或因“逐个问”放开的卡，只按用户发来的看板导出用 `act.py go --from-board` 执行，不自己算 `sel` 去跑 `act.py run`。
- **飞轮提问**：提案末尾“以后都这样吗”，用户回“以后都删 / 以后别列”就运行它打印的 `plan.py rule --key … --reply delete|keep`；回“不用”用 `--reply never`；撤销用 `--reply forget`。
- **云盘建议**（`proposal.cloud_suggestions` 非空）：只给建议和官方入口，不动云盘文件；用户自己动手前提醒别直接删除。
- **治本**（`proposal.governance_mode`）：`tell` 只说现象，`guide` 给改法，`fix` 写“同意后我来改，可撤销”；改完用 `memory.py govern record --path P --change … --undo … --bytes N` 记一笔，下次扫描 `memory.py govern check --run <run目录>` 核对有没有停涨。
