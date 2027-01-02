#!/usr/bin/env python3
"""
适配 lrworkspace (MCP / CLI) 与本地双后端的生信多 Agent 零 Token 守护编排脚本。

核心特性：
1. 双后端支持：显式切换或自动识别 --backend {auto,local,lrw}。
   - lrw 模式：常驻驱动单个 lrworkspace-mcp stdio 子进程（全程零 Token，单次 workspace_login 密码弹窗跨轮次复用，
     支持 auto / ssh 两跳计算节点 / submit Slurm&PBS&Torque 调度提交 / direct 单机模式）。
   - local 模式：Windows / Linux / macOS 原生后台独立进程组执行（支持 run.py / run.ps1 / run.sh），纯 Python 体检探针。
2. 状态持久化与随时查看：所有阶段、PID / task_id / job_id 实时落盘到 state/job_watch.json。
   - 支持 `workspaces` 查看本机与 lrworkspace 注册工作区就绪状态；
   - 支持 `status [task_dir]` 或 `status --all` 随时非阻塞查看任务进度、节点、故障分类签名与日志尾部；
   - 提交后始终保持零 Token 后台持续轮询直至结束并自动验收归档（进程异常中断后可用 `resume <task_dir>` 接管活动任务）；
   - 支持 `cancel <task_dir>` 终止正在排队的调度作业或后台进程。
3. 省额度与高可靠防偷懒闭环：
   - 守护进程独立管理远程 MCP 会话；无头 CLI 子会话注入禁调 `workspace_*` 硬约束、自动剥离无关系统命令与 subagent 摘要段，并内置缓存窗口与最大轮数防膨胀切换；
   - 实际运行环境极小数据 `smoke_test` 验证通过后，由跨底座异构代码审核员结合上下文统一审查规范与性能；
   - 审核前后联合 SHA256 哈希锁死 scripts/（远端启动前二次校验 sha256sum）；
   - 报错日志刷屏折叠去噪 + 多样本输出分布统计探针 + 结果审核与归档单轮二合一。
"""

from __future__ import annotations

from pathlib import Path
import argparse
import os
import sys
from typing import Any

# 确保从任意工作目录直接运行脚本时都能导入同级 daemon_lib/
_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from daemon_lib.commands import (
    cmd_cancel,
    cmd_co_pi,
    cmd_debate,
    cmd_init,
    cmd_status,
    cmd_watch_array,
    cmd_workspaces,
)
from daemon_lib.core import (
    DEFAULT_CODE_CONFIRM_TIMEOUT_SEC,
    DEFAULT_MAX_CO_PI_ROUNDS,
    DEFAULT_MAX_EXEC_RETRIES,
    DEFAULT_MAX_STATIC_REVIEWS,
    MODEL_ARCHITECT,
    MODEL_CO_PI,
    MODEL_CODE_REVIEWER,
    MODEL_ENGINEER_BASE,
    MODEL_RESULT_AUDITOR,
    MODEL_VISUAL_DESIGNER,
    configure_stdio_utf8,
    resolve_dir_default,
)
from daemon_lib.env_probe import auto_probe_local_environment, auto_probe_lrw_environment
from daemon_lib.mcp_bridge import LrwMcpBridge
from daemon_lib.recon_brief import cmd_brief, cmd_recon
from daemon_lib.state import resolve_server_doc_path
from daemon_lib.updater import cmd_update, maybe_notify_plugin_update
from daemon_lib.viz import cmd_learn_viz, run_visual_designer_workflow
from daemon_lib.walkthrough import cmd_confirm_code
from daemon_lib.workflow import execute_workflow


