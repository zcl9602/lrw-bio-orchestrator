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
- 仅在用户主动启动新任务、需要先创建架构师 subagent 时，读取一次本插件目录下的 `agents/bio-architect.md`（相对本 `SKILL.md` 为 `../../agents/bio-architect.md`）作为系统提示词；仅在进入阶段二方法蓝图 Co-PI 预审时，读取一次 `agents/bio-co-pi.md`（相对本 `SKILL.md` 为 `../../agents/bio-co-pi.md`）创建 `bio-co-pi` subagent。
- 查集群目录、读文件、看日志等零散操作直接走 `lrworkspace` MCP，不要进本技能流程。
- `helium` 模型默认固定 **`xhigh`**，不使用 `high` 档位。

## 进度汇报与等待规则（子代理主动推摘要，主界面免轮询）

- **每个子代理主动发摘要**：凡是作为对话内 subagent 运行且持有 `send_message` 工具的角色，在对外沟通、传递信息或阶段交接时，都要给主对话发 1～3 行简短摘要（正常：`[摘要] <角色> → <下一步>: <关键状态>`；异常/质疑/阻断/失败：`[异常] <角色>: <问题与证据>`）。
- **主界面只处理异常**：收到正常 `[摘要]` **无需处理**（不调用额外工具、不做二次核验、不复述展开，继续被动等待即可）；**只有返回 `[异常]`**（或 `STATUS: DEBATE`、`NEED_ENV_PROBE`、`RETRY_CODE`、`ESCALATE_*`、非零报错、数据异常）时才介入处理。
- **禁定时轮询**：严禁循环 `sleep`、反复调用 `status` / `manage_task`，也**不要用 `schedule` 设置 1 小时或其他定时查询**；后台 `daemon_runner.py` 持续零 Token 监控，主界面只被动等待完成回执或子代理 `[摘要]` / `[异常]`。
- **长间隔 / 缓存过期省额度规则（优先用 `@旧会话` 轻载衔接）**：
  - Prompt 缓存约 **1 小时**后失效；远程任务长跑期间**切勿唤醒已膨胀（>150k）且冷掉的旧对话去问状态**——查状态优先看后台任务实时输出、`python daemon_runner.py status <任务目录>`、`<任务目录>/README.md` 或 `<项目根目录>/PROJECT_MAP.md`（零 Token）。
  - 间隔超过约 1 小时后需要推进下一阶段、复盘或继续讨论时，**直接新开一个干净对话**，用 `@[conversation:"旧会话标题或ID"]` 挂载背景，并明确指向 `PROJECT_MAP.md`、上一阶段 `README.md` 或当前 `01_spec.md`（优先读磁盘归档文档，**禁止通读整个 `transcript.jsonl`**），开局只需约 20k 上下文即可无缝衔接，避免冷读整包旧历史。
  - 守护脚本内部对 `engineer` / `code_reviewer` / `architect` 的 CLI 续聊会话也内置约 **55 分钟**热缓存窗口与单会话 **6 轮**防雪球上限（可通过 `AGY_SESSION_CACHE_TTL_SEC` / `AGY_SESSION_MAX_TURNS` 调整）：窗口内同底座跨档位直接复用热会话；超窗或超轮自动新开轻量会话并附 `@[conversation:<cid>]` 按需引用。

## 主动启动流程（先创建架构师 Agent）

当用户主动启动 `lrw-bio-orchestrator` 任务时，按以下顺序执行：

