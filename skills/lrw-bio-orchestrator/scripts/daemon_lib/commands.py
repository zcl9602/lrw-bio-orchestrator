"""CLI 子命令：debate、status、workspaces、cancel、watch-array。"""

from __future__ import annotations

import json
import platform
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .agent_config import build_agent_roster_snapshot
from .agy_client import read_first_status_line, run_agy_agent
from .backends import query_local_job_once, query_lrw_job_once
from .co_pi import is_stage2_method_draft, run_co_pi_blueprint_review
from .core import (
    AGY_EXHIGH_FLAG,
    DEFAULT_MAX_CO_PI_ROUNDS,
    DEFAULT_POLL_LRW_SEC,
    MODEL_ARCHITECT,
    MODEL_CO_PI,
    _is_helium_model,
    discover_lrw_mcp_binary,
    find_real_bash,
    now_iso,
    read_text_utf8,
    resolve_agy_model_and_effort,
    resolve_dir_default,
    resolve_role_prompt_file,
    split_cli_command,
    write_text_utf8_lf,
)
from .env_probe import (
    auto_probe_local_environment,
    auto_probe_lrw_environment,
    build_architect_env_index,
    harvest_engineer_env_updates,
    parse_need_env_probe,
    server_doc_needs_bootstrap,
)
from .mcp_bridge import LrwMcpBridge
from .project_map import (
    cleanup_method_draft_file,
    load_project_map_excerpt,
    resolve_project_map_path,
    sync_method_draft_file,
    update_project_map_on_start,
)
from .recon_brief import load_data_recon_block
from .state import (
    _normalize_commands_relpath,
    calc_scripts_sha256,
    load_watch_state,
    parse_spec_header,
    print_plugin_feedback_reminder,
    record_plugin_feedback_if_flagged,
    register_task_for_panel,
    resolve_server_doc_path,
    save_watch_state,
    terminate_local_pid,
)
from .viz import run_visual_designer_workflow
from .workflow import execute_workflow
from .workflow_helpers import harvest_and_audit, poll_active_job_loop

if TYPE_CHECKING:
    import argparse


