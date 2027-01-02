---
name: lrw-bio-orchestrator
description: >-
  仅在用户明确要启动、续跑、查看、取消、争辩（debate）或出图（viz/learn-viz）`lrw-bio-orchestrator` 多 Agent 生信守护编排闭环时触发。单纯用 `lrworkspace` MCP 查目录、读 manifest/日志、看 Slurm/PBS 状态或做临时 QC 审计时不要触发本技能。
---

# lrw-bio-orchestrator

通过零 Token 守护脚本 `scripts/daemon_runner.py` 串联本插件 `agents/` 下的 **6 个异构角色**（`bio-architect`、`bio-co-pi`、`bio-engineer`、`bio-code-reviewer`、`bio-result-auditor`、`bio-visual-designer`），编排本地 (`local`) 与远程 `lrworkspace-mcp` (`lrw`) 双后端生信任务。

## 硬性上下文约束（防误读浪费额度）

- 主对话**禁止读取**：`scripts/daemon_runner.py` 源码、`references/USAGE.md`、`visual-memory/*`，以及除 `bio-architect.md` 和阶段二预审用的 `bio-co-pi.md` 外的其他角色 `.md`（它们由守护脚本在独立子进程里自动加载）。
- **严禁主对话绕过闭环亲自干活**：一旦进入 `lrw-bio-orchestrator` 任务，主对话**禁止**直接手改业务脚本 `scripts/*`、直接调 `workspace_write_file` 上传业务脚本、或绕开 `daemon_runner.py` 直接调 `workspace_submit` / `workspace_run` 提交计算作业与设短定时器轮询。无论遇到熔断（`ESCALATED_STATIC_REVIEW` / `EXEC_FAILED` / `AUDIT_RETRY` / `CIRCUIT_BROKEN`）还是发现运行太慢需要优化加速，**一律走完整闭环**：架构师判断（纯工程问题免打扰用户直接出 `03_escalation.md` 或修订意见）→ `daemon_runner.py resume <任务目录> --skip-architect`（自动喂给工程师改码 → 实际环境极小数据 `smoke_test` → 异构审码 → 哈希锁 → 守护提交与零额度监控 → 终审归档）；并行作业阵列走 `--lrw-route array` 或 `watch-array`。
- **插件自身缺陷先记账、完事再交互改进**：若报错、误拦或返工根因来自本插件自身的硬编码、提示词冲突或不合理默认设置（不是普通任务脚本 bug），先让 `bio-architect` 记录证据到 `<任务目录>/state/plugin_feedback.md` 并推 `[异常]`，**不要在任务中途静默改动插件**；等当前任务完成后，再向用户提出交互式讨论（根因证据、改法与副作用），确认后再改插件并验证。
- 仅 `bio-architect` 与 `bio-co-pi` 已由插件原生注册为对话 subagent：启动或进入阶段二预审时**直接调用 `invoke_subagent`**（无需 `read_file` 读取 `bio-architect.md` / `bio-co-pi.md`，更严禁调 `define_subagent` 把百行提示词重复回显进主对话上下文；仅当系统 `<subagents>` 列表确实未加载插件 subagent 时才回退一次 `read_file` + `define_subagent`）。
- 查集群目录、读文件、看日志等零散操作直接走 `lrworkspace` MCP，不要进本技能流程。
- `helium` 模型默认固定 **`xhigh`**，不使用 `high` 档位。

## 进度汇报与等待规则（子代理主动推摘要，主界面免轮询）