def add_common_flags(p: argparse.ArgumentParser, suppress_defaults: bool = False) -> None:
    def _d(val: Any) -> Any:
        return argparse.SUPPRESS if suppress_defaults else val

    p.add_argument("--mcp-bin", default=_d(None), help="显式指定 lrworkspace-mcp 可执行文件路径")
    p.add_argument("--agy-bin", default=_d(os.environ.get("AGY_BIN", "agy")), help="显式指定 agy CLI 命令 (默认 agy)")
    p.add_argument("--agy-mode", choices=["stdin", "arg"], default=_d("stdin"), help="提示词传递方式 (默认 stdin 防命令行超长)")
    p.add_argument("--prompts-dir", default=_d(None), help="Agent 定义目录 (默认自动定位 .agent/agents)")
    p.add_argument("--servers-dir", default=_d(None), help="环境档案目录 (默认自动定位 servers/)")
    p.add_argument("--architect-model", default=_d(MODEL_ARCHITECT), help=f"架构师模型 (默认 {MODEL_ARCHITECT})")
    p.add_argument("--co-pi-model", default=_d(MODEL_CO_PI), help=f"阶段二异构 Co-PI 红队审稿模型 (默认 {MODEL_CO_PI}，固定 xhigh)")
    p.add_argument("--engineer-model", default=_d(MODEL_ENGINEER_BASE), help=f"生信工程师模型 (默认 {MODEL_ENGINEER_BASE}，固定 xhigh)")
    p.add_argument("--reviewer-model", default=_d(MODEL_CODE_REVIEWER), help=f"代码审核员模型 (默认 {MODEL_CODE_REVIEWER}，与工程师跨底座异构)")
    p.add_argument("--auditor-model", default=_d(MODEL_RESULT_AUDITOR), help=f"结果审核员模型 (默认 {MODEL_RESULT_AUDITOR})")
    p.add_argument("--viz-model", default=_d(MODEL_VISUAL_DESIGNER), help=f"CNS 美工模型 (默认 {MODEL_VISUAL_DESIGNER} ExHigh)")
    p.add_argument("--conversation-id", default=_d(None), help="可选：显式指定归属会话 ID（默认自动读取 ANTIGRAVITY_ROOT_CONVERSATION_ID）")
    p.add_argument("--allow-carbon-rescue", action="store_true", default=_d(False), help="允许在最后一轮死锁时启用一次 Carbon High 特种救援（默认关闭以省额度与提速）")