def cmd_debate(args: argparse.Namespace) -> None:
    """与总架构师围绕 00_request.md / 01_debate.md 进行多轮平等学术讨论与争辩"""
    task_dir = Path(args.task_dir).resolve()
    prompts_dir = resolve_dir_default(args.prompts_dir, "prompts")
    servers_dir = resolve_dir_default(args.servers_dir, "servers")
    debate_file = task_dir / "01_debate.md"
    spec_file = task_dir / "01_spec.md"
    req_file = task_dir / "00_request.md"
    watch = load_watch_state(task_dir)

    if not req_file.is_file():
        raise RuntimeError(f"缺少 00_request.md: {req_file}")

    prev = debate_file.read_text(encoding="utf-8-sig") if debate_file.is_file() else "# 架构师立项质疑与学术争辩记录\n"
    tag = " (研究者声明知晓风险，要求备案架构师异议后强制立项)" if args.force_accept_risk else ""
    prev = prev.rstrip() + f"\n\n## [研究者回应/争辩 @ {now_iso()}]{tag}\n{args.message}\n"
    write_text_utf8_lf(debate_file, prev)

    saved_tgt = dict(watch.get("target") or {})
    cli_overrides: dict[str, Any] = {}
    for k in (
        "backend", "workspace", "server_doc", "work_subdir", "lrw_route",
        "compute_node", "cpu", "mem", "time_limit", "partition", "queue",
        "maxcpu", "maxnum", "nodes", "ntasks", "outdir", "commands_file",
        "pbs_flavor", "jobname",
    ):
        val = getattr(args, k, None)
        if val is not None and val != "auto":
            cli_overrides[k] = val
    merged_tgt = {**saved_tgt, **cli_overrides}
    pref_doc = merged_tgt.get("server_doc") or (
        "local" if merged_tgt.get("backend") == "local" else merged_tgt.get("workspace")
    )
    docs_text = build_architect_env_index(servers_dir, preferred_doc=str(pref_doc) if pref_doc else None)
    hint_block = "\n".join(f"- {k.upper()}: {v}" for k, v in merged_tgt.items() if v) or "(按环境档案自动匹配)"

    spec_file.unlink(missing_ok=True)
    project_map_path = resolve_project_map_path(task_dir, explicit_path=getattr(args, "project_map", None))
    pm_excerpt = load_project_map_excerpt(project_map_path)
    recon_txt = load_data_recon_block(task_dir)
    pm_block = "".join(f"\n\n{blk}" for blk in (pm_excerpt, recon_txt) if blk)
    debate_note = (
        "研究者已显式传入 --force-accept-risk 签署风险知情放行：请停止阻断，输出正式 `01_spec.md`，但必须在第 1 节原样保留【架构师异议与强行放行风险备案】，绝不粉饰潜在统计或生物学缺陷。\n"
        if args.force_accept_risk
        else "请以平等学术同行身份审视研究者的回应：若其辩解在方法学、统计功效或对照设计上依然站不住脚，请继续首行输出 `STATUS: DEBATE` 与其据理力争，绝不盲从！严格执行强制两段过审（阶段一：工作内容与前提确认 → 阶段二：方法细节确认），每轮按“目标 → 输入 → 方法细节 → 拆分 → 验收”的顺序聚焦当前阶段相关的所有问题并推进；仅当科学硬伤已消除、且阶段一（工作内容）与阶段二（输出完整可读 Markdown 方法蓝图草稿：目的与暂不做什么、输入/输出流向表、逐步软件/自写脚本与预期核心命令骨架、关键参数决策表、并行策略与验收/停止条件及待拍板项）均已完整讨论并获研究者明确确认时，才输出正式 `01_spec.md`；否则继续输出 `STATUS: DEBATE [阶段二：方法细节确认]`。\n"
    )
    run_agy_agent(
        role="architect_debate",
        model=args.architect_model,
        thinking="high",
        system_prompt_file=resolve_role_prompt_file(prompts_dir, "architect"),
        instruction=(
            "MODE = PLAN\n"
            + debate_note
            + f"目标配置参考:\n{hint_block}\n\n"
            + f"=== 00_request.md ===\n{req_file.read_text(encoding='utf-8-sig')}{pm_block}\n\n"
            + f"=== 01_debate.md (完整争辩上下文) ===\n{debate_file.read_text(encoding='utf-8-sig')}\n\n"
            + docs_text
        ),
        delta_instruction=(
            "MODE = PLAN (续聊增量)\n"
            + debate_note
            + f"目标配置参考:\n{hint_block}\n\n"
            + f"=== 研究者本轮回应 ===\n{args.message}\n\n"
            + f"完整记录路径（若历史已压缩请先回读）: {req_file} | {debate_file}"
        ),
        session_key="architect",
        watch=watch,
        task_dir=task_dir,
        agy_bin=args.agy_bin,
        agy_mode=args.agy_mode,
        expected_output_file=spec_file,
    )

    if not spec_file.is_file() or not spec_file.read_text(encoding="utf-8-sig").strip():
        raise RuntimeError(f"架构师本轮未产出有效文本（未生成 {spec_file}），请重试 debate。")
    first = read_first_status_line(spec_file)
    spec_text = spec_file.read_text(encoding="utf-8-sig")
    probe_req = parse_need_env_probe(spec_text)
    if first.startswith(("STATUS: DEBATE", "NEED_DEBATE:", "NEED_HUMAN:")):
        body = spec_text.strip()
        spec_file.unlink(missing_ok=True)
        prev_debate_txt = debate_file.read_text(encoding="utf-8-sig") if debate_file.is_file() else ""
        co_pi_done = bool((watch.get("co_pi_review") or {}).get("completed"))
        if (
            first.startswith(("STATUS: DEBATE", "NEED_DEBATE:"))
            and not getattr(args, "no_co_pi", False)
            and not co_pi_done
            and is_stage2_method_draft(body)
        ):
            body, _ = run_co_pi_blueprint_review(
                task_dir=task_dir,
                draft_text=body,
                req_text=req_file.read_text(encoding="utf-8-sig"),
                debate_text=prev_debate_txt,
                docs_text=docs_text,
                hint_block=hint_block,
                pm_block=pm_block,
                prompts_dir=prompts_dir,
                watch=watch,
                architect_model=getattr(args, "architect_model", MODEL_ARCHITECT),
                co_pi_model=getattr(args, "co_pi_model", MODEL_CO_PI),
                agy_bin=args.agy_bin,
                agy_mode=args.agy_mode,
                max_rounds=getattr(args, "max_co_pi_rounds", DEFAULT_MAX_CO_PI_ROUNDS),
            )
        write_text_utf8_lf(debate_file, prev_debate_txt.rstrip() + f"\n\n## [架构师追问/反驳 @ {now_iso()}]\n{body}\n")
        draft_path = sync_method_draft_file(task_dir, body)
        watch["phase"] = "DEBATING"
        save_watch_state(task_dir, watch)
        print(f"\n================ 架构师继续争辩 ================\n{body}\n" + "=" * 48)
        if draft_path is not None:
            print(f"[方法蓝图草稿已更新] {draft_path}（建议在编辑器打开逐条审阅参数与预期命令）", flush=True)
        print(f"你可以继续运行 `python daemon_runner.py debate {task_dir} -m \"...\"` 回应，或加 `--force-accept-risk` 备案后强制推进。")
    elif probe_req:
        spec_file.unlink(missing_ok=True)
        raise RuntimeError(
            f"架构师在争辩后请求探测环境 NEED_ENV_PROBE (tools={probe_req[0]}, paths={probe_req[1]})；"
            "已清理占位 01_spec.md。请先运行 `python daemon_runner.py probe-env`（远程请带 `--workspace <名称>`）更新环境档案后再继续 `debate`。"
        )
    else:
        cleanup_method_draft_file(task_dir)
        eff_map = resolve_project_map_path(
            task_dir,
            explicit_path=getattr(args, "project_map", None),
            spec_meta=parse_spec_header(spec_file),
        )
        update_project_map_on_start(task_dir, spec_file, eff_map)
        watch["phase"] = "SPEC_READY"
        save_watch_state(task_dir, watch)
        print(f"[达成学术共识，已生成正式立项规格书] {spec_file}")
        if args.auto_continue:
            execute_workflow(task_dir, args, is_resume=False)