- **每个子代理主动发摘要**：凡是作为对话内 subagent 运行且持有 `send_message` 工具的角色，在对外沟通、传递信息或阶段交接时，都要给主对话发 1～3 行简短摘要（正常：`[摘要] <角色> → <下一步>: <关键状态>`；异常/质疑/阻断/失败：`[异常] <角色>: <问题与证据>`）。
- **主界面只处理异常**：收到正常 `[摘要]` **无需处理**（不调用额外工具、不做二次核验、不复述展开，继续被动等待即可）；**只有返回 `[异常]`**（或 `STATUS: DEBATE`、`NEED_ENV_PROBE`、`RETRY_CODE`、`ESCALATE_*`、非零报错、数据异常）时才介入处理。
- **禁定时轮询**：严禁循环 `sleep`、反复调用 `status` / `manage_task`，也**不要用 `schedule` 设置 1 小时或其他定时查询**；后台 `daemon_runner.py` 持续零 Token 监控，主界面只被动等待完成回执或子代理 `[摘要]` / `[异常]`。
- **会话侧边栏面板（`LRW Bio`）自动绑定与低消耗查状态规则**：
  - **主动绑定当前会话且严格会话隔离**：启动 `lrw-bio-orchestrator` 立项或创建首个任务目录时，主对话应顺带调用一次 `open_bio_panel(conversation_id="<当前会话 Conversation ID>", task_dir="<任务或项目目录>")`（系统提示词 `<user_information>` 中的 `Conversation ID`），使右侧边栏 **`LRW Bio` 面板**自动打开并锁定到当前会话；面板也会主动扫描当前会话日志与守护进程记录的 `ANTIGRAVITY_ROOT_CONVERSATION_ID`，**仅展示当前会话内的项目与分阶段子任务（总-分视图），绝不跨会话串台**。
  - **任务状态单轮直读磁盘，不用会话复用或 `@会话ID`**：远程任务长跑期间切勿在已膨胀的主对话或 `/btw` 里追问状态——直接在会话右侧 `LRW Bio` 面板查看「架构」（点击发光**服务器**贴纸直达运行中任务的「任务状态」）、「全局地图」（总-分展示本会话全部任务，点击任一任务选择「代码查看 / 任务状态 / 结果查看」），或点「刷新状态总结」（对应 `daemon_runner.py brief <任务目录>`）：**任务状态与 `brief` 总结采用无状态单轮直读磁盘当前快照，不复用旧会话 ID 也不挂载 `@会话ID`**，避免旧日志累加上下文。
  - **长间隔跨阶段新开对话与内部改码热缓存边界**：仅在人工隔了 1 小时以上需要新开聊天窗口推进**下一阶段科学讨论**时，才用 `@[conversation:"旧会话标题或ID"]` + `PROJECT_MAP.md` / 上阶段 `README.md` 轻载衔接（禁止通读 `transcript.jsonl`）；守护脚本内部的 `session_key` 会话复用仅用于 55 分钟热缓存窗内连续多轮修改/复审同一份代码的 `engineer` / `code_reviewer` / `architect`。

## 主动启动流程（先创建架构师 Agent）

当用户主动启动 `lrw-bio-orchestrator` 任务时，按以下顺序执行：

