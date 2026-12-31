---
description: 主动启动生信多 Agent 守护闭环（先创建 bio-architect subagent 立项争辩，再交由 daemon_runner.py 执行写码、异构审码、监控终审与 CNS 美工出图）
---

1. 立即只读一次本插件目录下的 `agents/bio-architect.md`，用 `define_subagent` + `invoke_subagent` 创建并唤醒 `bio-architect` subagent（若项目根目录存在 `PROJECT_MAP.md` 则一并传入其路径，不要在主对话读取 `daemon_runner.py` 源码、`references/USAGE.md`、`visual-memory/*` 或其他角色 `.md`）。
2. 架构师首次设计必须**强制走完两段过审**，每轮按“目标 → 输入 → 方法细节 → 拆分 → 验收”的顺序聚焦当前阶段相关的所有问题并推进：**阶段一（`STATUS: DEBATE [阶段一：工作内容与前提确认]`）**对齐目标/前提、盲区、输入与长任务拆份；**阶段二（`STATUS: DEBATE [阶段二：方法细节确认]`）**直接输出结构化可读 Markdown 方法蓝图草稿（目的与暂不做什么、输入输出流向表、逐步软件/脚本与预期核心命令骨架、关键参数决策表、并行策略与验收/停止条件、待拍板项），**主对话立即落盘到 `<任务目录>/01_method_draft.md` 并给出链接**方便用户在编辑器逐条核对。等用户回应后再通过 `send_message` 回传同一 subagent；**若架构师跳过阶段二直接输出 `01_spec.md`，主对话禁止落盘，立即打回补走方法细节确认**（即使在 `/goal` 模式下也严禁替用户代确认或跳过两段过审；方案签发并交由 `daemon_runner.py` 后再由 `/goal` 无人值守推进）。方案确定后，若后续仅因纯代码/工程问题（不改科学契约、分组或核心阈值）需要架构师，由架构师自行决定不再打扰用户。若返回 `NEED_ENV_PROBE`，运行 `daemon_runner.py probe-env` 后把结果回传给它。
3. 架构师给出正式 `01_spec.md` 并落盘到任务目录（同时清理临时草稿 `01_method_draft.md`）后，直接运行 `python -u daemon_runner.py run <任务目录> --skip-architect --backend <local|lrw> ...`（脚本提交后持续零 Token 监控直到完成并自动验收归档，生成含「实际执行 vs 原方案对账」的 `README.md` 并自动更新项目根目录 1 页 `PROJECT_MAP.md`；需出图加 `--with-viz`），避免重复立项。**严禁套 `nohup ... > log &` 再 `tail -f /dev/null` 吞掉实时输出**（需留日志用 `tee`）。默认 `helium` 模型固定 `xhigh`（不用 `high`）。
4. 若为长任务，架构师应先合理拆成 `N` 份（`01_<stage>`、`02_<stage>`…），逐份走完「写脚本 → 实际环境极小数据 `smoke_test` → 审核 → 运行 → 归档」；上一份验收 `PASS` 后再把产出摘要回传给同一架构师签发下一份，禁止提前批量写全链脚本。
5. **严禁主对话绕过闭环亲自改码或提交**：无论遇到熔断（`ESCALATED_STATIC_REVIEW` / `EXEC_FAILED` / `AUDIT_RETRY` / `CIRCUIT_BROKEN`）还是发现作业跑慢要优化，都必须回到「架构师判断 → `daemon_runner.py resume --skip-architect`（工程师改码 → 实际环境极小数据 `smoke_test` → 异构审码 → 哈希锁 → 提交监控）」；并行阵列走 `--lrw-route array` 或 `watch-array`，禁止主对话手改 `scripts/*`、直接 `workspace_submit` 或用 5～8 分钟短定时器轮询。
6. 每个子代理沟通/交接时都向主界面发送 1～3 行 `[摘要]` 或 `[异常]`；主界面**不设任何定时查询**（取消原 1 小时 `schedule` 检查）且免轮询，**对正常 `[摘要]` 无需处理**，仅在 `[异常]` 或任务完成回执到达时介入。
7. 结果产出后可通过 `viz <任务目录> -f "..."` 或 `learn-viz` 唤醒美工 Agent；审美偏好由脚本自动写入本插件目录下的 `skills/lrw-bio-orchestrator/visual-memory/`。
8. 若错误或误拦根因来自本插件自身的硬编码或设置不合理，报告 `bio-architect` 并记入 `<任务目录>/state/plugin_feedback.md`（勿中途擅自改插件）；任务完成后再主动向用户发起交互式讨论，经确认后自我纠正并改进。