def add_execution_override_flags(p: argparse.ArgumentParser) -> None:
    p.add_argument("-i", "--interactive", action="store_true", help="启动前弹出交互式菜单显式选择本地/远程工作区与路由")
    p.add_argument("--backend", choices=["auto", "local", "lrw"], default="auto", help="显式指定执行后端: local(本机) 或 lrw(远程 lrworkspace)")
    p.add_argument("--workspace", default=None, help="lrw 模式下显式指定工作区名称或 UUID (如 research)")
    p.add_argument("--server-doc", default=None, help="显式指定 servers/ 下的环境文档名或路径 (如 local 或 hpc_lrw)")
    p.add_argument("--work-subdir", default=None, help="远端 work 根下的相对工作目录，或本地子目录")
    p.add_argument(
        "--lrw-route",
        choices=["auto", "ssh", "submit", "direct", "array"],
        default="auto",
        help="显式指定远程执行路径: auto(默认探测计算节点/回退队列), ssh(强制两跳计算节点), submit(强制提交Slurm/PBS), direct(单服务器), array(workspace_submit并行命令阵列)",
    )
    p.add_argument("--compute-node", default=None, help="lrw 两跳 SSH 模式下显式指定计算节点主机名")
    p.add_argument("--cpu", type=int, default=None, help="显式指定调度提交每任务 CPU 核数 (自动启用 batch 提交)")
    p.add_argument("--mem", default=None, help="可选：默认留空不限制内存，仅当用户显式指定时传入 (如 32G)")
    p.add_argument("--time-limit", default=None, help="可选：默认留空不限制墙钟，仅当用户显式指定时传入 (如 12:00:00)")
    p.add_argument("--partition", default=None, help="显式指定 Slurm 分区")
    p.add_argument("--queue", default=None, help="显式指定 PBS/Torque 队列")
    p.add_argument("--maxcpu", type=int, default=None, help="array 模式下限制总并发 CPU 上限")
    p.add_argument("--maxnum", type=int, default=None, help="array 模式下限制最大并发任务数")
    p.add_argument("--nodes", type=int, default=None, help="调度提交单任务节点数")
    p.add_argument("--ntasks", type=int, default=None, help="调度提交单任务 ntasks")
    p.add_argument("--outdir", default=None, help="workspace_submit 远端相对输出父目录 (默认 ._lrworkspace_jobs)")
    p.add_argument("--commands-file", default=None, help="array 模式下位于 scripts/ 内的命令清单文件名 (默认 commands.txt)")
    p.add_argument("--pbs-flavor", choices=["pbs-pro", "torque"], default=None, help="显式指定 PBS 方言 (pbs-pro 或 torque)")
    p.add_argument("--jobname", default=None, help="显式指定调度作业名（默认从任务目录名派生，Slurm<=48/PBS<=15 字符且字母开头）")
    p.add_argument("--project-map", default=None, help="显式指定项目级 1 页全局地图 PROJECT_MAP.md 路径（默认自动定位项目根目录）")
    p.add_argument("--refresh-env", action="store_true", help="强制重新自动探测并更新目标服务器/本地环境档案")
    p.add_argument("--with-viz", action="store_true", help="结果审核 PASS 后自动唤醒 CNS 美工 Agent 生成多方案图表并沉淀审美记录")
    p.add_argument("--dry-run", action="store_true", help="仅走完立项->写码->smoke_test->异构代码审核->哈希上锁，不实际启动运行")
    p.add_argument("--skip-architect", action="store_true", help="已有手写 01_spec.md 时直接跳过架构师立项")
    p.add_argument("--no-co-pi", action="store_true", help="跳过阶段二方法蓝图的 Co-PI 异构红队预审（默认开启）")
    p.add_argument("--max-co-pi-rounds", type=int, default=DEFAULT_MAX_CO_PI_ROUNDS, help=f"阶段二方法蓝图 Architect↔Co-PI 最大互审轮数 (默认 {DEFAULT_MAX_CO_PI_ROUNDS}，无硬伤立即早停)")
    p.add_argument("--pause-on-walkthrough", action="store_true", help="工程师产出代码走查 01b_code_walkthrough.md 后暂停退出，供主对话展示并配合 10 分钟计时器确认")
    p.add_argument("--confirm-timeout", type=float, default=DEFAULT_CODE_CONFIRM_TIMEOUT_SEC, help=f"工程师代码方案等待用户审核超时秒数 (默认 {DEFAULT_CODE_CONFIRM_TIMEOUT_SEC}s 即 10 min，无响应自动由架构师审核确认)")
    p.add_argument("--poll-interval", type=int, default=None, help="状态轮询间隔秒数 (默认本地 10s，远程 60s)")
    p.add_argument("--max-exec-retries", type=int, default=DEFAULT_MAX_EXEC_RETRIES, help="最大运行/结果打回重试轮数 (默认 3)")
    p.add_argument("--max-static-reviews", type=int, default=DEFAULT_MAX_STATIC_REVIEWS, help="单轮提交前最大静态审核打回次数 (默认 4)")


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="生信多 Agent 零 Token 守护编排器（适配本地 local 与远程 lrworkspace-mcp）",
    )
    add_common_flags(parser)
    sub = parser.add_subparsers(dest="subcmd")

    p_ws = sub.add_parser("workspaces", help="列出本机执行环境与所有已注册 lrworkspace 远程工作区状态")
    add_common_flags(p_ws, suppress_defaults=True)

    p_init = sub.add_parser("init", help="可选零 Token 起手工具：按需建目录、就绪探测并输出精简环境索引与 PROJECT_MAP.md 摘要")
    add_common_flags(p_init, suppress_defaults=True)
    p_init.add_argument("task_dir", nargs="?", default=None, help="可选：任务目录路径（省略时纯只读输出环境与项目地图，不新建目录）")
    p_init.add_argument("--backend", choices=["auto", "local", "lrw"], default="auto", help="目标后端: local / lrw / auto")
    p_init.add_argument("--workspace", default=None, help="lrw 模式下工作区名称或 UUID")
    p_init.add_argument("--server-doc", default=None, help="可选：显式指定环境档案名")
    p_init.add_argument("--project-dir", default=None, help="未传 task_dir 时用于定位 PROJECT_MAP.md 的项目目录")
    p_init.add_argument("--project-map", default=None, help="显式指定 PROJECT_MAP.md 路径")
    p_init.add_argument("--refresh-env", action="store_true", help="强制重新探测并更新环境档案")
    p_init.add_argument("--no-login", action="store_true", help="缺少认证会话时不弹出登录框")

    p_run = sub.add_parser("run", help="启动任务闭环（支持显式指定 --backend local|lrw 及路由/资源选项）")
    add_common_flags(p_run, suppress_defaults=True)
    p_run.add_argument("task_dir", help="任务目录路径（内含 00_request.md 或手写 01_spec.md）")
    add_execution_override_flags(p_run)

    p_res = sub.add_parser("resume", help="从 state/job_watch.json 断点续跑（接管已提交任务监控、探针验收或重修）")
    add_common_flags(p_res, suppress_defaults=True)
    p_res.add_argument("task_dir", help="任务目录路径")
    add_execution_override_flags(p_res)

    p_st = sub.add_parser("status", help="查看单个任务实时状态与日志尾部，或汇总扫描全部任务")
    add_common_flags(p_st, suppress_defaults=True)
    p_st.add_argument("task_dir", nargs="?", default=None, help="单个任务目录路径（省略则汇总扫描 --tasks-root）")
    p_st.add_argument("--all", action="store_true", help="汇总列出 --tasks-root 下所有任务状态")
    p_st.add_argument("--tasks-root", default="./tasks", help="批量扫描时的任务父目录 (默认 ./tasks)")
    p_st.add_argument("--tail", type=int, default=30, help="查看单任务时截取最新日志行数 (默认 30)")
    p_st.add_argument("--no-login", action="store_true", help="缺少密码会话时不弹出登录框，仅显示本地最后观测状态")
    p_st.add_argument("--json", action="store_true", help="以 JSON 格式输出状态")

    p_can = sub.add_parser("cancel", help="终止本地后台进程组或取消远程 Slurm/PBS 排队作业（含作业阵列）")
    add_common_flags(p_can, suppress_defaults=True)
    p_can.add_argument("task_dir", help="任务目录路径")

    p_wa = sub.add_parser("watch-array", help="附着监控已通过 workspace_submit 提交的 Slurm/PBS 作业阵列（零额度守护直至完成并可选续跑/终审）")
    add_common_flags(p_wa, suppress_defaults=True)
    p_wa.add_argument("task_dir", help="任务目录路径（将记录阵列句柄与完成状态至 state/job_watch.json）")
    p_wa.add_argument("--job-id", required=True, help="workspace_submit 返回的 Slurm/PBS 作业 ID")
    p_wa.add_argument("--run-dir", default=None, help="可选：workspace_submit 返回的 run_relative（如 ._lrworkspace_jobs/run.xxx）")
    p_wa.add_argument("--array-tasks", type=int, default=None, help="可选：阵列任务总数（仅作状态展示）")
    p_wa.add_argument("--array-parallel", type=int, default=None, help="可选：阵列并发度（仅作状态展示）")
    p_wa.add_argument("--cpu-per-task", type=int, default=None, help="可选：单任务 CPU 核数（仅作状态展示）")
    p_wa.add_argument("--scheduler", default=None, help="可选：调度器名称如 slurm/pbs（仅作状态展示）")
    p_wa.add_argument(
        "--post-action",
        choices=["none", "audit", "resume"],
        default="none",
        help="阵列成功结束后的动作: none(默认仅记状态退出), audit(只读探针并终审), resume(校验哈希锁后自动续跑主流程)",
    )
    add_execution_override_flags(p_wa)

    p_pe = sub.add_parser("probe-env", help="自动上机探测并更新 servers/*.md 集群/本地环境档案（日常 run 时也会自动触发）")
    add_common_flags(p_pe, suppress_defaults=True)
    p_pe.add_argument("--backend", choices=["local", "lrw"], default="lrw", help="探测目标: lrw 或 local")
    p_pe.add_argument("--workspace", default=None, help="远程 lrworkspace 工作区名称或 UUID")
    p_pe.add_argument("--tools", default="", help="额外重点探测的软件名（逗号分隔，如 codeml,mcscanx）")
    p_pe.add_argument("--paths", default="", help="额外重点探测的数据目录路径（逗号分隔）")

    p_cp = sub.add_parser("co-pi", help="对阶段二 01_method_draft.md 独立执行最多 3 轮异构 Co-PI 红队互审并原地更新蓝图（零主对话传话筒开销）")
    add_common_flags(p_cp, suppress_defaults=True)
    p_cp.add_argument("task_dir", help="包含 01_method_draft.md 的任务目录路径")
    add_execution_override_flags(p_cp)

    p_rc = sub.add_parser("recon", help="委托生信工程师（Helium Medium）前置只读探查未知目录、原样表头与 ID 编码特征并写入 state/data_recon.md")
    add_common_flags(p_rc, suppress_defaults=True)
    p_rc.add_argument("task_dir", help="任务目录路径（将生成 state/data_recon.md 供架构师与工程师共享）")
    p_rc.add_argument("--backend", choices=["auto", "local", "lrw"], default="auto", help="探测目标: local / lrw / auto")
    p_rc.add_argument("--workspace", default=None, help="远程 lrworkspace 工作区名称或 UUID")
    p_rc.add_argument("--paths", default="", help="需探查的目录或文件路径（逗号分隔；留空自动从 00_request.md 提取）")
    p_rc.add_argument("-q", "--question", default="", help="需工程师重点核实的字段/样本/ID问题")

    p_cc = sub.add_parser("confirm-code", help="确认工程师代码走查 01b_code_walkthrough.md、提出修改要求或满 10 分钟触发架构师代审")
    add_common_flags(p_cc, suppress_defaults=True)
    p_cc.add_argument("task_dir", help="处于 WAITING_CODE_CONFIRM 状态的任务目录路径")
    p_cc.add_argument("--approve", action="store_true", help="确认通过当前代码方案并锁定对应脚本 SHA256")
    p_cc.add_argument("-m", "--message", default="", help="对代码方案的修改意见（打回工程师按增量调整）")
    p_cc.add_argument("--architect-auto", action="store_true", help="满 10 分钟无用户响应时触发架构师自动对照 01_spec.md 审核确认")
    p_cc.add_argument("--resume", action="store_true", help="记录确认结果后立即自动续跑审码与执行闭环")
    add_execution_override_flags(p_cc)

    p_br = sub.add_parser("brief", help="使用独立轻量 Helium Low (~3k tokens) 总结当前已产出的实质分析结果与发现（替代高消耗 /btw）")
    add_common_flags(p_br, suppress_defaults=True)
    p_br.add_argument("task_dir", help="任务目录路径")
    p_br.add_argument("--workspace", default=None, help="可选：远程 lrworkspace 工作区名称或 UUID")
    p_br.add_argument("-q", "--question", default="", help="可选：希望重点总结的问题或指标")
    p_br.add_argument("--brief-model", default="helium", help="总结模型（默认 helium low 档位）")
    p_br.add_argument("--no-login", action="store_true", help="缺少密码会话时不弹窗登录，仅基于本地已归档/探针总结")

    p_deb = sub.add_parser("debate", help="回应或反驳架构师的立项质疑，支持多轮学术争辩直至达成共识或签署风险放行")
    add_common_flags(p_deb, suppress_defaults=True)
    p_deb.add_argument("task_dir", help="处于 DEBATING / NEED_HUMAN 状态的任务目录")
    p_deb.add_argument("-m", "--message", required=True, help="你的学术反驳、解释或补充信息")
    p_deb.add_argument("--force-accept-risk", action="store_true", help="明确知晓架构师指出的缺陷，要求在 01_spec.md 备案异议后强制立项")
    p_deb.add_argument("--auto-continue", action="store_true", help="达成共识生成 01_spec.md 后立即自动继续后续写码执行流程")
    add_execution_override_flags(p_deb)

    p_viz = sub.add_parser("viz", help="对已完成任务唤醒 CNS 美工 Agent 生成 2~3 套顶刊候选展示方案，并将审美理解归档本地")
    add_common_flags(p_viz, suppress_defaults=True)
    p_viz.add_argument("task_dir", help="已完成结果产出的任务目录")
    p_viz.add_argument("-f", "--feedback", default="", help="你的审美要求或改图指令（不仅用于本次重绘，还会永久更新进本地审美手册）")

    p_lv = sub.add_parser("learn-viz", help="喂入 CNS 顶刊参考文章/脚本或你的审美偏好，让美工 Agent 学习并永久更新本地审美知识库")
    add_common_flags(p_lv, suppress_defaults=True)
    p_lv.add_argument("-f", "--feedback", default="", help="希望美工永久记住的配色、版式、图形偏好或禁忌规则")
    p_lv.add_argument("-r", "--ref-file", default=None, help="供拆解学习的 CNS 顶刊参考笔记、绘图代码或文件路径")
    p_lv.add_argument("-t", "--topic", default="", help="本次学习的图表主题或数据类型说明")

    p_upd = sub.add_parser("update", help="检查 GitHub 最新版本并安全快进更新插件（自动提醒默认每 24 小时检查一次）")
    add_common_flags(p_upd, suppress_defaults=True)
    p_upd.add_argument("--check", action="store_true", help="忽略 24 小时缓存，仅联网检查是否有新版本，不修改本地文件")

    return parser