1. **第一步立即创建架构师 subagent 并与用户充分讨论**：调用 `define_subagent` 定义 `bio-architect`（`EnableWriteTools: false`, `EnableMCPTools: false`, `EnableSubagentTools: false`，系统提示词取自本插件目录下的 `agents/bio-architect.md`，相对本 `SKILL.md` 为 `../../agents/bio-architect.md`），随即调用 `invoke_subagent`（`Role: "Bio Architect"`；按角色要求使用 `Gemini Neon (High)`，否则 `inherit`），直接把任务目标、已知输入/工作区、对应 `servers/*.md` 路径和精简摘要（仅调度器/核数内存/已核实工具名/未预装项，**不要粘贴全文**），以及项目根目录的 **`PROJECT_MAP.md` 路径（若存在）** 交给它先做前提审视与方案设计。
   - **可选省轮次捷径（非硬门槛）**：若已明确工作区或任务目录，可先运行 1 条零 Token `python $runner init [任务目录] --backend lrw --workspace <工作区名>` 一次拿齐精简环境索引、`servers/*.md` 路径与 `PROJECT_MAP.md` 摘要（省略 `[任务目录]` 时纯只读不建目录），省去反复调 `workspace_status`/`workspace_cluster_info`/读档案；需要探查真实原始数据文件或上游表头时，照常按需用 `lrworkspace` MCP。
   - **强制两段过审 + 阶段二默认 Co-PI 异构红队预审 + 落盘可读蓝图（工作内容 + 方法细节缺一不可）**：架构师每轮按“目标 → 输入 → 方法细节 → 拆分 → 验收”的顺序聚焦当前阶段相关的所有问题并推进，且必须完整走完两段过审：
     1. **阶段一（`STATUS: DEBATE [阶段一：工作内容与前提确认]`）**：由 `bio-architect`（`Neon High`）与研究者对齐科学目标、前提与盲区、输入/样本/参考版本、暂不做什么及长任务拆份（**阶段一不启动 Co-PI**，避免前提未对齐前白吵）。
     2. **阶段二初稿 → 默认 Co-PI 异构红队预审（`bio-co-pi`，`Gemini Helium (XHigh)`，最多 3 轮，早停 + 增量补丁）**：阶段一确认、架构师写出阶段二方法蓝图初稿后，**在交给研究者审阅前**默认自动执行（仅当用户明确要求“跳过 Co-PI”时跳过）：
        - 主对话读取一次 `agents/bio-co-pi.md`（`../../agents/bio-co-pi.md`），用 `define_subagent`（`EnableWriteTools: false`, `EnableMCPTools: false`, `EnableSubagentTools: false`）+ `invoke_subagent`（`Role: "Bio Co-PI"`, `Model: "Gemini Helium (XHigh)"`）拉起只读 `bio-co-pi` subagent，喂入阶段一对齐结论、蓝图初稿、`PROJECT_MAP.md`（如有）与精简环境索引；
        - Co-PI 沿用科研课题思考框架（定问题类型、双维度分离科学价值与证据边界、主动找关键盲区、判别力优先与“暂不做”/停止条件、衔接历史未决项），输出严控 **≤ 100 行**，首行 `STATUS: APPROVED` 或 `STATUS: REVISE`，列清 `BLOCKER`（必须改）、`UNREASONABLE`（不合理设计与推进改进理由）、`QUESTION`（待研究者拍板/核实项）与 `ROUND_SUMMARY`；
        - **第 1 轮即 `STATUS: APPROVED`**：立即早停，直接把 Co-PI 结论与 `QUESTION` 附进蓝图交付研究者（零额外架构师轮次）；
        - **中间 `STATUS: REVISE` 轮次（第 1～2 轮）**：把 Co-PI 意见发给 `bio-architect`，强制要求 `MODE = CO_PI_DELTA` **只吐逐条回应与局部补丁，严禁重写全文**；再把紧凑补丁通过 `send_message` 转发给同一热会话 `bio-co-pi` 核销；
        - **收敛定稿（第 2～3 轮 `APPROVED` 或满 3 轮上限）**：让 `bio-architect` 按 `MODE = CO_PI_CONSOLIDATE` 一次性把已采纳补丁合并进完整阶段二蓝图，并附紧凑的「Co-PI 异构预审结论与残留分歧（Helium XHigh）」及 `QUESTION`。
     3. **阶段二交付研究者确认（`STATUS: DEBATE [阶段二：方法细节确认]`）**：**主对话立即把经 Co-PI 预审收敛后的完整蓝图写入 `<任务目录>/01_method_draft.md` 并给出可点击链接**（覆盖：科学目的与暂不做什么、输入/输出流向表、逐步软件/自写脚本与预期核心命令骨架、关键参数决策表、并行策略与验收/停止条件、Co-PI 预审结论与残留分歧、待研究者拍板项），方便用户在编辑器中逐条核对；后续小幅微调原地更新该文件，不再重复触发 3 轮 Co-PI。
     主对话原样转达待拍板项（合适时可用 `ask_question` 或自然对话交互），等用户回应后再用 `send_message` 回传同一架构师 subagent；**若架构师跳过阶段二直接输出 `01_spec.md`，主对话禁止落盘，必须立刻打回要求补走「阶段二：方法细节确认」并输出可读方法蓝图**；严禁主对话替用户默认确认或跳过讨论；
   - **与 `/goal` 协作边界（防冲突）**：立项两段过审期间严禁因为处于 `/goal` 模式而跳过讨论或代用户拍板；只有两段过审完成、签发 `01_spec.md` 并交给 `daemon_runner.py` 后，才进入 `/goal` 无人值守执行阶段（期间严禁主动轮询或绕开 `daemon_runner.py` 手改脚本，被动等待回调与子代理摘要）；
   - **定稿后代码问题免打扰**：方案一旦在首轮讨论确定，后续因纯代码/工程问题（不改变科学问题、分组、核心阈值或输入输出契约）需要架构师时，由架构师自行拍板推进，不再拉起用户讨论（仅发 `[摘要]`）；涉及科学契约变更或真实数据异常时才交回用户；
   - 若返回 `NEED_ENV_PROBE`：跑一次 `daemon_runner.py probe-env ...`，再把结果回传给该 subagent；
   - 只有双方充分讨论确认并收到正式 `01_spec.md` 后，才落盘到 `<任务目录>/01_spec.md`（同步留一份 `00_request.md`，并清理已定稿的临时草稿 `01_method_draft.md`，确保唯一权威蓝图）。
