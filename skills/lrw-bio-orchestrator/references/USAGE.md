# 双后端生信多 Agent 守护编排器速查手册

## 1. 6 个异构 Agent 角色与模型排班

| Agent 文件 (`.agent/agents/`) | 默认模型与档位 | 核心定位与协作方式 |
| :--- | :--- | :--- |
| `bio-architect.md` | `Neon (High)` | 平等学术同行，强制两段过审（工作内容与前提 → 方法细节蓝图 `01_method_draft.md` → 定稿 `01_spec.md`）；自主发起集群环境探测（`NEED_ENV_PROBE`） |
| `bio-co-pi.md` | `Helium (xhigh)` | 与 `Neon High` 架构师跨底座异构配对的红队 Co-PI：默认卡在阶段一确认后、阶段二蓝图交用户前，最多 3 轮增量互审（严控 ≤ 100 行，列清必须改/不合理/待拍板项，无硬伤立即早停） |
| `bio-engineer.md` | `Helium (xhigh)` | 规格定稿后按 `xhigh`（不用 `high`）编写直白平铺代码，先在目标实际环境跑通极小数据 `smoke_test` 再交审 |
| `bio-code-reviewer.md` | `Neon (Medium → High)` | 与 `Helium` 工程师跨底座异构审码，默认 `Medium`（仅 `attempt >= 2` 或 `rev_round >= 3` 升 `High`）；返工自动增量复审，通过后锁 SHA256 |
| `bio-result-auditor.md` | `Neon (High)` | 依据实地探针与签发脚本摘要做终审，通过后生成含“实际执行 vs 原方案对账”的 `README.md` 并更新 1 页 `PROJECT_MAP.md` |
| `bio-visual-designer.md` | `Helium (xhigh)` | CNS 顶刊可视化美工：提供 2～3 套互补方案（矢量 PDF/SVG + 300 DPI PNG + `.plot_data.tsv`），并将审美偏好持久沉淀至 `visual-memory/` |

## 2. 核心规则速览

- **调度资源默认值**：全局默认不填 `BATCH_MEM` / `BATCH_TIME`（也不传 `--mem` / `--time-limit`），内存和墙钟保持为空不限制；只有用户明确指定时才透传。
- **省额度与防冷读**：
  - 守护脚本内部按 55 分钟热缓存窗口 + 单会话 6 轮上限管理续聊，窗口内同底座跨档位复用热缓存，超窗或超轮自动切轻量新会话并附 `@[conversation:<cid>]` 按需引用。
  - 主对话等待任务超 ~1 小时后，不要唤醒已膨胀的旧对话问进度（零 Token 直接看后台输出、`status` 或 `PROJECT_MAP.md`）；继续下一阶段时新开对话并用 `@[conversation:"..."]` + `PROJECT_MAP.md` / `README.md` 轻载衔接。

## 3. 常用命令

```powershell
$runner = "$HOME\.agent\skills\lrw-bio-orchestrator\scripts\daemon_runner.py"

# 查看本机环境、AGY 共享服务状态与已注册 lrworkspace 远程工作区
python -u $runner workspaces

# 可选起手工具：零 Token 一次输出精简环境索引与 PROJECT_MAP.md（省略任务目录时纯只读不建目录）
python -u $runner init [任务目录] --backend lrw --workspace <工作区名>

# 启动任务（已有定稿 01_spec.md 加 --skip-architect；需要结果通过后出图加 --with-viz）
python -u $runner run <任务目录> --skip-architect --backend lrw --workspace <工作区名>
python -u $runner run <任务目录> -i --with-viz

# 提交 Slurm/PBS 作业阵列（默认不传 --mem / --time-limit，仅按需显式指定）
python -u $runner run <任务目录> --skip-architect --backend lrw --workspace <工作区名> --lrw-route array --cpu 24 --maxcpu 192

# 与架构师争辩（阶段二默认自动经 Helium XHigh Co-PI 最多 3 轮预审，跳过加 --no-co-pi；确需备案强推加 --force-accept-risk）
python -u $runner debate <任务目录> -m "你的反驳依据或补充实验背景" --auto-continue

# 单独查看状态、取消、附着监控已提交的作业阵列、补探环境、检查/一键更新插件
python -u $runner status <任务目录> --tail 40
python -u $runner resume <任务目录> --skip-architect
python -u $runner cancel <任务目录>
python -u $runner watch-array <任务目录> --workspace <工作区名> --job-id <JOB_ID> --run-dir ._lrworkspace_jobs/run.<ID> --post-action resume
python -u $runner probe-env --backend lrw --workspace <工作区名> --tools codeml,mcscanx
python -u $runner update --check   # 忽略 24 小时缓存立即检查更新；去掉 --check 一键安全更新（关闭自动提醒设 LRW_BIO_NO_UPDATE_CHECK=1）

# 单独唤醒 CNS 美工出图 / 更新本地审美手册
python -u $runner viz <任务目录> -f "主图用系统发育树对齐点阵图，禁用红绿，物种名斜体"
python -u $runner learn-viz -f "差异表达图禁用均值SEM柱状图，统一用雨云图并标效应量与n"
python -u $runner learn-viz -r <顶刊参考脚本或笔记路径> -t "比较基因组选择压力与共线性主图"
```
