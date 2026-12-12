# 选择流程与交付方式

命令和行内路径均相对 Skill 根目录。文档链接相对本页。

## 流程

### 第一次使用

判断依据：`python3 scripts/plan.py propose` 打印的 `stage` 为 `onboarding`，或 `~/.sansheng/disk-cleanup/profile.json` 里既没有 `setup.version` 也没有 `onboarded_at`。

1. **快扫**（约 1 分钟，用户不用等引用检查；结果只用来出题）：
   ```sh
   python3 scripts/scan.py scan --no-refs     # 结果写到 ~/.sansheng/disk-cleanup/runs/<scan_id>/facts.json
   python3 scripts/scan.py probe projects --run <run目录>   # 认出项目、已装工具、成品候选目录和本机情况，写 projects.json
   ```
   告诉用户：第一次要多花一点时间认识你的电脑，以后会快很多。

2. **发设置页**：`python3 scripts/plan.py setup --run <run目录>` 生成 `setup.html`，把路径交给用户，说一句“按你的电脑出题，大多数题有推荐，可以点‘全部按推荐’；这页只保存设置，不会删任何东西”。按机器出题：没装 Docker 就不问 Docker。
   - 第一次：全部适用的题（`stage=onboarding`）。
   - 老用户升级：`propose` 打印 `setup_upgrade: true` 时，先发只补新题的版本（`plan.py setup --mode upgrade`），之前的设置都保留，再发清理看板。
   - 用户说“改设置”“重新认识我的电脑”：`plan.py setup --mode edit`，所有题预填现值，导出只带改动过的题。
   - 用户说“跳过设置”：存一个只含 `叁笙清理 · 初始设置`、`设置版本: 1`、`答案: {}` 三行的文件走下一步，全按默认，以后不再弹。
   - **发出设置页的同时，在后台启动完整扫描**（`nohup python3 scripts/scan.py scan > <run目录>/full-scan.log 2>&1 &`，约 7 分钟），用户答题的几分钟里就扫完了，不让用户额外等。

3. **保存设置**：用户回传抬头为“叁笙清理 · 初始设置”的文本，存成文件，`python3 scripts/plan.py profile --apply <文件> --scan-id <scan_id>`。这是保存设置，不是清理授权，`act.py` 也不接受它。输出里的“补充（用户原话，不存档）”由你翻译成一句规则或备注：`python3 scripts/memory.py pending add --text "<一句话>" --kind protect|rule|note [--value JSON]`（写法见 contract.md 第 10 节）；它会出现在下一张清理看板上请用户点“对 / 不对”，确认前不生效。

4. **第二轮：完整扫描 + 深度复审**（按设置分配精力）：快扫没查引用，它的结果只用来出题，不能支撑任何删除卡，所以用第 2 步在后台跑完的那次完整扫描（还没跑完就等它；没启动就现在跑 `python3 scripts/scan.py scan`）：
   ```sh
   python3 scripts/scan.py probe projects --run <完整扫描的run目录>   # 新的扫描要重跑
   ```
   用户在设置里新标的成品目录，后台扫描时还不知道：写完计划后照常跑 `probe item-refs`（见下文），它会按新范围补查引用，`check` 才放行相关条目。
   - 用户的文件一律经 `python3 scripts/peek.py --run <run目录> <路径>` 读，不直接 `cat`；它按用户授权的读取范围放行，凭证类永远拒绝，每次读取都记录，成果页会列出（见 judgment.md 第 10 节）。读之前向用户说明：读到的内容会发给你所用的 AI 服务商。
   - 常用工具、进行中项目同样分析占用和增长；按具体子任务、输入、产物、运行状态拆分，不把项目状态当作所有文件仍有用的证明。
   - 认不出的大目录先调查，再用 `memory.py identity set` 记成本机身份卡（judgment.md 第 11 节）；用 `python3 scripts/scan.py probe done-evidence --run <run目录> --path <目录>` 找“做完了”的证据（第 12 节）；有长期价值的素材给“归档”选项（第 13 节）；会一直涨的来源按用户的 `governance_mode` 写治本建议（第 14 节）。
   - 然后进入下面的“扫描与判断”（扫描已经做过，从“逐组判断”接着做）。

### 以后每次

扫描 → 判断与写计划 → 校验、封存、提案 → 清理看板或对话确认 → 执行 → 成果页。新出现的项目、标成“进行中”却很久没动的项目，在对话里或看板上单题问一句；设置不再重发。

**没有可直接删除的项目，也必须交付判断入口**：不得把“没有通过校验的可执行项”说成“没有东西可清理”，也不得用磁盘余量充足作为结束理由。此时仍生成并交付看板：说明哪些确实在用、哪些只是尚缺证据。对于只因任务状态、用途或副本不明而暂时保留的对象，按具体任务拆卡，`verdict: keep` 并写 `question`；看板会给“想清理，继续查 / 保留 / 暂不确定”的选择。不要把所有未判断的大目录合成一张“其他资料”后结束。

看板只有一个导出按钮“复制清单，发给 Agent”：一段文本里先是“叁笙清理选择”，有待决定答复时后面接抬头“叁笙清理 · 待核查答复”的部分，这一部分**不是删除授权**，`act.py go --from-board` 只把前一部分当清理授权、答复另存为 `review-answers-<时间戳>.txt`。用户选“想清理，继续查”后按具体对象补查，重新写计划、校验并交付清理清单；仍在运行、绝对保护和确有依赖的对象继续保留，不因答复而放宽条件。大项目“进行中”不证明其中每个旧子任务都还要用；可以询问具体旧任务是否需要清理，但不能自动改整个项目状态或直接删除。没有待核查项时也展示占用与保留依据，不发送空的“回复好就删”邀请。
