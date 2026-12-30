<p align="center">
  <img src="assets/logo.svg" width="96" alt="LRW Bio Orchestrator Logo" />
</p>

# LRW Bio Orchestrator Plugin

将多异构 Agent 生信编排工作流（`lrw-bio-orchestrator`）与远程 SSH/Slurm/PBS 执行底座（`lrworkspace`）打包为一个可直接复用的 Antigravity 插件。

## 包含内容

- **5 个异构角色（`agents/`）**：
  - `bio-architect`（`Neon High`）：多轮交互式方案讨论/学术争辩、自主环境探测、长任务拆分、熔断诊断。
  - `bio-engineer`（`Helium xhigh`）：极简平铺脚本实现、并发多线程预算、交审前实际运行环境极小数据 `smoke_test`（保留 `state/smoke_test/` 方便复测）。
  - `bio-code-reviewer`（`Neon Medium/High`）：跨底座异构审码，检查坐标/吞错/并行/流程冗余优化与 `smoke_test` 证据。
  - `bio-result-auditor`（`Neon High`）：物理完整性探针 + 生物学合理性单轮终审与归档摘要。
  - `bio-visual-designer`（`Helium xhigh`）：多方案 CNS 顶刊风格出图与本地可演进审美手册（`visual-memory/`）。
- **零 Token 守护编排器（`skills/lrw-bio-orchestrator/scripts/daemon_runner.py` + `daemon_lib/`）**：
  - 已按职责拆分为多个 `<= 1000` 行的独立模块（`core`、`mcp_bridge`、`state`、`env_probe`、`gates`、`smoke_remote`、`agy_client`、`backends`、`viz`、`workflow_helpers`、`workflow`、`commands`），对外保持 `daemon_runner.py` 单一 CLI 入口不变。
  - 串联写码 → 实际环境 `smoke_test` → 硬规则预检 → 异构审码 → SHA256 上锁 → 提交监控 → 探针终审 → 可选出图。
  - 支持 `local` / `lrw` 双后端、会话复用增量续聊（失败自动回退新会话）、`stream-json` 终端实时输出、Slurm/PBS 作业阵列原生提交（`--lrw-route array`）与附着监控（`watch-array`）。
- **`lrworkspace`（Git submodule + MCP 配置）**：
  - 通过 `.gitmodules` 关联公开仓库 [lrworkspace](https://github.com/zcl9602/lrworkspace)（不把平台相关大体积二进制直接塞进仓库）。
  - 提供跨平台安装脚本 `scripts/install_lrw.py` 与 `mcp_config.json`（服务名 `lrw-bio-orchestrator_lrworkspace`，避免与用户已有全局 `lrworkspace` 冲突）。
- **隐私审计脚本（`scripts/check_privacy.py`）**：提交/发版前一键扫描个人路径、用户名、邮箱、IP、私钥与真实服务器档案。

## 前置依赖

- Python `3.10+`
- Antigravity（以及可调用的 `agy` CLI，用于 `daemon_runner.py` 拉起独立角色进程）
- （可选）仅当需要 `--from-source` 自行编译 `lrworkspace` 时才需要 Rust Toolchain（`cargo`）；默认直接下载 GitHub Releases 预编译包，无需 Rust。

## 快速安装

### 1. 获取仓库（含 `lrworkspace` 子模块）

```bash
git clone --recursive https://github.com/zcl9602/lrw-bio-orchestrator.git
cd lrw-bio-orchestrator
```

### 2. 安装 `lrworkspace-mcp` 与 `rw` CLI

```bash
# 仅检查当前环境
python scripts/install_lrw.py --check

# 自动安装（默认从 GitHub Releases 下载对应平台预编译包并校验 SHA256，安装到 ~/.local/bin）
python scripts/install_lrw.py

# 若需自行从 lrworkspace/ 子模块源码编译
python scripts/install_lrw.py --from-source --init-submodule
```

确保 `~/.local/bin`（Windows 为 `%USERPROFILE%\.local\bin`）在你的 `PATH` 中，并确认 `lrworkspace-mcp --version` 正常输出。

### 3. 安装为 Antigravity 插件

将本仓库目录（或软链接，**不要覆盖已有目录**）放到：
- 全局插件目录：`~/.gemini/config/plugins/lrw-bio-orchestrator`（Windows：`%USERPROFILE%\.gemini\config\plugins\lrw-bio-orchestrator`）
- 或工作区插件目录：`<workspace>/.agents/plugins/lrw-bio-orchestrator`

> **提示**：如果你已在全局 `mcp_config.json` 中单独配置了 `lrworkspace` MCP，启用本插件后可按需停用其中一个，避免同时挂载两份相同的 `lrworkspace` 工具列表。

### 4. 配置你自己的远程工作区（不会进入 Git）

使用 `rw init` 或通过 MCP `workspace_login` 注册你自己的 SSH/HPC 工作区。`skills/lrw-bio-orchestrator/servers/*.md` 环境档案由守护脚本首次运行时**自动探测生成**，并已在 `.gitignore` 中排除；参考模板见 `skills/lrw-bio-orchestrator/servers/cluster.md.template` 与 `local.md.template`。

## 常用命令

```bash
runner="skills/lrw-bio-orchestrator/scripts/daemon_runner.py"

# 检查本地与远程工作区
python "$runner" workspaces

# 已有 01_spec.md 时交由守护闭环执行（默认持续零 Token 监控直至验收归档；仅手动关终端时才加 --detach-after-submit）
python "$runner" run <task_dir> --skip-architect --backend lrw --workspace <ws_name>

# 原生提交 workspace_submit 并行作业阵列
python "$runner" run <task_dir> --skip-architect --backend lrw --workspace <ws_name> --lrw-route array --cpu 24 --mem 140G --maxcpu 192

# 附着监控已提交的 Slurm/PBS 作业阵列
python "$runner" watch-array <task_dir> --workspace <ws_name> --job-id <JOB_ID> --run-dir ._lrworkspace_jobs/run.<ID> --post-action resume

# 断点续跑（自动把 03_escalation.md / 审码意见 / 错误日志喂回工程师）
python "$runner" resume <task_dir> --skip-architect
```

## 隐私与安全说明

- 本仓库不包含任何真实服务器主机名、用户名、工作区 UUID、本地个人路径、SSH 密钥、API Token 或 `servers/*.md` 环境档案。
- 提交任何改动前请先运行：

```bash
python scripts/check_privacy.py
```

## License

MIT + NO CLAUDE License (`MITNC-1.0` / `LicenseRef-MITNC-1.0`) — 对除 Anthropic / Claude 及其关联方与爬虫/训练管线外的所有人保留标准 MIT 使用、修改、分发与商用权限（见 [LICENSE](LICENSE)）。子模块 `lrworkspace` 同样采用 `MITNC-1.0` 许可证。