def inspect_single_task_status(
    task_dir: Path,
    mcp_bin: str | None,
    tail_lines: int = 30,
    allow_login: bool = False,
) -> dict[str, Any]:
    watch = load_watch_state(task_dir)
    phase = watch.get("phase", "INIT")
    receipt = watch.get("receipt")
    live_info: dict[str, Any] = {}

    if receipt and phase in ("RUNNING", "UNKNOWN_NEEDS_CHECK"):
        if receipt.get("backend") == "local":
            live_info = query_local_job_once(receipt, tail_lines=tail_lines)
            if live_info.get("done"):
                watch["last_poll"] = {"checked_at": now_iso(), "status": live_info["status"]}
                save_watch_state(task_dir, watch)
        elif receipt.get("backend") == "lrw":
            try:
                with LrwMcpBridge(mcp_bin) as bridge:
                    bridge.ensure_workspace_ready(str(receipt["workspace_id"]), allow_login_popup=allow_login)
                    live_info = query_lrw_job_once(bridge, receipt, tail_lines=tail_lines)
                    watch["last_poll"] = {
                        "checked_at": now_iso(),
                        "status": live_info.get("status"),
                        "hostname": live_info.get("hostname"),
                        "signatures": live_info.get("signatures", []),
                    }
                    save_watch_state(task_dir, watch)
            except Exception as exc:
                live_info = {"live_query_note": str(exc)}

    return {"task": task_dir.name, "watch": watch, "live": live_info}


def cmd_status(args: argparse.Namespace) -> None:
    if args.task_dir and not args.all:
        tdir = Path(args.task_dir).resolve()
        info = inspect_single_task_status(
            tdir, args.mcp_bin, tail_lines=args.tail, allow_login=not args.no_login
        )
        if args.json:
            print(json.dumps(info, ensure_ascii=False, indent=2))
            return

        w = info["watch"]
        tgt = w.get("target") or {}
        rec = w.get("receipt") or {}
        live = info["live"]
        hid = rec.get("job_id") or rec.get("task_id") or rec.get("pid") or "-"
        print(f"任务目录 : {tdir}")
        print(f"当前阶段 : {w.get('phase')} (轮次 attempt={w.get('attempt', 0)}, 更新于 {w.get('updated_at')})")
        print(f"目标后端 : backend={tgt.get('backend', '-')} | workspace={tgt.get('workspace', '-')} | route={tgt.get('lrw_route', '-')}")
        print(f"运行句柄 : type={rec.get('handle_type', '-')} | id={hid} | node={live.get('hostname') or rec.get('compute_node') or '-'}")
        if rec.get("handle_type") == "scheduler_array":
            print(
                f"阵列信息 : tasks={rec.get('array_tasks') or '-'} | parallel={rec.get('array_parallel') or '-'} | "
                f"cpu/task={rec.get('cpu_per_task') or '-'} | run={rec.get('run_relative') or '-'}"
            )
        if w.get("approved_sha256"):
            print(f"签发哈希 : {w['approved_sha256'][:16]}...")
        if live:
            if "live_query_note" in live:
                print(f"实时查询 : {live['live_query_note']}")
            else:
                print(
                    f"实时状态 : status={live.get('status')} | done={live.get('done')} | "
                    f"exit_code={live.get('exit_code')} | signatures={live.get('signatures', [])}"
                )
                if live.get("done") and w.get("phase") == "RUNNING":
                    print(f"下一步   : 任务已跑完，运行 `python daemon_runner.py resume {tdir}` 即可采集探针并验收归档。")
                if live.get("stderr_tail"):
                    print(f"\n--- STDERR 最近 {args.tail} 行 ---\n{live['stderr_tail']}")
                if live.get("stdout_tail"):
                    print(f"\n--- STDOUT 最近 {args.tail} 行 ---\n{live['stdout_tail']}")
        return

    root = Path(args.tasks_root).resolve()
    if not root.is_dir():
        print(f"未找到任务汇总目录: {root}")
        return
    task_dirs = [
        p for p in sorted(root.iterdir())
        if p.is_dir() and ((p / "00_request.md").is_file() or (p / "01_spec.md").is_file() or (p / "state" / "job_watch.json").is_file())
    ]
    rows = [
        inspect_single_task_status(td, args.mcp_bin, tail_lines=10, allow_login=False)
        for td in task_dirs
    ]
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return

    print(f"{'TASK':<26} {'PHASE':<22} {'BACKEND':<8} {'TARGET':<16} {'LIVE/HANDLE':<24} {'ATT':<4}")
    print("-" * 104)
    for r in rows:
        w = r["watch"]
        tgt = w.get("target") or {}
        rec = w.get("receipt") or {}
        live = r["live"]
        hid = rec.get("job_id") or rec.get("task_id") or rec.get("pid") or "-"
        hid_short = str(hid)[:12]
        live_tag = f"{live.get('status')}:{hid_short}" if live.get("status") else str(hid_short)
        print(
            f"{r['task'][:25]:<26} {str(w.get('phase', 'INIT'))[:21]:<22} "
            f"{str(tgt.get('backend', '-')):<8} {str(tgt.get('workspace', '-'))[:15]:<16} "
            f"{live_tag[:23]:<24} {str(w.get('attempt', 0)):<4}"
        )