2. **第二步交由守护脚本接管执行（含跑后对账与 1 页 `PROJECT_MAP.md` 自动维护）**：写入 `<任务目录>/01_spec.md` 后直接加 `--skip-architect` 调用 `python -u .../daemon_runner.py run`（避免重复跑立项），由脚本自动走写码 → 实际环境极小数据 `smoke_test`（`lrw` 自动上传至远端计算节点/服务器执行） → 异构审码 → 哈希锁 → 执行监控 → 结果终审（`PASS` 后自动写入含「实际执行 vs 原方案对账」与实际执行命令摘要的 `README.md`，并自动更新项目根目录唯一的 1 页 `PROJECT_MAP.md`） → 可选出图。
   - **严禁屏蔽实时输出**：启动 `daemon_runner.py` 时**禁止**套 `nohup ... > log 2>&1 &` 再用 `tail -f /dev/null` 等待（会吞掉实时进度流，让界面看起来像卡死）。直接前台运行 `python -u daemon_runner.py ...` 让后台任务窗口实时刷出进度；如确需额外留存日志文件，使用 `2>&1 | tee <log>`（或 `tail --pid="$DPID" -f <log>`），严禁监听 `/dev/null`。
3. **长任务必须按份串行闭环**：若架构师将长任务拆成 `N` 份（如 `01_<stage>/`、`02_<stage>/`…），主对话**一次只推进当前一份**（写脚本 → 实际环境极小数据 `smoke_test` → 审核 → 运行 → 验收归档）。等当前份拿到 `PASS` 并归档（自动刷新 `PROJECT_MAP.md`）后，再把实际产出摘要与 `PROJECT_MAP.md` 路径传给同一个 `bio-architect` subagent 签发下一份 `01_spec.md`；禁止提前批量写完所有阶段脚本或一次全链提交。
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

# 仅在架构师要求 NEED_ENV_PROBE 时补探环境
python -u $runner probe-env --backend lrw --workspace <工作区名> --tools codeml,mcscanx

# 已有架构师定稿的 01_spec.md 时，跳过重复立项直接跑执行闭环（提交后持续零 Token 后台监控并自动验收归档）
python -u $runner run <任务目录> --skip-architect --backend lrw --workspace <工作区名>
python -u $runner run <任务目录> --skip-architect -i --with-viz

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
