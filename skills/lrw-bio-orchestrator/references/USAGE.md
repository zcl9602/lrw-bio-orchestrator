# 双后端生信 5 异构 Agent 守护编排器速查手册（v3：含学术争辩与自演进 CNS 美工）

## 1. 5 个异构 Agent 模型排班（无 Argon、日常零 Carbon 消耗）

| Agent 文件 (`agents/`) | 默认模型与档位 | 核心定位与异构原因 |
| :--- | :--- | :--- |
| `bio-architect.md` | `Neon (High)` | 平等学术同行（Co-PI 视角），对不合理前提与你多轮讨论甚至争辩（`debate`）；自主发起集群环境探测（`NEED_ENV_PROBE`） |
| `bio-engineer.md` | `Helium (xhigh)` | 规格定死后按 `xhigh`（不用 `high`）编写平铺分析代码（终轮死锁才升 `Neon High`），彻底避免 `Carbon` 慢且浪费额度 |
| `bio-code-reviewer.md` | `Neon (Medium -> High)` | 与 `Helium` 工程师**跨底座异构审码**，消除同模型对 0/1-based 坐标、合并乱序、子集归一化泄漏等生信同源盲区 |
| `bio-result-auditor.md` | `Neon (High)` | 单轮直喂终审物理完整性与生物学合理性（每个任务仅调用 1 次，顺带输出归档摘要） |
| `bio-visual-designer.md` | `Helium (ExHigh)` | 生物背景极强的 CNS 顶刊美工：每次提供 2~3 套互补图表（矢量 PDF/SVG + 300DPI PNG + `.plot_data.tsv`），并将审美理解与你的偏好永久归档在本地 `visual-memory/` |

## 2. 常用命令

```powershell
# 查看环境与已注册 lrworkspace 远程工作区
python "<plugin_dir>/skills/lrw-bio-orchestrator/scripts/daemon_runner.py" workspaces

# 启动任务（加 --with-viz 在结果验收 PASS 后自动唤醒 CNS 美工出多套候选图；加 -i 可交互选路由并当场与架构师争辩）
python "<plugin_dir>/skills/lrw-bio-orchestrator/scripts/daemon_runner.py" run <任务目录> -i --with-viz
python "<plugin_dir>/skills/lrw-bio-orchestrator/scripts/daemon_runner.py" run <任务目录> --backend lrw --workspace <工作区名> --detach-after-submit

# 与架构师讨论或争辩（若架构师认为你的辩解仍违背统计/演化硬逻辑会继续据理争辩；确需强推可加 --force-accept-risk 备案后立项）
python "<plugin_dir>/skills/lrw-bio-orchestrator/scripts/daemon_runner.py" debate <任务目录> -m "你的反驳依据或补充实验背景" --auto-continue

# 查状态与断点续跑
python "<plugin_dir>/skills/lrw-bio-orchestrator/scripts/daemon_runner.py" status <任务目录> --tail 40
python "<plugin_dir>/skills/lrw-bio-orchestrator/scripts/daemon_runner.py" resume <任务目录> --with-viz

# 对已有结果唤醒 CNS 美工做多方案可视化（远端绘图自动下载回本地 <任务目录>/figures/），同时用 -f 永久更新本地审美手册
python "<plugin_dir>/skills/lrw-bio-orchestrator/scripts/daemon_runner.py" viz <任务目录> -f "主图用系统发育树对齐点阵图，禁用红绿，物种名斜体"

# 平时喂给美工 CNS 顶刊绘图脚本/拆解笔记或你的个人审美偏好，训练更新本地 visual-memory/cns_style_playbook.md
python "<plugin_dir>/skills/lrw-bio-orchestrator/scripts/daemon_runner.py" learn-viz -f "所有差异表达图禁用均值SEM柱状图，统一用雨云图并标出效应量与样本量n"
python "<plugin_dir>/skills/lrw-bio-orchestrator/scripts/daemon_runner.py" learn-viz -r <顶刊参考脚本或笔记路径> -t "比较基因组选择压力与共线性主图"
```