1. **第一步直接轻载唤醒架构师 subagent、绑定当前会话侧边栏面板并深入讨论立意与方案**：直接调用 `invoke_subagent` 唤醒插件原生注册的 `bio-architect`（`Role: "Bio Architect"`, `Model: "Gemini Neon (High)"`，省去 `read_file` + `define_subagent` 的双倍上下文开销），并在同一轮并行调用一次 `open_bio_panel(conversation_id="<当前会话 Conversation ID>", task_dir="<任务或项目目录，若已确定>")` 让当前会话右侧边栏主动绑定并跟踪本会话任务。**严禁在主对话里先大规模调集群命令读数据表或粘贴长篇环境全文**——若已明确需求，先把初始背景简要落盘到 `<任务目录>/00_request.md`，传给架构师的 Prompt **只放 5～15 行核心背景 + 磁盘文件路径指针**（`00_request.md`、对应 `servers/*.md` 路径与 3 行精简环境摘要、`PROJECT_MAP.md` 路径；若主对话此前已有口头讨论但未全部写进 `00_request.md`，可附主会话日志路径供架构师仅在缺信息时按需检索，**禁止让架构师通读整份主会话 `transcript.jsonl`**）。
   - **可选省轮次捷径与工程师前置数据探路（`init` + `recon`）**：若已明确工作区或任务目录，可先运行 1 条零 Token `python $runner init [任务目录] --backend lrw --workspace <工作区名>` 一次拿齐精简环境索引、`servers/*.md` 路径与 `PROJECT_MAP.md` 摘要；若上游输入目录结构、压缩包原样表头或基因/染色体 ID 编码尚不清楚（或架构师返回 `NEED_DATA_RECON:`），直接运行 `python -u $runner recon <任务目录> [--backend lrw --workspace <工作区名>] [--paths <路径>]`——由 `bio-engineer` 以 `Helium Medium` 前置只读摸清路径、表头与 ID 特征写入 `<任务目录>/state/data_recon.md`，同时供架构师定方案、Co-PI 预审及工程师后续 `Helium XHigh` 写码热缓存复用。
   - **强制两段过审 + 阶段二默认 Co-PI 异构红队预审 + 落盘可读蓝图（立意深度 + 方法细节缺一不可）**：架构师每轮按“目标 → 输入 → 方法细节 → 拆分 → 验收”的顺序聚焦当前阶段相关的所有问题并推进，且必须完整走完两段过审：
     1. **阶段一（`STATUS: DEBATE [阶段一：工作内容与前提确认]`）**：由 `bio-architect`（`Neon High`）与研究者深度碰撞**科学目的、这套方案做完能解释什么生物学机制/演化规律、相比常规套路有什么创新切入点**、前提盲区、输入/样本/参考版本、暂不做什么及长任务拆份（**阶段一不启动 Co-PI**，避免前提未对齐前白吵）。
     2. **阶段二初稿 → 默认后台 Co-PI 异构红队预审（`daemon_runner.py co-pi`，`Helium XHigh` ↔ `Neon High`，最多 3 轮，零主对话传话筒消耗）**：阶段一确认、架构师写出阶段二方法蓝图初稿后，**在交给研究者审阅前**默认自动执行（仅当用户明确要求“跳过 Co-PI”时跳过）：
        - **首选零传话筒方式**：主对话将架构师阶段二初稿落盘到 `<任务目录>/01_method_draft.md`（同步确保有简短 `00_request.md`），随即直接运行 1 条 `python -u $runner co-pi <任务目录> [--backend lrw --workspace <工作区名>]`——由脚本在独立热会话内完成 `Helium XHigh` Co-PI ↔ `Neon High` 架构师最多 3 轮互审（第 1 轮无硬伤即早停；中间轮次 `MODE = CO_PI_DELTA` 仅吐增量补丁不重写全文；收敛后一次性合并进 `01_method_draft.md` 并记录完整历程至 `state/co_pi_review.md`），**主对话绝不在两个 subagent 之间来回复制粘贴百行蓝图**！（仅当无 CLI 环境时才回退 `invoke_subagent` 唤醒原生 `bio-co-pi` 传路径指针互审。）
     3. **阶段二交付研究者确认（`STATUS: DEBATE [阶段二：方法细节确认]`）**：给出经 Co-PI 预审原地更新后的 `<任务目录>/01_method_draft.md` 可点击链接（覆盖：科学目的/解释力/创新点与暂不做什么、输入/输出流向表、逐步软件/自写脚本与预期核心命令骨架、关键参数决策表、并行策略与验收/停止条件、Co-PI 预审结论与残留分歧、待研究者拍板项），方便用户在编辑器中逐条核对；后续小幅微调原地更新该文件，不再重复触发 3 轮 Co-PI。
     主对话原样转达待拍板项（合适时可用 `ask_question` 或自然对话交互），等用户回应后再用 `send_message` 回传同一架构师 subagent；**若架构师跳过阶段二直接输出 `01_spec.md`，主对话禁止落盘，必须立刻打回要求补走「阶段二：方法细节确认」并输出可读方法蓝图**；严禁主对话替用户默认确认或跳过讨论；
   - **与 `/goal` 协作边界（防冲突）**：立项两段过审期间严禁因为处于 `/goal` 模式而跳过讨论或代用户拍板；只有两段过审完成、签发 `01_spec.md` 并交给 `daemon_runner.py` 后，才进入 `/goal` 无人值守执行阶段（期间严禁主动轮询或绕开 `daemon_runner.py` 手改脚本，被动等待回调与子代理摘要）；
   - **定稿后代码问题免打扰**：方案一旦在首轮讨论确定，后续因纯代码/工程问题（不改变科学问题、分组、核心阈值或输入输出契约）需要架构师时，由架构师自行拍板推进，不再拉起用户讨论（仅发 `[摘要]`）；涉及科学契约变更或真实数据异常时才交回用户；
   - 若返回 `NEED_ENV_PROBE`：跑一次 `daemon_runner.py probe-env ...` 再回传；若返回 `NEED_DATA_RECON`：跑一次 `daemon_runner.py recon <任务目录> ...` 生成 `state/data_recon.md` 再回传该 subagent；
   - 只有双方充分讨论确认并收到正式 `01_spec.md` 后，才落盘到 `<任务目录>/01_spec.md`（同步留一份 `00_request.md`，并清理已定稿的临时草稿 `01_method_draft.md`，确保唯一权威蓝图）。