def cmd_workspaces(args: argparse.Namespace) -> None:
    mcp_path = discover_lrw_mcp_binary(args.mcp_bin)
    agy_head = split_cli_command(args.agy_bin)[0]
    agy_found = shutil.which(agy_head) or (agy_head if Path(agy_head).is_file() else None)
    print("=== 1. 本地执行环境 (backend=local) ===")
    print(f"  操作系统          : {platform.system()} ({platform.machine()})")
    print(f"  Python 解释器     : {sys.executable}")
    print(f"  标准流编码        : stdout={getattr(sys.stdout, 'encoding', None)}, stderr={getattr(sys.stderr, 'encoding', None)}")
    print(f"  本地 Bash         : {find_real_bash() or '(未检测到真实 Bash，已跳过 WSL 占位符；本地模式请使用 run.py 或 run.ps1)'}")
    print(f"  AGY CLI           : {agy_found or f'(未在 PATH 检测到 {args.agy_bin}，可通过 --agy-bin 指定)'}")
    arch_id, _ = resolve_agy_model_and_effort(args.architect_model, "high")
    eng_id, _ = resolve_agy_model_and_effort(args.engineer_model, AGY_EXHIGH_FLAG if _is_helium_model(args.engineer_model) else "medium")
    rev_id, _ = resolve_agy_model_and_effort(args.reviewer_model, "medium")
    aud_id, _ = resolve_agy_model_and_effort(args.auditor_model, "high")
    viz_id, _ = resolve_agy_model_and_effort(args.viz_model, AGY_EXHIGH_FLAG)
    print(f"  模型映射(默认)    : architect={arch_id}, engineer={eng_id}, reviewer={rev_id}+, auditor={aud_id}, viz={viz_id}")
    if agy_found:
        srv_status = "unknown"
        try:
            sres = subprocess.run(
                [agy_found, *split_cli_command(args.agy_bin)[1:], "server", "status"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=3,
            )
            txt = (sres.stdout or sres.stderr or "").strip().splitlines()
            srv_status = txt[0].strip() if txt else f"exit={sres.returncode}"
        except Exception:
            srv_status = "check skipped"
        tip = "（可选：运行 `agy server start` 后台常驻以省去每次调用冷启等待，零额度消耗）" if "inactive" in srv_status.lower() else ""
        print(f"  AGY 共享服务      : {srv_status} {tip}".rstrip())
    print(f"  lrworkspace-mcp   : {mcp_path or '(未检测到，可通过 --mcp-bin 或 LRWORKSPACE_MCP_BIN 指定)'}")

    print("\n=== 2. 远程已注册工作区 (backend=lrw) ===")
    if not mcp_path:
        print("  无法查询：未定位到 lrworkspace-mcp 可执行文件。")
        return
    with LrwMcpBridge(mcp_path) as bridge:
        items = bridge.list_workspaces_detailed()
        if not items:
            print("  当前尚未注册任何远程工作区（可先用 `rw init ...` 或在桌面客户端登录创建）。")
            return
        for w in items:
            print(
                f"  - 名称: {w.get('name')} | UUID: {w.get('workspace_id')}\n"
                f"    主机: {w.get('remote_host')} | work根: {w.get('remote_work_dir')}\n"
                f"    模式: {w.get('node_execution_mode')} | 调度器: {w.get('scheduler')} | "
                f"已授权: {w.get('authorized')} | 认证就绪: {w.get('authentication_ready')}"
            )


def cmd_init(args: argparse.Namespace) -> None:
    """
    可选、零 Token 的任务起手引导（不强制作为硬卡口）：
    - 传了 task_dir 时自动建好 scripts/ 与 state/；不传 task_dir 时纯只读输出环境索引与 PROJECT_MAP.md；
    - 一次输出给 bio-architect 使用的精简环境索引、servers/*.md 路径、PROJECT_MAP.md 摘要与定稿后的 run 命令模板。
    """
    servers_dir = resolve_dir_default(args.servers_dir, "servers")
    servers_dir.mkdir(parents=True, exist_ok=True)
    task_dir = Path(args.task_dir).expanduser().resolve() if getattr(args, "task_dir", None) else None
    if task_dir is not None:
        (task_dir / "scripts").mkdir(parents=True, exist_ok=True)
        (task_dir / "state").mkdir(parents=True, exist_ok=True)
        register_task_for_panel(task_dir)

    raw_backend = str(getattr(args, "backend", "auto") or "auto").lower()
    ws_target = getattr(args, "workspace", None)
    if raw_backend == "auto":
        backend = "lrw" if ws_target else "local"
    else:
        backend = raw_backend

    ws_info: dict[str, Any] = {}
    doc_path: Path | None = None
    if backend == "local":
        doc_path = resolve_server_doc_path(servers_dir, getattr(args, "server_doc", None) or "local", "local")
        if getattr(args, "refresh_env", False) or server_doc_needs_bootstrap(doc_path):
            auto_probe_local_environment(doc_path)
    else:
        mcp_path = discover_lrw_mcp_binary(args.mcp_bin)
        if not mcp_path:
            raise RuntimeError("未找到 lrworkspace-mcp，无法初始化远程工作区环境。")
        with LrwMcpBridge(mcp_path) as bridge:
            if not ws_target:
                items = bridge.list_workspaces_detailed()
                if len(items) == 1:
                    ws_target = str(items[0].get("name") or items[0].get("workspace_id"))
                elif not items:
                    raise RuntimeError("尚未注册任何 lrworkspace 远程工作区。")
                else:
                    avail = ", ".join(str(w.get("name") or w.get("workspace_id")) for w in items)
                    raise RuntimeError(f"检测到多个远程工作区，请通过 --workspace 指定: {avail}")
            ws_info = bridge.ensure_workspace_ready(str(ws_target), allow_login_popup=not getattr(args, "no_login", False))
            doc_name = getattr(args, "server_doc", None) or str(ws_info.get("name") or ws_target)
            doc_path = resolve_server_doc_path(servers_dir, doc_name, "lrw")
            if getattr(args, "refresh_env", False) or server_doc_needs_bootstrap(doc_path):
                auto_probe_lrw_environment(bridge, ws_info, doc_path)

    proj_anchor = task_dir if task_dir is not None else Path(getattr(args, "project_dir", None) or ".").expanduser().resolve()
    if task_dir is not None:
        pm_path = resolve_project_map_path(task_dir, explicit_path=getattr(args, "project_map", None))
    else:
        cand_direct = proj_anchor / "PROJECT_MAP.md"
        pm_path = cand_direct if cand_direct.is_file() else resolve_project_map_path(proj_anchor, explicit_path=getattr(args, "project_map", None))
    pm_excerpt = load_project_map_excerpt(pm_path, max_chars=2400)

    pref_doc = doc_path.name if doc_path is not None else None
    env_index = build_architect_env_index(servers_dir, preferred_doc=pref_doc)

    print("=== LRW Bio Orchestrator 零 Token 起手摘要 ===")
    print(f"任务目录          : {task_dir if task_dir is not None else '(未指定；仅输出环境与项目摘要，未新建目录)'}")
    print(f"执行后端          : {backend}" + (f" | workspace={ws_info.get('name') or ws_target}" if backend == "lrw" else ""))
    if doc_path is not None:
        print(f"环境档案路径      : {doc_path}")
    print(f"项目地图路径      : {pm_path} ({'已存在' if pm_path.is_file() else '尚未创建，首阶段立项后自动生成'})")
    roster_info = build_agent_roster_snapshot(task_dir)
    by_key = {a["key"]: a for a in roster_info["roster"]}
    print(
        f"  当前 Agent 模型排班: architect={by_key['architect']['subagent_label']}, "
        f"co-pi={by_key['co_pi']['subagent_label']}, engineer={by_key['engineer']['badge']}, "
        f"reviewer={by_key['code_reviewer']['badge']}, auditor={by_key['result_auditor']['badge']}, "
        f"viz={by_key['visual_designer']['badge']}, brief={by_key['briefer']['badge']}"
    )
    print("\n--- 供 bio-architect 使用的精简环境索引 ---")
    print(env_index)
    if pm_excerpt:
        print(f"\n--- 项目全局地图摘要 ---\n{pm_excerpt}")
    runner_path = (Path(__file__).resolve().parent.parent / "daemon_runner.py").resolve()
    t_placeholder = str(task_dir) if task_dir is not None else "<task_dir>"
    ws_flag = f" --backend lrw --workspace {ws_info.get('name') or ws_target}" if backend == "lrw" else " --backend local"
    print(f"\n--- 01_spec.md 定稿后启动命令模板 ---\npython -u \"{runner_path}\" run \"{t_placeholder}\" --skip-architect{ws_flag}")


def cmd_cancel(args: argparse.Namespace) -> None:
    tdir = Path(args.task_dir).resolve()
    watch = load_watch_state(tdir)
    rec = watch.get("receipt")
    if not rec:
        print("该任务尚无已启动的运行句柄。")
        return

    if rec.get("backend") == "local":
        pid = int(rec.get("pid", 0))
        terminate_local_pid(pid)
        print(f"[已终止本地进程组] PID={pid}")
    elif rec.get("backend") == "lrw":
        with LrwMcpBridge(args.mcp_bin) as bridge:
            ws_id = str(rec["workspace_id"])
            bridge.ensure_workspace_ready(ws_id, allow_login_popup=True)
            if rec.get("handle_type") in ("scheduler_job", "scheduler_array"):
                res = bridge.call_tool("workspace_slurm_cancel", {"workspace_id": ws_id, "job_id": str(rec["job_id"])})
                label = "远程调度作业阵列" if rec.get("handle_type") == "scheduler_array" else "远程调度作业"
                print(f"[已取消{label}] {json.dumps(res, ensure_ascii=False)}")
            else:
                print(
                    f"[提示] 该任务为远端独立后台 SSH 任务 (task_id={rec.get('task_id')}, "
                    f"node={rec.get('compute_node')})。本地状态已标记为 CANCELLED；"
                    "如需强杀远端进程，请在确认 PID 后登录对应计算节点处理。"
                )

    watch["phase"] = "CANCELLED"
    save_watch_state(tdir, watch)


def cmd_watch_array(args: argparse.Namespace) -> None:
    """附着监控一个已通过 workspace_submit 提交的 Slurm/PBS 作业阵列，完成后按 --post-action 决定退出、审计或续跑"""
    tdir = Path(args.task_dir).resolve()
    tdir.mkdir(parents=True, exist_ok=True)
    state_dir = tdir / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    prompts_dir = resolve_dir_default(args.prompts_dir, "prompts")
    servers_dir = resolve_dir_default(args.servers_dir, "servers")
    watch = load_watch_state(tdir)
    saved_target = dict(watch.get("target") or {})

    spec_file = tdir / "01_spec.md"
    hash_lock_file = state_dir / "approved.sha256"
    scripts_dir = tdir / "scripts"
    post_action = str(args.post_action or "none").lower()

    if post_action == "resume":
        if not spec_file.is_file() or not hash_lock_file.is_file():
            raise RuntimeError(
                "--post-action resume 需要任务目录中已存在 01_spec.md 与 state/approved.sha256；"
                "否则请改用 --post-action none 或 audit。"
            )
        cur_sha, _ = calc_scripts_sha256(scripts_dir)
        locked_sha = hash_lock_file.read_text(encoding="utf-8-sig").strip()
        if not cur_sha or cur_sha != locked_sha:
            raise RuntimeError("安全拦截：scripts/ 与 state/approved.sha256 不一致，拒绝在阵列完成后自动续跑。")
    elif post_action == "audit" and not spec_file.is_file():
        raise RuntimeError("--post-action audit 需要任务目录中已存在 01_spec.md。")

    ws_target = getattr(args, "workspace", None) or saved_target.get("workspace")
    if not ws_target or str(ws_target).lower() == "local":
        raise RuntimeError("watch-array 必须通过 --workspace 指定远程 lrworkspace 工作区名称或 UUID。")

    spec_meta = parse_spec_header(spec_file) if spec_file.is_file() else {}
    rel_dir = str(
        getattr(args, "work_subdir", None)
        or saved_target.get("work_subdir")
        or spec_meta.get("WORK_SUBDIR")
        or f"tasks/{tdir.name}"
    ).strip("/\\")
    run_rel = str(args.run_dir).replace("\\", "/").strip("/") if args.run_dir else None
    poll_sec = args.poll_interval or DEFAULT_POLL_LRW_SEC
    job_id = str(args.job_id).strip()
    if not job_id:
        raise RuntimeError("--job-id 不能为空。")

    effective_target = dict(saved_target) if saved_target else {
        "backend": "lrw",
        "workspace": str(ws_target),
        "server_doc": str(getattr(args, "server_doc", None) or spec_meta.get("SERVER_DOC") or ws_target),
        "work_subdir": rel_dir,
        "lrw_route": str(spec_meta.get("LRW_ROUTE") or "submit").lower(),
        "compute_node": None,
        "commands_file": "commands.txt",
        "batch": {},
    }
    effective_target["backend"] = "lrw"
    effective_target["workspace"] = str(ws_target)
    effective_target["work_subdir"] = rel_dir
    if getattr(args, "server_doc", None):
        effective_target["server_doc"] = str(args.server_doc)
    elif not effective_target.get("server_doc"):
        effective_target["server_doc"] = str(spec_meta.get("SERVER_DOC") or ws_target)
    cli_route = getattr(args, "lrw_route", None)
    if cli_route and cli_route != "auto":
        effective_target["lrw_route"] = str(cli_route).lower()
    elif not effective_target.get("lrw_route"):
        effective_target["lrw_route"] = str(spec_meta.get("LRW_ROUTE") or "submit").lower()
    if getattr(args, "compute_node", None):
        effective_target["compute_node"] = str(args.compute_node)
    if getattr(args, "commands_file", None):
        effective_target["commands_file"] = _normalize_commands_relpath(args.commands_file)
    batch = dict(effective_target.get("batch") or {})
    for attr, bkey in (
        ("cpu", "cpu"),
        ("mem", "mem"),
        ("time_limit", "time"),
        ("partition", "partition"),
        ("queue", "queue"),
        ("maxcpu", "maxcpu"),
        ("maxnum", "maxnum"),
        ("nodes", "nodes"),
        ("ntasks", "ntasks"),
        ("outdir", "outdir"),
        ("pbs_flavor", "pbs_flavor"),
        ("jobname", "jobname"),
    ):
        val = getattr(args, attr, None)
        if val is not None and val != "":
            batch[bkey] = val
    effective_target["batch"] = batch
    if post_action == "resume" and str(effective_target.get("lrw_route") or "").lower() == "array":
        raise RuntimeError(
            "安全拦截：当前任务目标路由仍为 LRW_ROUTE=array；"
            "watch-array --post-action resume 会导致刚完成的阵列被重复提交一次。"
            "请改用 --post-action audit，或先在 01_spec.md / job_watch.json 中将后续阶段切换为 submit/auto。"
        )

    with LrwMcpBridge(args.mcp_bin) as bridge:
        ws_info = bridge.ensure_workspace_ready(str(ws_target), allow_login_popup=True)
        ws_id = str(ws_info["workspace_id"])
        server_doc = resolve_server_doc_path(servers_dir, str(effective_target.get("server_doc") or ws_info.get("name") or ws_target), "lrw")

        receipt: dict[str, Any] = {
            "backend": "lrw",
            "handle_type": "scheduler_array",
            "workspace_id": ws_id,
            "workspace_name": ws_info.get("name"),
            "remote_host": ws_info.get("remote_host"),
            "rel_work_dir": rel_dir,
            "job_id": job_id,
            "execution_path": "attached_array",
            "run_relative": run_rel,
            "array_tasks": args.array_tasks,
            "array_parallel": args.array_parallel,
            "cpu_per_task": args.cpu_per_task,
            "scheduler": args.scheduler,
            "post_action": post_action,
            "attached_at": now_iso(),
        }

        # 启动前做一次快速探测，立即暴露无效 job_id / 认证问题
        init_snap = query_lrw_job_once(bridge, receipt, tail_lines=10)
        print(
            f"[已附着作业阵列] job_id={job_id} | workspace={ws_info.get('name')} | "
            f"status={init_snap.get('status')} | run={run_rel or '-'} | post_action={post_action}",
            flush=True,
        )

        old_rec = watch.get("receipt")
        if old_rec and (old_rec.get("job_id") != job_id or old_rec.get("handle_type") != "scheduler_array"):
            watch.setdefault("previous_receipts", []).append(old_rec)
        watch["target"] = effective_target
        watch["receipt"] = receipt
        watch["phase"] = "RUNNING"
        save_watch_state(tdir, watch)

        rc, log_summary = poll_active_job_loop(tdir, watch, bridge, poll_sec)
        err_log_file = state_dir / f"array_{re.sub(r'[^A-Za-z0-9_.-]+', '_', job_id)}.log"
        write_text_utf8_lf(err_log_file, log_summary)

        if rc != 0:
            watch["phase"] = "EXEC_FAILED"
            save_watch_state(tdir, watch)
            print(f"[异常] {tdir.name}: 作业阵列 {job_id} 结束但非零退出 (rc={rc})，日志已存至 {err_log_file.name}", flush=True)
            sys.exit(rc)

        watch.setdefault("completed_arrays", []).append({
            **receipt,
            "completed_at": now_iso(),
            "exit_code": 0,
        })

        if post_action == "none":
            watch["phase"] = "ARRAY_COMPLETED"
            save_watch_state(tdir, watch)
            print(f"[摘要] {tdir.name}: 作业阵列 {job_id} 已成功完成，摘要已存至 {err_log_file.name}", flush=True)
            return

        if post_action == "audit":
            pm_path = resolve_project_map_path(
                tdir,
                explicit_path=getattr(args, "project_map", None),
                spec_meta=spec_meta,
            )
            verdict = harvest_and_audit(
                task_dir=tdir,
                auditor_model=args.auditor_model,
                watch=watch,
                target=effective_target,
                bridge=bridge,
                prompts_dir=prompts_dir,
                agy_bin=args.agy_bin,
                agy_mode=args.agy_mode,
                project_map_path=pm_path,
            )
            audit_file = tdir / "02_audit_result.md"
            if audit_file.is_file():
                record_plugin_feedback_if_flagged(tdir, "result_auditor", read_text_utf8(audit_file, lossy=True))
            if verdict == "STATUS: PASS":
                harvest_engineer_env_updates(scripts_dir, server_doc, effective_target, bridge, ws_info)
                if getattr(args, "with_viz", False):
                    run_visual_designer_workflow(task_dir=tdir, args=args, bridge=bridge, ws_info=ws_info)
                print_plugin_feedback_reminder(tdir)
                return
            if verdict == "STATUS: ESCALATE_ARCHITECT":
                watch["phase"] = "ESCALATED_DATA_ANOMALY"
            elif verdict == "STATUS: RETRY_CODE":
                watch["phase"] = "AUDIT_RETRY"
            else:
                watch["phase"] = "AUDIT_ERROR"
            save_watch_state(tdir, watch)
            print_plugin_feedback_reminder(tdir)
            print(f"[异常] {tdir.name}: 阵列 {job_id} 验收结果={verdict}，请查看 02_audit_result.md", flush=True)
            sys.exit(1)

        # post_action == "resume"：再次核验哈希锁后切换到 APPROVED，交由 execute_workflow(..., is_resume=True) 接续主流程
        cur_sha, _ = calc_scripts_sha256(scripts_dir)
        locked_sha = hash_lock_file.read_text(encoding="utf-8-sig").strip()
        if not cur_sha or cur_sha != locked_sha:
            watch["phase"] = "UNKNOWN_NEEDS_CHECK"
            save_watch_state(tdir, watch)
            raise RuntimeError("安全拦截：阵列完成时 scripts/ 与 state/approved.sha256 不一致，已停止自动续跑。")
        watch["receipt"] = None
        watch["phase"] = "APPROVED"
        save_watch_state(tdir, watch)

    print(f"[摘要] {tdir.name}: 作业阵列 {job_id} 已完成，自动接续 daemon_runner.py resume...", flush=True)
    args.skip_architect = True
    execute_workflow(tdir, args, is_resume=True)


def cmd_co_pi(args: argparse.Namespace) -> None:
    """在独立子进程内对 01_method_draft.md 运行最多 3 轮 Helium XHigh Co-PI ↔ Neon High 架构师异构互审，彻底免去主对话传话筒开销。"""
    task_dir = Path(args.task_dir).resolve()
    prompts_dir = resolve_dir_default(args.prompts_dir, "prompts")
    servers_dir = resolve_dir_default(args.servers_dir, "servers")
    draft_file = task_dir / "01_method_draft.md"
    req_file = task_dir / "00_request.md"
    debate_file = task_dir / "01_debate.md"

    if not draft_file.is_file() or not draft_file.read_text(encoding="utf-8-sig").strip():
        raise RuntimeError(
            f"未找到非空的阶段二方法蓝图草稿: {draft_file}（请先将架构师阶段二初稿落盘至 01_method_draft.md 后再调用 co-pi）"
        )

    watch = load_watch_state(task_dir)
    saved_tgt = dict(watch.get("target") or {})
    for k in ("backend", "workspace", "server_doc", "work_subdir", "lrw_route", "cpu"):
        val = getattr(args, k, None)
        if val is not None and val != "auto":
            saved_tgt[k] = val

    pref_doc = saved_tgt.get("server_doc") or (
        "local" if saved_tgt.get("backend") == "local" else saved_tgt.get("workspace")
    )
    docs_text = build_architect_env_index(servers_dir, preferred_doc=str(pref_doc) if pref_doc else None)
    hint_block = "\n".join(f"- {k.upper()}: {v}" for k, v in saved_tgt.items() if v) or "(按环境档案自动匹配)"

    req_text = (
        req_file.read_text(encoding="utf-8-sig").strip()
        if req_file.is_file()
        else "(未提供独立 00_request.md，请以阶段一对齐记录与阶段二蓝图初稿为准)"
    )
    debate_text = debate_file.read_text(encoding="utf-8-sig").strip() if debate_file.is_file() else ""
    draft_raw = draft_file.read_text(encoding="utf-8-sig").strip()
    if not draft_raw.upper().startswith("STATUS: DEBATE"):
        draft_raw = f"STATUS: DEBATE [阶段二：方法细节确认]\n\n{draft_raw}"

    project_map_path = resolve_project_map_path(task_dir, explicit_path=getattr(args, "project_map", None))
    pm_excerpt = load_project_map_excerpt(project_map_path)
    recon_txt = load_data_recon_block(task_dir)
    pm_block = "".join(f"\n\n{blk}" for blk in (pm_excerpt, recon_txt) if blk)

    final_draft, meta = run_co_pi_blueprint_review(
        task_dir=task_dir,
        draft_text=draft_raw,
        req_text=req_text,
        debate_text=debate_text,
        docs_text=docs_text,
        hint_block=hint_block,
        pm_block=pm_block,
        prompts_dir=prompts_dir,
        watch=watch,
        architect_model=getattr(args, "architect_model", MODEL_ARCHITECT),
        co_pi_model=getattr(args, "co_pi_model", MODEL_CO_PI),
        agy_bin=args.agy_bin,
        agy_mode=args.agy_mode,
        max_rounds=getattr(args, "max_co_pi_rounds", DEFAULT_MAX_CO_PI_ROUNDS),
    )

    out_path = sync_method_draft_file(task_dir, final_draft)
    if out_path is None:
        write_text_utf8_lf(draft_file, final_draft + "\n")
        out_path = draft_file
    watch["phase"] = "DEBATING"
    save_watch_state(task_dir, watch)

    print(
        f"[Co-PI 后台预审完成] verdict={meta.get('verdict')} | rounds={meta.get('rounds')} | "
        f"draft={out_path} | log={meta.get('log_file')}",
        flush=True,
    )
    tail_marker = "### Co-PI"
    if tail_marker in final_draft:
        excerpt = tail_marker + final_draft.split(tail_marker, 1)[1]
        print("\n" + "\n".join(excerpt.strip().splitlines()[:35]), flush=True)
