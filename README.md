<p align="center">
  <img src="assets/logo.svg" width="96" alt="LRW Bio Orchestrator Logo" />
</p>

# LRW Bio Orchestrator

一个给 Antigravity 用的生信分析编排插件，自带远程集群工具 [lrworkspace](https://github.com/zcl9602/lrworkspace)（支持本机、远程 SSH 计算节点以及 Slurm / PBS 调度集群）。

做这个插件的初衷很直接：让 AI 帮着写生信代码、上集群跑任务、看结果的时候，**既别变成黑盒，也别白烧额度**——先跟人把方法和参数聊清楚再写脚本，写完先拿小数据在真实环境试跑，换另一个模型审完代码再提交，跑完自动核对“实际执行的命令和原方案一不一样”，顺便帮你把整个项目的进度记在一页纸上。

## 工作流程

插件把一次分析拆成 6 个分工明确的角色（位于 `agents/`），由 `skills/lrw-bio-orchestrator/scripts/daemon_runner.py` 串联起来：

1. **先讨论再定稿 + 异构 Co-PI 红队预审（`bio-architect` + `bio-co-pi`）**
   不直接写代码。先由 `bio-architect`（`Neon High`）和你核对分析目标、数据前提、哪些暂时不做；进入阶段二写出方法蓝图初稿（`01_method_draft.md`）后、交给你审阅前，默认会先由不同底座的红队 `bio-co-pi`（`Helium XHigh`）做最多 3 轮增量预审——先定清问题类型、拆开看“科学价值”和“证据边界”，再查思考盲区、统计/对照/泄漏硬伤、判别力与更低成本先验检查、是否漏接 `PROJECT_MAP.md` 里的历史未决问题以及“暂不做”和停止条件（Co-PI 严控在 100 行以内，无硬伤第 1 轮直接早停；中间轮次架构师只给局部补丁不重写全文）。收敛后的蓝图（连同 Co-PI 的预审结论与残留分歧）落盘到 `01_method_draft.md`，写清输入输出表、每步用什么软件或脚本、关键参数为什么这么定、预期命令长什么样。等你确认后定稿为 `01_spec.md`；多阶段长任务会按阶段拆开，跑完一段验收通过再定下一段（如遇简单任务需要跳过 Co-PI，可显式传 `--no-co-pi` 或在对话中说明）。
2. **前置数据探路 + 写脚本 + 代码代表性走查确认（`bio-engineer`）**
   如果上游目录里有哪些文件、压缩包表头长什么样、基因 ID 带不带版本号还不清楚，可以先用 `recon` 让工程师（`Helium Medium`）只读摸清路径与表头写入 `state/data_recon.md`，供架构师定方案和后续写码共用（共享同一家族热缓存）。`01_spec.md` 定稿后，工程师按实验记录本风格写平铺脚本，先在目标真实环境拿极小数据跑通 `smoke_test`，再输出代码方案走查 `01b_code_walkthrough.md`（展示每步逻辑与核心代表性代码片段，末尾固定提示“等待用户审核，10 min无用户，则由架构师审核确认并开展后续工作”）：
   - 审核员纠错或你要求调整后，**已经确认并固定 SHA256 的未改动脚本不会重复展示**，只增量展示本次修改的部分；
   - 每次执行前都会等待你确认，若 10 分钟内没有人工操作，会自动转由总架构师对照 `01_spec.md` 审核确认后继续推进，长任务挂机也不会卡死。
3. **换模型审代码 + 五道可重复性硬锁（`bio-code-reviewer` + `provenance`）**
   用不同底座的模型单独读代码（默认 `Neon Medium` 省额度提速，仅在运行重修或静态审码第 3 轮起自动升 `Neon High`），不仅查语法、坐标错位、吞错和并发性能，还会核对代码逻辑有没有静默扭曲 `01_spec.md` 的生物学语义。通过后计算 `scripts/` 的 SHA256 上锁（普通任务与 `array` 作业阵列在计算节点启动前都会再次校验脚本 SHA256，阵列默认固定 `shuffle_seed=42` 并注入 `PYTHONHASHSEED=42`）；运行完成后自动记录启动时间戳防旧文件冒充、软件实测版本号、输入输出文件指纹（`state/provenance.json` + `state/results_sha256.tsv`，后续画图还会复核结果哈希防误改）以及归档数字溯源校验。
4. **后台守着跑 + 结果验收与对账（`daemon_runner.py` + `bio-result-auditor`）**
   提交任务后由 Python 守护进程在后台盯状态，**等待运行期间不消耗模型额度**，并自带同目录防双开锁、RPC 超时保护和网络抖动重试。任务结束后自动抽检产出目录、`.gz` 完整性、表格行数分布与关键交付文件，再由结果审核员核验：
   - 发现是代码问题（缺文件、空表、ID 没对上）就自动打回重修；
   - 发现是真实生物学数据异常就停下来报给架构师和你决定，不强行改参数凑结果；
   - 验收通过后生成任务 `README.md`（包含“实际执行 vs 原方案对账”和实际跑过的参数/命令摘录），同时自动更新项目根目录唯一的 1 页 `PROJECT_MAP.md`，方便随时把握整个课题的进展。
5. **（可选）绘图与审美记录（`bio-visual-designer`）**
   结果通过后可按需生成几套候选图表方案；你的配色、版式或避坑要求会记在本地 `visual-memory/` 里，后续画图直接沿用。

## 省额度与可靠性设计

- **会话内聚贴画风侧边栏面板（`LRW Bio` MCP App）**：在当前会话右侧边栏自动打开或从 `+` 菜单点开 **`LRW Bio`**（主动探测并严格隔离**仅当前会话内**的任务，绝不跨会话混展其他项目；内部操作工具全设为 `visibility: ["app"]`，零主对话上下文占用）：
  - **架构**：贴画风绘制 7 个 Agent 的协作关系，点击任意 Agent 贴画可直接切换其模型底座（`Neon` / `Helium` / `Hydrogen` / `Carbon`）与思考强度（`Low` / `Medium` / `High` / `XHigh`）；有任务在服务器计算时**「服务器」贴纸**高亮发光，点击直跳对应任务的「任务状态」；
  - **全局地图（总-分视图）**：上方以「总」展示本会话项目核心目标、总进度与 `PROJECT_MAP.md`，下方以「分」同时列出本会话全部阶段子任务；点击任一子任务可直接选择进入 **代码查看**（最终提交审核版的代表性命令与简要解释）、**任务状态**（实时运行句柄、10 分钟代码确认与无状态单轮 `Helium Low` 状态总结）或 **结果查看**（归档文字结论、图表白框预览以及一键打开 `present-html` 生成的静态 HTML 汇报文件）。
- **环境档案自动去噪**：探测远端环境时自动过滤无关 Linux 系统管理命令，喂给审码员和美工时只截取与本任务相关的工具路径。
- **热缓存复用与长间隔防冷读**：CLI 子会话在 ~55 分钟热缓存窗口且未超 6 轮时直接复用热上下文；超过窗口或轮数上限自动新开轻量会话，只带磁盘锚点文件和 `@[conversation:<id>]` 按需引用。主对话等任务超过 ~1 小时后，也建议直接看后台输出/`status`/`PROJECT_MAP.md` 查进度，推进下一阶段时新开对话用 `@旧会话` + 归档文档轻载衔接。
- **默认不限制内存与墙钟**：提交集群作业默认留空 `mem` 与 `time`（不写 `BATCH_MEM` / `BATCH_TIME`），只有你明确指定 `--mem` / `--time-limit` 或在讨论中要求时才透传。

## 环境要求

- Python `3.10+`
- Antigravity 以及可用的 `agy` CLI（可选运行 `agy server start` 后台常驻以省去每次调用的冷启动等待，不消耗模型额度）
- （可选）只有在使用 `--from-source` 从源码编译 `lrworkspace` 时才需要 Rust（`cargo`）；默认直接下载 GitHub Releases 预编译包。

## 安装步骤

### 1. 克隆仓库

```bash
git clone --recursive https://github.com/zcl9602/lrw-bio-orchestrator.git
cd lrw-bio-orchestrator
```

### 2. 安装 `lrworkspace-mcp` 和 `rw`

```bash
# 检查当前环境
python scripts/install_lrw.py --check

# 自动下载对应平台的预编译包、校验 SHA256 并安装到 ~/.local/bin
python scripts/install_lrw.py

# 如需从子模块源码自行编译
python scripts/install_lrw.py --from-source --init-submodule
```

确认 `~/.local/bin`（Windows 为 `%USERPROFILE%\.local\bin`）已在 `PATH` 中，且 `lrworkspace-mcp --version` 能正常输出版本号。

### 3. 启用为 Antigravity 插件

把本仓库放到 Antigravity 插件目录（或建立软链接，**注意不要覆盖已有目录**）：
- 全局目录：`~/.gemini/config/plugins/lrw-bio-orchestrator`（Windows：`%USERPROFILE%\.gemini\config\plugins\lrw-bio-orchestrator`）
- 或单个工作区：`<workspace>/.agents/plugins/lrw-bio-orchestrator`

> 如果你已经在全局 `mcp_config.json` 里单独配过 `lrworkspace`，启用本插件后可以停用其中一份，避免工具列表重复。

### 4. 添加你自己的远程工作区

用 `rw init` 或通过 MCP 的 `workspace_login` 配置你自己的 SSH / 集群工作区。服务器上的软件路径档案（`skills/lrw-bio-orchestrator/servers/*.md`）会在首次运行时**自动探测生成**，不需要手写，且已在 `.gitignore` 中排除（参考格式见同目录的 `cluster.md.template` 和 `local.md.template`）。

## 常用命令

```bash
runner="skills/lrw-bio-orchestrator/scripts/daemon_runner.py"

# 查看本机环境、AGY 共享服务状态与已注册的远程工作区
python -u "$runner" workspaces

# 可选起手与数据探路：零 Token 拿环境索引（init），或让工程师前置摸清未知目录与表头（recon）
python -u "$runner" init [task_dir] --backend lrw --workspace <ws_name>
python -u "$runner" recon <task_dir> --backend lrw --workspace <ws_name> --paths /share/data/raw_dir

# 已有定稿 01_spec.md 时启动闭环；确认工程师代码走查（10 min 无响应会自动转架构师代审）
python -u "$runner" run <task_dir> --skip-architect --backend lrw --workspace <ws_name>
python -u "$runner" confirm-code <task_dir> --approve

# 想随时看一眼人话版 Agent 实质结果总结（独立 Helium Low ~3k tokens，不用在主对话或 /btw 烧大上下文）
python -u "$runner" brief <task_dir> --workspace <ws_name>

# 提交 Slurm/PBS 并行作业阵列（读取 scripts/commands.txt；默认不传 --mem / --time-limit，按需显式指定）
python -u "$runner" run <task_dir> --skip-architect --backend lrw --workspace <ws_name> --lrw-route array --cpu 24 --maxcpu 192

# 接管监控一个已经提交的作业阵列
python -u "$runner" watch-array <task_dir> --workspace <ws_name> --job-id <JOB_ID> --run-dir ._lrworkspace_jobs/run.<ID> --post-action resume

# 断点续跑（接管运行中任务，或把审码意见/报错/诊断喂回工程师继续修）
python -u "$runner" resume <task_dir> --skip-architect

# 单独查看状态、取消任务，或检查/一键更新插件（日常运行每 24 小时自动无感提醒，设 LRW_BIO_NO_UPDATE_CHECK=1 可关闭）
python -u "$runner" status <task_dir> --tail 40
python -u "$runner" cancel <task_dir>
python -u "$runner" update --check
python -u "$runner" update
```

> 启动 `daemon_runner.py` 时建议直接前台执行（配合 `python -u`）以便实时看到进度输出；不要用 `> log &` 加 `tail -f /dev/null` 把输出藏起来。如想同时保存日志，用 `2>&1 | tee <log>` 即可。

## 隐私说明

仓库内不包含任何真实服务器地址、用户名、工作区 UUID、本地个人路径、SSH 密钥或环境档案。

## License

采用 MIT + NO CLAUDE License（`MITNC-1.0`，详见 [LICENSE](LICENSE)）：除 Anthropic / Claude 及其关联方与训练管线外，保留标准 MIT 的使用、修改、分发和商用权限。子模块 `lrworkspace` 同样使用 `MITNC-1.0`。