2. **第二步交由守护脚本接管写码、代码方案确认（10 min 无响应转架构师代审）与执行验收闭环**：写入 `<任务目录>/01_spec.md` 后加 `--skip-architect` 调用 `python -u .../daemon_runner.py run`：
   - **工程师代码方案确认硬卡口（首轮完整展示 + 审核纠错后增量展示 + 10 分钟超时转架构师自动确认）**：
     - 工程师写完代码并在真实运行环境通过极小数据 `smoke_test` 后，生成 `<任务目录>/01b_code_walkthrough.md`（首轮完整展示逐步逻辑、代表性代码示例与冒烟结果；后续经代码/结果审核员纠错返工时，**已通过确认并固定 SHA256 的未变脚本不再重复展示**，仅增量展示变更脚本的纠错逻辑与 diff），每轮末尾固定声明：**“等待用户审核，10 min无用户，则由架构师审核确认并开展后续工作”**；
     - 在交互式对话中启动时建议加 `--pause-on-walkthrough`：脚本在产出 `01b_code_walkthrough.md` 后立即暂停唤醒主对话，主对话向用户展示 `[01b_code_walkthrough.md]` 链接与代表性逻辑摘要，并**同时调用 `schedule(DurationSeconds=600, TimerCondition="any")`**：
       * 用户在 10 分钟内确认 → 运行 `python -u $runner confirm-code <任务目录> --approve --resume`（锁定脚本 SHA；随后通过异构审码且 SHA 未变时不再重复打扰，直接上锁执行）；
       * 用户提出修改 → 运行 `python -u $runner confirm-code <任务目录> -m "用户修改意见" --resume`（工程师增量修改后再次增量展示确认）；
       * 满 10 分钟无用户响应（计时器触发）→ 运行 `python -u $runner confirm-code <任务目录> --architect-auto --resume`（自动由总架构师对照 `01_spec.md` 审核确认并继续执行，保障 `/goal` 等长任务绝不死等）；
     - 若未传 `--pause-on-walkthrough`（如独立终端直跑），`daemon_runner.py` 内部自带 600 秒（10 分钟）等待循环（期间随时可在另一终端敲 `confirm-code --approve` 或 `-m`），满 10 分钟无响应同样在进程内自动调用架构师审核确认并继续。
   - **可重复性五道硬锁与跑后归档**：执行期自动注入 `PYTHONHASHSEED=42`、启动时间戳基线（拦截历史旧文件冒充新产出）、阵列 `shuffle_seed=42` 与远端 `._array_guard.sh` 脚本 SHA256 锁，并在完成后生成不可篡改溯源账本 `state/provenance.json` + `state/results_sha256.tsv`（美工 `viz` 运行后二次校验结果哈希防篡改）；结果终审 `PASS` 后自动校验归档高精度数字溯源，输出 `README.md` 并更新项目根目录 1 页 `PROJECT_MAP.md`。
   - **严禁黑盒吞输出**：启动 `daemon_runner.py` 时**严禁**写 `nohup ... > daemon_live.log 2>&1 &` 再配 `tail --pid="$DPID" -f /dev/null`（监听 `/dev/null` 会让后台任务面板彻底空白）。直接前台运行 `python -u daemon_runner.py ...`；如确需额外留存日志文件，只能用 `2>&1 | tee <log>` 或 `tail --pid="$DPID" -f <log>`。
3. **长任务必须按份串行闭环 + 阶段间科学复盘（Stage Pivot Check）**：若架构师将长任务拆成 `N` 份（如 `01_<stage>/`、`02_<stage>/`…），主对话**一次只推进当前一份**（写脚本 → 实际环境极小数据 `smoke_test` → 审核 → 运行 → 验收归档）。等当前份拿到 `PASS` 并归档（自动把新暴露的反常/阴性线索与切入建议刷入 `PROJECT_MAP.md` 第四节 `OPEN_QUESTIONS / NEXT_PIVOT`）后，再把上一阶段 `README.md` 与 `PROJECT_MAP.md` 路径传给 `bio-architect` 先做 5～10 行**阶段间科学复盘与方向校准**（看前期结果解释了什么、是否该调整下一阶段问法或放大新线索），与研究者确认后再推下一份 `01_spec.md`；禁止机械盲推后续阶段。
4. **最终呈现（Present，按需触发）**：全部阶段收官且用户明确要求生成汇报/演示稿/总结 HTML 时，按同插件内的 `present-html` 技能（`../present-html/SKILL.md`）输出“黄金三段式（方法前置卡 → Base64 WebP 白框原图 → 逐面板导览）”、零交互、可打印 PDF 的静态 HTML（含预览版与离线便携版，并通过零反引号/零 LaTeX/零 `onclick` 自检）。平时运行与监控期间不要读取 `../present-html/SKILL.md`。

