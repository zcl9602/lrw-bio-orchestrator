---
description: 主动启动生信多 Agent 守护闭环（先创建 bio-architect subagent 立项争辩，再交由 daemon_runner.py 执行写码、异构审码、监控终审与 CNS 美工出图）
---

1. 立即只读一次本插件目录下的 `agents/bio-architect.md`，用 `define_subagent` + `invoke_subagent` 创建并唤醒 `bio-architect` subagent（不要在主对话读取 `daemon_runner.py` 源码、`references/USAGE.md`、`visual-memory/*` 或其他角色 `.md`）。
2. 架构师首次设计必须先返回 `STATUS: DEBATE` 与用户进行**多轮交互式讨论**（每轮聚焦 1～3 个核心问题，按依赖顺序从目标/前提、数据版本逐步深入到**分析流程与方法细节**——用直白语言讲清每步做什么、工具/统计模型、关键参数/阈值及替代做法差异——再到并行/线程、长任务拆分与验收边界，确认用户理解并认同方法后再定稿）；主对话原样展示，等用户回应后再通过 `send_message` 回传给同一 subagent，**禁止替用户默认拍板或跳过方法细节**。方案确定后，若后续仅因纯代码/工程问题（不改科学契约、分组或核心阈值）需要架构师，由架构师自行决定不再打扰用户。若返回 `NEED_ENV_PROBE`，运行 `daemon_runner.py probe-env` 后把结果回传给它。
3. 架构师给出正式 `01_spec.md` 并落盘到任务目录后，直接运行 `daemon_runner.py run <任务目录> --skip-architect --backend <local|lrw> ...`（**默认不要加 `--detach-after-submit`**，让脚本在后台持续零 Token 监控直到完成并自动验收归档；需出图加 `--with-viz`），避免重复立项。默认 `helium` 模型固定 `xhigh`（不用 `high`）。
4. 若为长任务，架构师应先合理拆成 `N` 份（`01_<stage>`、`02_<stage>`…），逐份走完「写脚本 → 实际环境极小数据 `smoke_test` → 审核 → 运行 → 归档」；上一份验收 `PASS` 后再把产出摘要回传给同一架构师签发下一份，禁止提前批量写全链脚本。
5. **严禁主对话绕过闭环亲自改码或提交**：无论遇到熔断（`ESCALATED_STATIC_REVIEW` / `EXEC_FAILED` / `AUDIT_RETRY` / `CIRCUIT_BROKEN`）还是发现作业跑慢要优化，都必须回到「架构师判断 → `daemon_runner.py resume --skip-architect`（工程师改码 → 实际环境极小数据 `smoke_test` → 异构审码 → 哈希锁 → 提交监控）」；并行阵列走 `--lrw-route array` 或 `watch-array`，禁止主对话手改 `scripts/*`、直接 `workspace_submit` 或用 5～8 分钟短定时器轮询。
6. 每个子代理沟通/交接时都向主界面发送 1～3 行 `[摘要]` 或 `[异常]`；主界面免短时轮询，**对正常 `[摘要]` 无需处理**，仅在 `[异常]` 时介入。纯后台脚本/HPC 任务期间最多设一次 1 小时（`3600s`）后的摘要检查（绑定提前完成取消条件），之后仅被动等待回执。
7. 结果产出后可通过 `viz <任务目录> -f "..."` 或 `learn-viz` 唤醒美工 Agent；审美偏好由脚本自动写入本插件目录下的 `skills/lrw-bio-orchestrator/visual-memory/`。
8. 若错误或误拦根因来自本插件自身的硬编码或设置不合理，报告 `bio-architect` 并记入 `<任务目录>/state/plugin_feedback.md`（勿中途擅自改插件）；任务完成后再主动向用户发起交互式讨论，经确认后自我纠正并改进。