def main() -> None:
    configure_stdio_utf8()
    # 兼容旧习惯 `python daemon_runner.py tasks/xxx`（未写子命令且首参是目录时自动视为 run）
    argv = sys.argv[1:]
    known_subcmds = {
        "workspaces", "init", "run", "resume", "status", "cancel", "watch-array",
        "probe-env", "co-pi", "recon", "confirm-code", "brief", "debate", "viz", "learn-viz", "update",
        "-h", "--help",
    }
    if argv and argv[0] not in known_subcmds and not argv[0].startswith("-") and Path(argv[0]).exists():
        argv = ["run", *argv]

    parser = build_arg_parser()
    args = parser.parse_args(argv)
    if not args.subcmd:
        parser.print_help()
        sys.exit(0)

    maybe_notify_plugin_update(args.subcmd, args)

    if args.subcmd == "workspaces":
        cmd_workspaces(args)
    elif args.subcmd == "init":
        cmd_init(args)
    elif args.subcmd == "run":
        execute_workflow(Path(args.task_dir), args, is_resume=False)
    elif args.subcmd == "resume":
        execute_workflow(Path(args.task_dir), args, is_resume=True)
    elif args.subcmd == "status":
        cmd_status(args)
    elif args.subcmd == "cancel":
        cmd_cancel(args)
    elif args.subcmd == "watch-array":
        cmd_watch_array(args)
    elif args.subcmd == "probe-env":
        sdir = resolve_dir_default(args.servers_dir, "servers")
        etools = [t.strip() for t in args.tools.split(",") if t.strip()]
        epaths = [p.strip() for p in args.paths.split(",") if p.strip()]
        if args.backend == "local":
            auto_probe_local_environment(sdir / "local.md", extra_tools=etools, extra_paths=epaths)
        else:
            with LrwMcpBridge(args.mcp_bin) as bridge:
                ws_target = args.workspace
                if not ws_target:
                    items = bridge.list_workspaces_detailed()
                    if not items:
                        raise RuntimeError("尚未注册任何 lrworkspace 远程工作区")
                    if len(items) > 1:
                        avail = ", ".join(str(w.get("name") or w.get("workspace_id")) for w in items)
                        raise RuntimeError(f"检测到多个远程工作区，请通过 --workspace 显式指定: {avail}")
                    ws_target = str(items[0].get("name") or items[0].get("workspace_id"))
                winfo = bridge.ensure_workspace_ready(ws_target, allow_login_popup=True)
                doc_p = resolve_server_doc_path(sdir, str(winfo.get("name") or ws_target), "lrw")
                auto_probe_lrw_environment(bridge, winfo, doc_p, extra_tools=etools, extra_paths=epaths)
    elif args.subcmd == "co-pi":
        cmd_co_pi(args)
    elif args.subcmd == "recon":
        cmd_recon(args)
    elif args.subcmd == "confirm-code":
        cmd_confirm_code(args)
    elif args.subcmd == "brief":
        cmd_brief(args)
    elif args.subcmd == "debate":
        cmd_debate(args)
    elif args.subcmd == "viz":
        run_visual_designer_workflow(task_dir=Path(args.task_dir), args=args)
    elif args.subcmd == "learn-viz":
        cmd_learn_viz(args)
    elif args.subcmd == "update":
        cmd_update(args)


if __name__ == "__main__":
    main()