## `00_request.md` 最小模板

```markdown
# 任务目标
一句话说明要回答的科学问题或分析目标

# 执行环境与数据
- 后端 / 工作区：local 或 lrw (<工作区名>)
- 输入数据路径：（绝对路径或相对 work 根路径）
- 物种 / 参考基因组 / 分组信息：

# 预期输出与验收标准
- 关键输出文件、筛选口径与必须检查的质控项
```

## 核心命令速查

```powershell
$runner = "<plugin_dir>/skills/lrw-bio-orchestrator/scripts/daemon_runner.py"

# 查看本机环境、AGY 共享服务状态与已注册 lrworkspace 远程工作区
python -u $runner workspaces

# 可选：零 Token 起手工具（一次拿齐精简环境索引与 PROJECT_MAP.md；省略任务目录时纯只读）
python -u $runner init [任务目录] --backend lrw --workspace <工作区名>

# 仅在架构师要求时补探环境或委托工程师前置数据探路；阶段二初稿落盘 01_method_draft.md 后零传话筒跑 Co-PI 预审
python -u $runner probe-env --backend lrw --workspace <工作区名> --tools codeml,mcscanx
python -u $runner recon <任务目录> --backend lrw --workspace <工作区名> --paths /share/data/raw_dir
python -u $runner co-pi <任务目录> --backend lrw --workspace <工作区名>

# 已有架构师定稿的 01_spec.md 时：写码+冒烟后展示 01b_code_walkthrough.md 等待用户确认（10 min 无响应转架构师代审）
python -u $runner run <任务目录> --skip-architect --pause-on-walkthrough --backend lrw --workspace <工作区名>
python -u $runner confirm-code <任务目录> --approve --resume --backend lrw --workspace <工作区名>
python -u $runner confirm-code <任务目录> -m "把第2步过滤改成保留NA单列标记" --resume --backend lrw --workspace <工作区名>
python -u $runner confirm-code <任务目录> --architect-auto --resume --backend lrw --workspace <工作区名>  # 满 10 min 无用户响应触发
python -u $runner run <任务目录> --skip-architect -i --with-viz

# 按需低消耗（Helium Low ~3k tokens）生成人话版 Agent 实质结果总结（替代高消耗主对话 /btw）
python -u $runner brief <任务目录> --workspace <工作区名>

# 若完全交给脚本托管立项与多轮争辩（默认在阶段二蓝图交付用户前自动运行最多 3 轮 Helium XHigh Co-PI 预审；跳过加 --no-co-pi）
python -u $runner run <任务目录> -i --with-viz
python -u $runner debate <任务目录> -m "反驳依据或补充实验背景" --auto-continue  # 强推加 --force-accept-risk

# 查状态、续跑、取消、附着监控已提交的 workspace_submit 作业阵列
python -u $runner status <任务目录> --tail 40
python -u $runner resume <任务目录> --with-viz
python -u $runner cancel <任务目录>
python -u $runner watch-array <任务目录> --workspace <工作区名> --job-id <JOB_ID> --run-dir ._lrworkspace_jobs/run.<ID> --post-action resume
python -u $runner run <任务目录> --skip-architect --backend lrw --workspace <工作区名> --lrw-route array --cpu 24 --maxcpu 192
# 注：全局默认不传 --mem / --time-limit（留空不限制内存与墙钟），仅当用户显式指定时传入

# 单独唤醒 CNS 美工出多方案图 / 更新审美手册（visual-memory/ 由脚本自动读写）
python $runner viz <任务目录> -f "主图用进化树对齐点阵图，禁用红绿，物种名斜体"
python $runner learn-viz -f "所有差异表达图用雨云图展示原始分布并标效应量与n"
python $runner learn-viz -r <顶刊参考脚本或笔记路径> -t "比较基因组共线性与选择压力主图"
```
