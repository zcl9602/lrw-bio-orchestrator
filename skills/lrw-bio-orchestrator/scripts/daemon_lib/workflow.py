"""主状态机闭环（execute_workflow）。"""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING, Any

from .agy_client import (
    build_incremental_review_pack,
    load_review_baseline,
    pack_files_for_single_turn_review,
    pack_scripts_only_for_review,
    read_first_status_line,
    run_agy_agent,
    save_review_baseline,
)
from .backends import launch_local_job, launch_lrw_array_job, launch_lrw_job
from .co_pi import is_stage2_method_draft, run_co_pi_blueprint_review
from .core import (
    AGY_EXHIGH_FLAG,
    DEFAULT_MAX_CO_PI_ROUNDS,
    DEFAULT_POLL_LOCAL_SEC,
    DEFAULT_POLL_LRW_SEC,
    MODEL_ARCHITECT,
    MODEL_CARBON_RESCUE,
    MODEL_CO_PI,
    _is_helium_model,
    discover_lrw_mcp_binary,
    now_iso,
    read_text_utf8,
    resolve_dir_default,
    resolve_role_prompt_file,
    write_text_utf8_lf,
)
from .env_probe import (
    auto_probe_local_environment,
    auto_probe_lrw_environment,
    build_architect_env_index,
    extract_relevant_server_doc,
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
    update_project_map_on_escalation,
    update_project_map_on_start,
)
from .smoke_remote import check_engineer_smoke_test, format_smoke_script_excerpt, run_remote_smoke_test
from .state import (
    TaskProcessLock,
    build_effective_target,
    calc_scripts_sha256,
    load_watch_state,
    parse_spec_header,
    print_plugin_feedback_reminder,
    record_plugin_feedback_if_flagged,
    resolve_server_doc_path,
    save_watch_state,
)
from .viz import run_visual_designer_workflow
from .workflow_helpers import harvest_and_audit, interactive_select_target, poll_active_job_loop

if TYPE_CHECKING:
    import argparse
    from pathlib import Path


def execute_workflow(task_dir: Path, args: argparse.Namespace, is_resume: bool = False) -> None:
    task_dir = task_dir.resolve()
    if not task_dir.is_dir():
        raise RuntimeError(f"任务目录不存在: {task_dir}")

    prompts_dir = resolve_dir_default(args.prompts_dir, "prompts")
    servers_dir = resolve_dir_default(args.servers_dir, "servers")
    scripts_dir = task_dir / "scripts"
    state_dir = task_dir / "state"
    scripts_dir.mkdir(parents=True, exist_ok=True)
    state_dir.mkdir(parents=True, exist_ok=True)

    spec_file = task_dir / "01_spec.md"
    req_file = task_dir / "00_request.md"
    review_code_file = state_dir / "review_code.md"
    hash_lock_file = state_dir / "approved.sha256"
    escalation_file = task_dir / "03_escalation.md"

    watch = load_watch_state(task_dir)
    project_map_path = resolve_project_map_path(
        task_dir,
        explicit_path=getattr(args, "project_map", None),
        spec_meta=parse_spec_header(spec_file) if spec_file.is_file() else None,
    )

    cli_overrides: dict[str, Any] = {}
    if getattr(args, "interactive", False):
        cli_overrides.update(interactive_select_target(args))
    for k in (
        "backend", "workspace", "server_doc", "work_subdir", "lrw_route",
        "compute_node", "cpu", "mem", "time_limit", "partition", "queue",
        "maxcpu", "maxnum", "nodes", "ntasks", "outdir", "commands_file",
        "pbs_flavor", "jobname",
    ):
        val = getattr(args, k, None)
        if val is not None and val != "auto":
            cli_overrides[k] = val

    bridge: LrwMcpBridge | None = None
    ws_info: dict[str, Any] = {}
    with TaskProcessLock(task_dir):
      try:
        # Step 0: 在唤醒架构师前自动探测并维护目标环境档案（显式 lrw 时跳过多余本机探测）
        servers_dir.mkdir(parents=True, exist_ok=True)
        local_doc_default = servers_dir / "local.md"
        pre_backend = cli_overrides.get("backend")
        pre_ws = cli_overrides.get("workspace")
        if pre_backend != "lrw" and not pre_ws:
            if getattr(args, "refresh_env", False) or server_doc_needs_bootstrap(local_doc_default):
                auto_probe_local_environment(local_doc_default)
        if (pre_backend == "lrw" or pre_ws) and discover_lrw_mcp_binary(args.mcp_bin):
            bridge = LrwMcpBridge(args.mcp_bin)
            if not pre_ws:
                all_ws = bridge.list_workspaces_detailed()
                if len(all_ws) == 1:
                    pre_ws = str(all_ws[0].get("name") or all_ws[0].get("workspace_id"))
                    cli_overrides["workspace"] = pre_ws
            if pre_ws:
                ws_info = bridge.ensure_workspace_ready(str(pre_ws), allow_login_popup=True)
                ws_doc_name = cli_overrides.get("server_doc") or str(ws_info.get("name") or pre_ws)
                remote_doc_path = resolve_server_doc_path(servers_dir, ws_doc_name, "lrw")
                if getattr(args, "refresh_env", False) or server_doc_needs_bootstrap(remote_doc_path):
                    auto_probe_lrw_environment(bridge, ws_info, remote_doc_path)

        # Step 1: 架构师立项定界 + NEED_ENV_PROBE 自主环境补探闭环（最多自动补探 3 轮，无需用户介入）
        if not spec_file.is_file():
            if getattr(args, "skip_architect", False):
                raise RuntimeError("指定了 --skip-architect，但任务目录下不存在 01_spec.md")
            if not req_file.is_file():
                raise RuntimeError(f"缺少需求文件: {req_file}")

            for probe_round in range(1, 4):
                explicit_hint_lines = [f"- {k.upper()}: {v}" for k, v in cli_overrides.items()]
                hint_block = (
                    "用户在命令行显式指定了以下执行目标参数（01_spec.md 头部必须原样采用）：\n" + "\n".join(explicit_hint_lines)
                    if explicit_hint_lines
                    else "用户未在命令行强制指定后端，请根据 00_request.md 与可用环境档案合理选择 local 或 lrw。"
                )
                pref_doc = cli_overrides.get("server_doc") or (
                    "local" if cli_overrides.get("backend") == "local" else cli_overrides.get("workspace")
                )
                docs_text = build_architect_env_index(servers_dir, preferred_doc=str(pref_doc) if pref_doc else None)
                pm_excerpt = load_project_map_excerpt(project_map_path)
                pm_block = f"\n\n{pm_excerpt}" if pm_excerpt else ""

                watch["phase"] = "PLANNING"
                save_watch_state(task_dir, watch)

                run_agy_agent(
                    role="architect_plan",
                    model=getattr(args, "architect_model", MODEL_ARCHITECT),
                    thinking="high",
                    system_prompt_file=resolve_role_prompt_file(prompts_dir, "architect"),
                    instruction=(
                        f"MODE = PLAN (环境探测轮次 {probe_round}/3)\n{hint_block}\n\n"
                        f"=== 00_request.md ===\n{req_file.read_text(encoding='utf-8-sig')}{pm_block}\n\n"
                        f"{docs_text}"
                    ),
                    delta_instruction=(
                        f"MODE = PLAN (环境探测补探完成，第 {probe_round}/3 轮)\n"
                        f"已按你的请求更新环境索引（原始需求见 {req_file}，若历史已压缩请先回读）：\n{docs_text}"
                    ) if probe_round > 1 else None,
                    session_key="architect",
                    watch=watch,
                    task_dir=task_dir,
                    agy_bin=args.agy_bin,
                    agy_mode=args.agy_mode,
                    expected_output_file=spec_file,
                )

                probe_req = parse_need_env_probe(spec_file.read_text(encoding="utf-8-sig")) if spec_file.is_file() else None
                if not probe_req or probe_round == 3:
                    break
                req_tools, req_paths = probe_req
                print(f"[架构师自主环境补探] 自动上机核查软件={req_tools}, 路径={req_paths} ...")
                spec_file.unlink(missing_ok=True)
                # 若命令行未显式指定，尝试从 00_request.md 识别是否指向远程 lrw 工作区，避免误探本机
                eff_probe_backend = pre_backend
                eff_probe_ws = pre_ws
                if not eff_probe_backend and not eff_probe_ws and req_file.is_file():
                    req_txt = read_text_utf8(req_file, lossy=True)
                    if "lrw" in req_txt.lower():
                        import re as _re
                        m_ws = _re.search(r"lrw\s*[（(]\s*([A-Za-z0-9_.-]+)\s*[)）]", req_txt, _re.I)
                        if m_ws:
                            eff_probe_backend = "lrw"
                            eff_probe_ws = m_ws.group(1)
                if eff_probe_backend == "lrw" or eff_probe_ws:
                    if bridge is None:
                        bridge = LrwMcpBridge(args.mcp_bin)
                    if not ws_info and eff_probe_ws:
                        ws_info = bridge.ensure_workspace_ready(str(eff_probe_ws), allow_login_popup=True)
                    if not ws_info:
                        all_ws = bridge.list_workspaces_detailed()
                        if len(all_ws) == 1:
                            ws_info = bridge.ensure_workspace_ready(str(all_ws[0].get("name") or all_ws[0].get("workspace_id")), allow_login_popup=True)
                        else:
                            spec_file.unlink(missing_ok=True)
                            if not all_ws:
                                raise RuntimeError(
                                    "环境补探失败：未注册任何 lrworkspace 远程工作区；请先注册工作区或通过 `--workspace <名称>` 显式指定。"
                                )
                            avail = ", ".join(str(w.get("name") or w.get("workspace_id")) for w in all_ws)
                            raise RuntimeError(
                                f"环境补探失败：检测到多个远程工作区 ({avail}) 且未明确唯一工作区；请通过 `--workspace <名称>` 显式指定。"
                            )
                    ws_doc_name = cli_overrides.get("server_doc") or str(ws_info.get("name") or eff_probe_ws or "hpc_lrw")
                    rdoc = resolve_server_doc_path(servers_dir, ws_doc_name, "lrw")
                    auto_probe_lrw_environment(bridge, ws_info, rdoc, extra_tools=req_tools, extra_paths=req_paths)
                else:
                    auto_probe_local_environment(local_doc_default, extra_tools=req_tools, extra_paths=req_paths)

            if spec_file.is_file():
                leftover_probe = parse_need_env_probe(spec_file.read_text(encoding="utf-8-sig"))
                if leftover_probe:
                    spec_file.unlink(missing_ok=True)
                    raise RuntimeError(
                        f"架构师连续 3 轮环境补探后仍输出 NEED_ENV_PROBE (tools={leftover_probe[0]}, paths={leftover_probe[1]})；"
                        "已清理占位 01_spec.md。请先运行 `daemon_runner.py probe-env`（远程请带 `--workspace <名称>`）核实环境后再试。"
                    )

        # 处理架构师发起的质疑/争辩闭环 (STATUS: DEBATE / NEED_DEBATE: / NEED_HUMAN:)
        debate_file = task_dir / "01_debate.md"
        while True:
            first_spec_line = read_first_status_line(spec_file)
            is_debate = first_spec_line.startswith(("STATUS: DEBATE", "NEED_DEBATE:"))
            is_human = first_spec_line.startswith("NEED_HUMAN:")
            if not (is_debate or is_human):
                break

            arch_challenge = spec_file.read_text(encoding="utf-8-sig").strip()
            spec_file.unlink(missing_ok=True)
            prev_debate = debate_file.read_text(encoding="utf-8-sig") if debate_file.is_file() else ""
            co_pi_done = bool((watch.get("co_pi_review") or {}).get("completed"))
            if (
                is_debate
                and not getattr(args, "no_co_pi", False)
                and not co_pi_done
                and is_stage2_method_draft(arch_challenge)
            ):
                pref_doc_cp = cli_overrides.get("server_doc") or (
                    "local" if cli_overrides.get("backend") == "local" else cli_overrides.get("workspace")
                )
                docs_cp = build_architect_env_index(servers_dir, preferred_doc=str(pref_doc_cp) if pref_doc_cp else None)
                hint_cp = "\n".join(f"- {k.upper()}: {v}" for k, v in cli_overrides.items()) or "(按环境档案自动匹配)"
                pm_cp = load_project_map_excerpt(project_map_path)
                req_cp = req_file.read_text(encoding="utf-8-sig") if req_file.is_file() else ""
                arch_challenge, _ = run_co_pi_blueprint_review(
                    task_dir=task_dir,
                    draft_text=arch_challenge,
                    req_text=req_cp,
                    debate_text=prev_debate,
                    docs_text=docs_cp,
                    hint_block=hint_cp,
                    pm_block=f"\n\n{pm_cp}" if pm_cp else "",
                    prompts_dir=prompts_dir,
                    watch=watch,
                    architect_model=getattr(args, "architect_model", MODEL_ARCHITECT),
                    co_pi_model=getattr(args, "co_pi_model", MODEL_CO_PI),
                    agy_bin=args.agy_bin,
                    agy_mode=args.agy_mode,
                    max_rounds=getattr(args, "max_co_pi_rounds", DEFAULT_MAX_CO_PI_ROUNDS),
                )
            updated_debate = (
                (prev_debate.rstrip() + "\n\n" if prev_debate else "# 架构师立项质疑与学术争辩记录\n\n")
                + f"## [架构师质疑 @ {now_iso()}]\n{arch_challenge}\n"
            )
            write_text_utf8_lf(debate_file, updated_debate)
            draft_path = sync_method_draft_file(task_dir, arch_challenge)
            watch["phase"] = "DEBATING" if is_debate else "NEED_HUMAN"
            save_watch_state(task_dir, watch)

            print(f"\n================ 架构师发起质疑与争辩 ================\n{arch_challenge}\n" + "=" * 54)
            if draft_path is not None:
                print(f"[方法蓝图草稿已落盘] {draft_path}（建议在编辑器打开逐条审阅参数与预期命令）", flush=True)
            if not (getattr(args, "interactive", False) and sys.stdin.isatty()):
                print(
                    f"[等待你的回应/反驳] 完整质疑已写入: {debate_file}\n"
                    f"  - 直接回应或反驳架构师: python daemon_runner.py debate {task_dir} -m \"你的理由或反驳依据\"\n"
                    f"  - 知晓风险强制按原方案推进: python daemon_runner.py debate {task_dir} -m \"已知风险坚持执行\" --force-accept-risk"
                )
                return

            user_reply = input("\n请输入你的回应/反驳理由（直接回车暂停退出，输入 FORCE: 开头表示知晓风险强制立项）: ").strip()
            if not user_reply:
                print(f"[已暂停] 稍后可通过 `python daemon_runner.py debate {task_dir} -m \"...\"` 继续争辩。")
                return
            force_flag = user_reply.upper().startswith("FORCE:")
            reply_Block = (
                f"\n## [研究者回应 @ {now_iso()}]"
                + (" (研究者已声明知晓风险，要求备案异议后强制立项)" if force_flag else "")
                + f"\n{user_reply}\n"
            )
            write_text_utf8_lf(debate_file, debate_file.read_text(encoding="utf-8-sig") + reply_Block)
            pref_doc = cli_overrides.get("server_doc") or (
                "local" if cli_overrides.get("backend") == "local" else cli_overrides.get("workspace")
            )
            docs_text = build_architect_env_index(servers_dir, preferred_doc=str(pref_doc) if pref_doc else None)
            explicit_hint_lines = [f"- {k.upper()}: {v}" for k, v in cli_overrides.items()]
            hint_block = "\n".join(explicit_hint_lines) if explicit_hint_lines else "(无额外命令行覆盖)"
            debate_goal_note = (
                "注意：研究者已明确签署知晓风险强制放行（FORCE_ACCEPT_RISK=true），请在 01_spec.md 中客观单列【架构师异议与强行放行风险备案】后予以立项。\n"
                if force_flag else
                "请客观评估研究者的最新反驳/补充：若其反驳仍违背统计学或生物学硬逻辑，请继续直白争辩（首行输出 STATUS: DEBATE），绝不无原则顺从！严格执行强制两段过审（阶段一：工作内容与前提确认 → 阶段二：方法细节确认），每轮按“目标 → 输入 → 方法细节 → 拆分 → 验收”的顺序聚焦当前阶段相关的所有问题并推进；哪怕研究者在阶段一已回复同意，只要尚未完成专门的「阶段二：方法细节确认」（输出完整可读 Markdown 方法蓝图草稿：目的与暂不做什么、输入/输出流向表、逐步软件/自写脚本与预期核心命令骨架、关键参数决策表、并行策略与验收/停止条件及待拍板项）并获明确确认，严禁输出正式 01_spec.md，必须继续输出 STATUS: DEBATE [阶段二：方法细节确认]。\n"
            )
            pm_excerpt = load_project_map_excerpt(project_map_path)
            pm_block = f"\n\n{pm_excerpt}" if pm_excerpt else ""
            run_agy_agent(
                role="architect_debate",
                model=args.architect_model,
                thinking="high",
                system_prompt_file=resolve_role_prompt_file(prompts_dir, "architect"),
                instruction=(
                    "MODE = PLAN\n"
                    + debate_goal_note
                    + f"命令行约束:\n{hint_block}\n\n"
                    + f"=== 00_request.md ===\n{req_file.read_text(encoding='utf-8-sig')}{pm_block}\n\n"
                    + f"=== 01_debate.md (历轮争辩记录) ===\n{debate_file.read_text(encoding='utf-8-sig')}\n\n"
                    + docs_text
                ),
                delta_instruction=(
                    "MODE = PLAN (续聊增量)\n"
                    + debate_goal_note
                    + f"命令行约束:\n{hint_block}\n\n"
                    + f"=== 研究者本轮回应 ===\n{user_reply}\n\n"
                    + f"完整记录路径（若历史已压缩请先回读）: {req_file} | {debate_file}"
                ),
                session_key="architect",
                watch=watch,
                task_dir=task_dir,
                agy_bin=args.agy_bin,
                agy_mode=args.agy_mode,
                expected_output_file=spec_file,
            )

        if spec_file.is_file():
            leftover_probe = parse_need_env_probe(spec_file.read_text(encoding="utf-8-sig"))
            if leftover_probe:
                spec_file.unlink(missing_ok=True)
                raise RuntimeError(
                    f"立项讨论后架构师仍输出 NEED_ENV_PROBE (tools={leftover_probe[0]}, paths={leftover_probe[1]})；"
                    "已清理占位 01_spec.md。请先运行 `daemon_runner.py probe-env`（远程请带 `--workspace <名称>`）补全环境档案后再试。"
                )

        if not spec_file.is_file() or not spec_file.read_text(encoding="utf-8-sig").strip():
            raise RuntimeError(f"架构师未产出有效的立项规格书: {spec_file}（可能模型返回为空，请检查后重试）")

        spec_meta = parse_spec_header(spec_file)
        cleanup_method_draft_file(task_dir)
        project_map_path = resolve_project_map_path(
            task_dir,
            explicit_path=getattr(args, "project_map", None),
            spec_meta=spec_meta,
        )
        if not getattr(args, "dry_run", False):
            update_project_map_on_start(task_dir, spec_file, project_map_path)
        target = build_effective_target(task_dir, spec_meta, cli_overrides, watch.get("target"))
        server_doc = resolve_server_doc_path(servers_dir, target["server_doc"], target["backend"])
        watch["target"] = target
        save_watch_state(task_dir, watch)

        poll_sec = args.poll_interval or (
            DEFAULT_POLL_LOCAL_SEC if target["backend"] == "local" else DEFAULT_POLL_LRW_SEC
        )
        max_retries = args.max_exec_retries
        max_static = args.max_static_reviews

        if target["backend"] == "lrw":
            if bridge is None and not getattr(args, "dry_run", False):
                bridge = LrwMcpBridge(args.mcp_bin)
            if bridge is not None and not ws_info:
                ws_info = bridge.ensure_workspace_ready(target["workspace"], allow_login_popup=True)
            if bridge is not None and server_doc_needs_bootstrap(server_doc):
                auto_probe_lrw_environment(bridge, ws_info, server_doc)
        elif server_doc_needs_bootstrap(server_doc):
            auto_probe_local_environment(server_doc)

        # Resume 特判：若上次进程中断前仍在 RUNNING，先直接接管轮询与验收，绝不重提！
        start_attempt = 1
        feedback_context = (
            f"首次编写。目标后端 BACKEND={target['backend']}，请严格对照 01_spec.md 在 scripts/ 下生成脚本。"
        )
        if is_resume and watch.get("phase") in (
            "ESCALATED_STATIC_REVIEW",
            "EXEC_FAILED",
            "AUDIT_RETRY",
            "CIRCUIT_BROKEN",
            "ESCALATED",
            "ESCALATED_DATA_ANOMALY",
        ):
            r_phase = str(watch.get("phase"))
            chunks: list[str] = [f"【断点续跑接管 | 上一状态={r_phase}】请严格对照以下最新诊断与审核记录修复，勿回退成旧写法："]
            if escalation_file.is_file():
                chunks.append(f"=== 03_escalation.md (架构师诊断/裁决) ===\n{read_text_utf8(escalation_file, lossy=True).strip()}")
            if r_phase == "ESCALATED_STATIC_REVIEW" and review_code_file.is_file():
                chunks.append(f"=== state/review_code.md ===\n{read_text_utf8(review_code_file, lossy=True).strip()}")
            if r_phase in ("AUDIT_RETRY", "ESCALATED", "ESCALATED_DATA_ANOMALY"):
                audit_f = task_dir / "02_audit_result.md"
                if audit_f.is_file():
                    chunks.append(f"=== 02_audit_result.md ===\n{read_text_utf8(audit_f, lossy=True).strip()}")
            if r_phase in ("EXEC_FAILED", "CIRCUIT_BROKEN"):
                err_logs = sorted(state_dir.glob("err_attempt_*.log"))
                if err_logs:
                    chunks.append(f"=== {err_logs[-1].name} ===\n{read_text_utf8(err_logs[-1], lossy=True).strip()}")
            feedback_context = "\n\n".join(chunks)
            start_attempt = min(max_retries, max(1, int(watch.get("attempt", 1))))
            print(f"[断点续跑] 已加载 {r_phase} 诊断/审核上下文，交回工程师修复（attempt={start_attempt}/{max_retries}）。", flush=True)

        def _route_audit_verdict(verdict: str, attempt_no: int) -> tuple[bool, str]:
            """统一处理结果审核裁决：仅明确 STATUS: RETRY_CODE 才打回工程师，AUDIT_ERROR/未知输出直接中止绝不误返工。"""
            audit_path = task_dir / "02_audit_result.md"
            if audit_path.is_file():
                record_plugin_feedback_if_flagged(task_dir, "result_auditor", read_text_utf8(audit_path, lossy=True))
            if verdict == "STATUS: PASS":
                harvest_engineer_env_updates(scripts_dir, server_doc, target, bridge, ws_info)
                if getattr(args, "with_viz", False):
                    run_visual_designer_workflow(task_dir=task_dir, args=args, bridge=bridge, ws_info=ws_info)
                print_plugin_feedback_reminder(task_dir)
                return True, ""
            if verdict == "STATUS: ESCALATE_ARCHITECT":
                audit_txt = read_text_utf8(audit_path, lossy=True) if audit_path.is_file() else "(结果审核员未生成有效验收文件)"
                watch["phase"] = "ESCALATED_DATA_ANOMALY"
                save_watch_state(task_dir, watch)
                print("[生物学数据异常] 停止盲目重跑，移交架构师输出 03_escalation.md...", flush=True)
                run_agy_agent(
                    role="architect_diagnose",
                    model=getattr(args, "architect_model", MODEL_ARCHITECT),
                    thinking="high",
                    system_prompt_file=resolve_role_prompt_file(prompts_dir, "architect"),
                    instruction=(
                        "MODE = DIAGNOSE\n结果审核员发现真实生物学数据异常，请输出 03_escalation.md 供研究者拍板。\n\n"
                        f"=== 01_spec.md ===\n{spec_file.read_text(encoding='utf-8-sig')}\n\n"
                        f"=== 02_audit_result.md ===\n{audit_txt}"
                    ),
                    task_dir=task_dir,
                    agy_bin=args.agy_bin,
                    agy_mode=args.agy_mode,
                    expected_output_file=escalation_file,
                )
                if escalation_file.is_file():
                    record_plugin_feedback_if_flagged(task_dir, "architect_diagnose", read_text_utf8(escalation_file, lossy=True))
                update_project_map_on_escalation(task_dir, spec_file, project_map_path, "生物学数据异常")
                print(
                    f"\n[已交架构师诊断] 请勿在主对话手改 scripts/、直接上传脚本或绕开守护脚本提交作业。\n"
                    f"  - 若 {escalation_file.name} 判定为纯工程/代码问题，请直接运行:\n"
                    f"    python daemon_runner.py resume {task_dir} --skip-architect\n"
                    f"    （自动把架构师裁决喂给工程师 -> 实际环境 smoke_test -> 异构审核 -> 上锁提交）\n"
                    f"  - 若涉及科学契约变更或真实数据异常，请先与用户确认并更新 01_spec.md 后再 resume。",
                    flush=True,
                )
                print_plugin_feedback_reminder(task_dir)
                sys.exit(1)
            if verdict == "STATUS: RETRY_CODE":
                watch["phase"] = "AUDIT_RETRY"
                save_watch_state(task_dir, watch)
                print(f"[结果被打回] 第 {attempt_no} 轮未通过结果验收，打回工程师重修。", flush=True)
                audit_body = audit_path.read_text(encoding="utf-8-sig") if audit_path.is_file() else "(结果审核员未生成有效验收文件)"
                return False, f"程序退出码虽为 0，但结果未通过验收，请对照以下 02_audit_result.md 修复代码:\n{audit_body}"

            # AUDIT_ERROR 或任何无法识别的空/异常输出：严禁打回已通过审核的代码或重提作业
            watch["phase"] = "AUDIT_ERROR"
            save_watch_state(task_dir, watch)
            update_project_map_on_escalation(task_dir, spec_file, project_map_path, "结果审核异常 (AUDIT_ERROR)")
            print(
                f"\n[异常] {task_dir.name}: 结果审核员未返回有效裁决（verdict={verdict!r}），已置为 AUDIT_ERROR 并中止。\n"
                f"  - 作业已以 exit=0 完成且探针已保留，未打回已通过审核的代码，也不会重提集群作业。\n"
                f"  - 可检查 {audit_path} 与 {state_dir / 'probe_summary.txt'}，或直接运行以下命令仅重跑结果审核:\n"
                f"    python daemon_runner.py resume {task_dir}",
                flush=True,
            )
            print_plugin_feedback_reminder(task_dir)
            sys.exit(1)

        if is_resume and watch.get("phase") == "AUDIT_ERROR" and watch.get("receipt"):
            print("[断点续跑] 检测到上次仅结果审核异常 (AUDIT_ERROR)，直接复用探针重跑结果审核，不打回代码也不重提作业...", flush=True)
            cur_attempt = max(1, int(watch.get("attempt", 1)))
            verdict = harvest_and_audit(
                task_dir=task_dir,
                auditor_model=args.auditor_model,
                watch=watch,
                target=target,
                bridge=bridge,
                prompts_dir=prompts_dir,
                agy_bin=args.agy_bin,
                agy_mode=args.agy_mode,
                reuse_probe=True,
                project_map_path=project_map_path,
            )
            done_ok, retry_fb = _route_audit_verdict(verdict, cur_attempt)
            if done_ok:
                return
            start_attempt = cur_attempt + 1
            feedback_context = retry_fb

        if is_resume and watch.get("phase") in ("RUNNING", "UNKNOWN_NEEDS_CHECK") and watch.get("receipt"):
            print("[断点续跑] 检测到已提交的活动任务句柄，直接附着监控，不重复提交...")
            rc, log_summary = poll_active_job_loop(task_dir, watch, bridge, poll_sec)
            cur_attempt = max(1, int(watch.get("attempt", 1)))
            if rc == 0:
                verdict = harvest_and_audit(
                    task_dir=task_dir,
                    auditor_model=args.auditor_model,
                    watch=watch,
                    target=target,
                    bridge=bridge,
                    prompts_dir=prompts_dir,
                    agy_bin=args.agy_bin,
                    agy_mode=args.agy_mode,
                    project_map_path=project_map_path,
                )
                done_ok, retry_fb = _route_audit_verdict(verdict, cur_attempt)
                if done_ok:
                    return
                start_attempt = cur_attempt + 1
                feedback_context = retry_fb
            else:
                write_text_utf8_lf(state_dir / f"err_attempt_{cur_attempt}.log", log_summary)
                watch["phase"] = "EXEC_FAILED"
                save_watch_state(task_dir, watch)
                start_attempt = cur_attempt + 1
                feedback_context = f"上次运行非零退出，故障摘要已存至 state/err_attempt_{cur_attempt}.log:\n{log_summary}"

        # 主循环：编码 -> 实际环境 smoke_test -> 异构审核 -> SHA256 上锁 -> 提交执行 -> 探针结果验收
        for attempt in range(start_attempt, max_retries + 1):
            watch["attempt"] = attempt
            save_watch_state(task_dir, watch)
            print(
                f"\n================ 执行轮次 {attempt}/{max_retries} "
                f"[backend={target['backend']}, target={target['workspace']}] ================"
            )

            # 支持从 APPROVED 状态直接恢复提交（例如上次跑过 --dry-run）
            already_approved = False
            if is_resume and attempt == start_attempt and watch.get("phase") == "APPROVED" and hash_lock_file.is_file():
                cur_sha, per_file_sha = calc_scripts_sha256(scripts_dir)
                if cur_sha and cur_sha == hash_lock_file.read_text(encoding="utf-8-sig").strip():
                    print(f"[断点续跑] 复用已签发且哈希未变的 scripts/ (SHA256={cur_sha[:12]}...)")
                    already_approved = True

            if not already_approved:
                approved = False
                per_file_sha = {}
                smoke_file = state_dir / "smoke_test.md"
                smoke_nudge_used = False
                rev_round = 0
                smoke_retries = 0
                max_smoke_retries = max(4, max_static)
                eng_iter = 0
                max_eng_iters = max_static + max_smoke_retries
                while rev_round < max_static and eng_iter < max_eng_iters:
                    eng_iter += 1
                    watch["phase"] = "CODE_WRITING"
                    save_watch_state(task_dir, watch)

                    # Helium 默认固定 xhigh（禁用 high）；终轮死锁才升 Neon (high) 或可选 Carbon 救援
                    eng_model = args.engineer_model
                    if attempt == 1 and eng_iter == 1:
                        eng_thinking = AGY_EXHIGH_FLAG if _is_helium_model(eng_model) else "medium"
                    elif attempt >= max_retries and rev_round >= max_static - 1:
                        if getattr(args, "allow_carbon_rescue", False):
                            eng_model, eng_thinking = MODEL_CARBON_RESCUE, "high"
                        elif _is_helium_model(eng_model):
                            eng_model, eng_thinking = args.architect_model, "high"
                        else:
                            eng_thinking = "high"
                    else:
                        eng_thinking = AGY_EXHIGH_FLAG if _is_helium_model(eng_model) else "high"
                    eng_session_key = "engineer" if eng_model == args.engineer_model else None
                    if target["backend"] == "local":
                        smoke_req = (
                            f"交审前必在实际本地环境完成极小数据 smoke_test：请在 {state_dir / 'smoke_test'} 内按整洁固定结构"
                            "（inputs/ 放微型复用样本、outputs/ 放本次产出、run_smoke.py/ps1/sh 作复用入口）"
                            "运行并验证路径、文件读写、分隔符/表头/ID 匹配与输出格式（严禁放进 scripts/ 或正式 results/）。"
                            "通过后保留 state/smoke_test/ 方便后续复测（覆盖 outputs/ 并清理多余废弃副本，不要越堆越乱），"
                            f"并写入 {smoke_file}（首行 STATUS: PASS 或 STATUS: FAIL，40 行内）。"
                        )
                    else:
                        smoke_req = (
                            f"交审前必在远端实际运行环境完成极小数据 smoke_test（严禁只用本地部分测试冒充 PASS）："
                            f"请在 {state_dir / 'smoke_test'} 内按整洁固定结构（inputs/ 放微型复用样本、outputs/ 放产出、run_smoke.sh 作复用入口）"
                            "编写可直接上机运行的 run_smoke.sh（以远端任务根目录为 cwd，调用 ./scripts/...、./smoke_test/inputs/...、./smoke_test/outputs/... "
                            "及 servers/*.md 中真实工具绝对路径；前 30 行含 set -euo pipefail，UTF-8 无 BOM + LF，严禁 #SBATCH/#PBS/sbatch/qsub/conda activate/|| true/2>/dev/null；"
                            "严禁放进 scripts/ 或正式 results/）。保留 state/smoke_test/ 方便复测，在 "
                            f"{smoke_file} 首行写 STATUS: PENDING_REMOTE 并简述测试项；随后由 daemon_runner.py 自动上传至远端计算节点/服务器执行并回写结果。"
                        )
                    run_agy_agent(
                        role="engineer",
                        model=eng_model,
                        thinking=eng_thinking,
                        system_prompt_file=resolve_role_prompt_file(prompts_dir, "engineer"),
                        instruction=(
                            f"目标执行后端: BACKEND={target['backend']} (LRW_ROUTE={target['lrw_route']})\n"
                            f"环境档案文件: {server_doc}\n"
                            f"修改背景与要求:\n{feedback_context}\n\n"
                            f"{smoke_req}\n\n"
                            f"=== 01_spec.md ===\n{spec_file.read_text(encoding='utf-8-sig')}"
                        ),
                        delta_instruction=(
                            f"【续聊增量返工 | attempt={attempt}, iter={eng_iter}, review_round={rev_round}】\n"
                            f"后端: BACKEND={target['backend']} (LRW_ROUTE={target['lrw_route']})\n"
                            f"修改背景与要求:\n{feedback_context}\n\n"
                            f"锚点路径（若历史已压缩请先回读）: spec={spec_file} | scripts={scripts_dir} | env={server_doc} | smoke={smoke_file}"
                        ),
                        session_key=eng_session_key,
                        watch=watch,
                        task_dir=task_dir,
                        agy_bin=args.agy_bin,
                        agy_mode=args.agy_mode,
                    )

                    pre_hash, per_file_sha = calc_scripts_sha256(scripts_dir)
                    if not pre_hash:
                        feedback_context = "错误：scripts/ 下未检测到任何脚本文件，请在 scripts/ 下写入代码。"
                        smoke_retries += 1
                        if smoke_retries >= max_smoke_retries:
                            break
                        continue

                    # 实际运行环境 smoke_test（失败独立计入 smoke_retries，不挤压正式代码审核轮次）
                    smoke_state = "pass"
                    if target["backend"] == "local":
                        smoke_state, smoke_err = check_engineer_smoke_test(smoke_file, scripts_dir)
                        if smoke_state == "fail":
                            smoke_retries += 1
                            print(f"[自测拦截] 本地 smoke_test 未通过 ({smoke_retries}/{max_smoke_retries})，直接打回工程师修复。")
                            feedback_context = smoke_err or "smoke_test 未通过，请修复后重跑。"
                            if smoke_retries >= max_smoke_retries:
                                break
                            continue
                        if smoke_state in ("missing", "stale") and not smoke_nudge_used and smoke_retries < max_smoke_retries:
                            smoke_nudge_used = True
                            smoke_retries += 1
                            print(f"[自测拦截] 本地 smoke_test 状态={smoke_state} ({smoke_retries}/{max_smoke_retries})，打回工程师补跑极小数据测试。")
                            feedback_context = smoke_err or "请在实际本地环境补跑极小数据 smoke_test 并写入 state/smoke_test.md。"
                            continue
                        if smoke_state in ("missing", "stale"):
                            print(f"[自测告警] 本地 smoke_test 仍为 {smoke_state}，继续交审并在审核上下文显式标注。", flush=True)
                    else:
                        smoke_sh = state_dir / "smoke_test" / "run_smoke.sh"
                        if not smoke_sh.is_file():
                            smoke_retries += 1
                            print(f"[自测拦截] 缺少 state/smoke_test/run_smoke.sh ({smoke_retries}/{max_smoke_retries})，打回工程师补写远端冒烟脚本。")
                            feedback_context = (
                                "BACKEND=lrw 下 smoke_test 必须在远端实际运行环境执行，请在 state/smoke_test/run_smoke.sh 中编写极小数据冒烟测试脚本"
                                "（使用 ./scripts/...、./smoke_test/inputs/...、./smoke_test/outputs/... 与 servers/*.md 中的真实工具绝对路径；严禁放进 scripts/ 或正式 results/）。"
                            )
                            if smoke_retries >= max_smoke_retries:
                                break
                            continue
                        if getattr(args, "dry_run", False):
                            smoke_state = "dry_run"
                            write_text_utf8_lf(
                                smoke_file,
                                "STATUS: PENDING_REMOTE\n- [Dry-Run] 已检测到 run_smoke.sh，按 --dry-run 未连接远端执行。\n",
                            )
                            print("[Dry-Run] 已跳过远端 smoke_test 实际执行。", flush=True)
                        else:
                            assert bridge is not None
                            smoke_ok, smoke_report = run_remote_smoke_test(bridge, ws_info, task_dir, target, smoke_file)
                            if not smoke_ok:
                                smoke_retries += 1
                                print(f"[远端自测拦截] 远端实际环境 smoke_test 未通过 ({smoke_retries}/{max_smoke_retries})，直接打回工程师修复。")
                                feedback_context = (
                                    f"远端实际运行环境 smoke_test 失败（第 {smoke_retries}/{max_smoke_retries} 次），请结合以下真实日志修复脚本或 smoke_test 后重提交:\n"
                                    f"{smoke_report}"
                                )
                                if smoke_retries >= max_smoke_retries:
                                    break
                                continue

                    if smoke_file.is_file():
                        record_plugin_feedback_if_flagged(task_dir, "engineer", read_text_utf8(smoke_file, lossy=True))

                    # 实际运行环境 smoke_test 通过后，提前把脚本顶部实测可用的 _BIN/_EXEC 路径沉淀进 servers/*.md，避免审码红线 1 误报
                    if smoke_state == "pass":
                        try:
                            harvest_engineer_env_updates(scripts_dir, server_doc, target, bridge, ws_info)
                        except Exception as exc:
                            print(f"[环境自维护告警] smoke_test 后回写环境档案失败（已忽略，不影响审码）: {exc}", flush=True)

                    # 首轮全量独立审码 + 返工增量复审（仅传相关环境子集与带行号源码，严禁审码员重复 read_file）
                    rev_round += 1
                    watch["phase"] = "CODE_REVIEWING"
                    save_watch_state(task_dir, watch)
                    smoke_context = (
                        read_text_utf8(smoke_file, lossy=True).strip()
                        if smoke_file.is_file()
                        else "(未生成 state/smoke_test.md)"
                    )
                    if smoke_state == "stale":
                        smoke_context = f"[注意：该记录早于 scripts/ 最新修改]\n{smoke_context}"
                    smoke_script_block = format_smoke_script_excerpt(state_dir, max_lines=180)
                    smoke_full_context = f"{smoke_context}\n\n{smoke_script_block}" if smoke_script_block else smoke_context

                    prev_review_text = read_text_utf8(review_code_file, lossy=True) if review_code_file.is_file() else ""
                    baseline = load_review_baseline(state_dir)
                    inc_pack = (
                        build_incremental_review_pack(
                            spec_file=spec_file,
                            scripts_dir=scripts_dir,
                            baseline_files=baseline["files"],
                            prev_review_text=prev_review_text,
                            smoke_context=smoke_full_context,
                            server_doc=server_doc,
                            target_backend=target["backend"],
                            attempt=attempt,
                            rev_round=rev_round,
                        )
                        if baseline is not None
                        else None
                    )
                    use_incremental = bool(inc_pack and inc_pack["use_incremental"])
                    # 默认使用 medium 审码省额度提速；仅在运行/验收打回重修 (attempt>=2) 或静态审码第 3 轮起 (rev_round>=3) 自动升 high
                    rev_thinking = "high" if (attempt >= 2 or rev_round >= 3) else "medium"

                    if use_incremental:
                        assert inc_pack is not None
                        rev_instruction = inc_pack["fallback_instruction"]
                        rev_delta: str | None = inc_pack["delta_instruction"]
                        print(
                            f"[增量代码审核] 变更 {inc_pack['changed_lines']} 行 | "
                            f"改动文件 {len(inc_pack['changed_files'])} 个 | "
                            f"未改动 {len(inc_pack['unchanged_files'])} 个 | tier={rev_thinking}",
                            flush=True,
                        )
                    else:
                        packed_review = pack_files_for_single_turn_review(spec_file, scripts_dir)
                        srv_excerpt = extract_relevant_server_doc(server_doc, packed_review + "\n" + smoke_full_context)
                        rev_instruction = (
                            f"目标后端: BACKEND={target['backend']}\n"
                            "【重要省额度提示】下方已完整内联 01_spec.md、本任务相关环境路径、smoke_test 记录/脚本以及全部 scripts/* 带行号源码。"
                            "严禁对已内联文件再次调用 read_file 或 shell 重复读取！请尽量在 1～2 轮内直接输出最终裁决。\n\n"
                            f"=== 环境档案摘要 ({server_doc.name}) ===\n{srv_excerpt}\n\n"
                            f"=== 工程师极小数据 smoke_test 记录与脚本 ===\n{smoke_full_context}\n\n"
                            + packed_review
                        )
                        if baseline is None:
                            # 真正的首轮全量审码：清掉遗留旧会话，确保首轮独立无锚定
                            convs = watch.get("conversations")
                            if isinstance(convs, dict) and "code_reviewer" in convs:
                                convs.pop("code_reviewer", None)
                                save_watch_state(task_dir, watch)
                            rev_delta = None
                        else:
                            # 大改/新增核心入口：保留同任务热审核会话以复用系统提示词 + 01_spec.md + 环境档案缓存，同时全量审视最新 scripts/
                            rev_delta = (
                                f"【全量复审（大改/新增核心入口，续用缓存上下文） | attempt={attempt}, review_round={rev_round} | BACKEND={target['backend']}】\n"
                                "本轮 scripts/ 改动幅度较大或新增了核心入口脚本。请基于本会话已有的 01_spec.md 与环境档案，"
                                "直接审视下方已内联的最新全量 scripts/ 与最新 smoke_test（严禁重复 read_file 已内联文件），尽量 1～2 轮输出最终裁决。\n"
                                "首行仍必须严格输出 `STATUS: APPROVED` 或 `STATUS: REJECTED`。\n\n"
                                f"=== 最新工程师 smoke_test 记录与脚本 ===\n{smoke_full_context}\n\n"
                                + pack_scripts_only_for_review(scripts_dir)
                                + f"\n\n锚点路径（如需核实上下文）: spec={spec_file} | env={server_doc} | scripts={scripts_dir}"
                            )
                            print(
                                f"[全量复审(复用缓存)] 改动幅度较大（changed={inc_pack['changed_lines'] if inc_pack else 0} 行），"
                                f"保留热审核会话复用 spec/env 缓存并重审全量 scripts/ | tier={rev_thinking}",
                                flush=True,
                            )

                    status_line = ""
                    for rev_try in (1, 2):
                        review_code_file.unlink(missing_ok=True)
                        if rev_try == 1:
                            call_instr, call_delta = rev_instruction, rev_delta
                        else:
                            convs = watch.get("conversations")
                            if isinstance(convs, dict) and "code_reviewer" in convs:
                                convs.pop("code_reviewer", None)
                                save_watch_state(task_dir, watch)
                            call_instr = (
                                "【格式重试提醒】你上一轮未输出有效裁决（缺少首行 STATUS: APPROVED 或 STATUS: REJECTED）。"
                                "本次第一行必须严格输出 `STATUS: APPROVED` 或 `STATUS: REJECTED`。\n\n"
                                + rev_instruction
                            )
                            call_delta = None
                        run_agy_agent(
                            role="code_reviewer",
                            model=args.reviewer_model,
                            thinking=rev_thinking,
                            system_prompt_file=resolve_role_prompt_file(prompts_dir, "code_reviewer"),
                            instruction=call_instr,
                            delta_instruction=call_delta,
                            session_key="code_reviewer",
                            watch=watch,
                            task_dir=task_dir,
                            agy_bin=args.agy_bin,
                            agy_mode=args.agy_mode,
                            expected_output_file=review_code_file,
                        )
                        status_line = read_first_status_line(review_code_file)
                        if status_line in ("STATUS: APPROVED", "STATUS: REJECTED"):
                            break
                        if rev_try == 1:
                            print(
                                f"[代码审核重试] 审核员第 1 次未生成有效 STATUS 裁决（解析到 {status_line!r}），仅重跑审核员一次...",
                                flush=True,
                            )

                    post_hash, per_file_sha = calc_scripts_sha256(scripts_dir)
                    if review_code_file.is_file():
                        record_plugin_feedback_if_flagged(task_dir, "code_reviewer", read_text_utf8(review_code_file, lossy=True))
                    if status_line in ("STATUS: APPROVED", "STATUS: REJECTED"):
                        save_review_baseline(
                            state_dir,
                            scripts_dir,
                            sha256=post_hash,
                            attempt=attempt,
                            rev_round=rev_round,
                        )
                    if post_hash == pre_hash and status_line == "STATUS: APPROVED":
                        write_text_utf8_lf(hash_lock_file, post_hash)
                        watch["phase"] = "APPROVED"
                        watch["approved_sha256"] = post_hash
                        watch["per_file_sha256"] = per_file_sha
                        save_watch_state(task_dir, watch)
                        approved = True
                        print(f"[代码签发通过] SHA256={post_hash[:12]}...")
                        break

                    if post_hash != pre_hash and status_line == "STATUS: APPROVED":
                        feedback_context = (
                            f"代码审核期间检测到 scripts/ 哈希发生变化（pre={pre_hash[:12]} vs post={post_hash[:12]}），"
                            "为保证签发锁一致性已打回重审，请确认 scripts/ 定稿后重新提交。"
                        )
                    else:
                        feedback_context = (
                            f"代码审核未通过（第 {rev_round} 次），请按以下审核意见逐条修改:\n"
                            f"{review_code_file.read_text(encoding='utf-8-sig') if review_code_file.is_file() else '(审核员未生成有效审核文件，请检查脚本并重试)'}"
                        )

                if not approved:
                    watch["phase"] = "ESCALATED_STATIC_REVIEW"
                    save_watch_state(task_dir, watch)
                    rev_txt = read_text_utf8(review_code_file, lossy=True) if review_code_file.is_file() else f"(未生成 state/review_code.md；最后一次反馈：{feedback_context[:1500]})"
                    run_agy_agent(
                        role="architect_diagnose",
                        model=getattr(args, "architect_model", MODEL_ARCHITECT),
                        thinking="high",
                        system_prompt_file=resolve_role_prompt_file(prompts_dir, "architect"),
                        instruction=(
                            "MODE = DIAGNOSE\n脚本连续多次未通过静态代码审核或前置自测，请读取以下记录诊断是否方案冲突，输出 03_escalation.md。\n\n"
                            f"=== 01_spec.md ===\n{spec_file.read_text(encoding='utf-8-sig')}\n\n"
                            f"=== state/review_code.md ===\n{rev_txt}"
                        ),
                        task_dir=task_dir,
                        agy_bin=args.agy_bin,
                        agy_mode=args.agy_mode,
                        expected_output_file=escalation_file,
                    )
                    if escalation_file.is_file():
                        record_plugin_feedback_if_flagged(task_dir, "architect_diagnose", read_text_utf8(escalation_file, lossy=True))
                    update_project_map_on_escalation(task_dir, spec_file, project_map_path, "静态代码审核或自测超限")
                    print(
                        f"\n[已交架构师诊断] 请勿在主对话手改 scripts/、直接上传脚本或绕开守护脚本提交作业。\n"
                        f"  - 若 {escalation_file.name} 判定为纯工程/代码问题，请直接运行:\n"
                        f"    python daemon_runner.py resume {task_dir} --skip-architect\n"
                        f"    （自动把架构师裁决喂给工程师 -> 实际环境 smoke_test -> 异构审核 -> 上锁提交）\n"
                        f"  - 若涉及科学契约变更或真实数据异常，请先与用户确认并更新 01_spec.md 后再 resume。",
                        flush=True,
                    )
                    print_plugin_feedback_reminder(task_dir)
                    sys.exit(1)

            # Dry-run 到此安全结束
            if getattr(args, "dry_run", False):
                print(f"[Dry-Run 完成] 脚本已通过异构审核并上锁: {hash_lock_file}")
                return

            # 提交前二次校验哈希锁
            now_sha, per_file_sha = calc_scripts_sha256(scripts_dir)
            locked_sha = hash_lock_file.read_text(encoding="utf-8-sig").strip()
            if now_sha != locked_sha:
                raise RuntimeError("安全拦截：scripts/ 内容与签发 SHA256 不一致，拒绝启动执行！")

            # 启动本地或远程任务
            if target["backend"] == "local":
                receipt = launch_local_job(task_dir, target)
            else:
                assert bridge is not None
                if target["lrw_route"] == "array":
                    receipt = launch_lrw_array_job(bridge, ws_info, task_dir, target, per_file_sha)
                else:
                    receipt = launch_lrw_job(bridge, ws_info, task_dir, target, per_file_sha, watch=watch)

            watch["phase"] = "RUNNING"
            watch["receipt"] = receipt
            save_watch_state(task_dir, watch)

            # 阻塞轮询直至完成
            rc, log_summary = poll_active_job_loop(task_dir, watch, bridge, poll_sec)
            if rc != 0:
                err_log_file = state_dir / f"err_attempt_{attempt}.log"
                write_text_utf8_lf(err_log_file, log_summary)
                watch["phase"] = "EXEC_FAILED"
                save_watch_state(task_dir, watch)
                print(f"[运行失败] 第 {attempt} 轮非零退出 (rc={rc})，去噪日志已存至 {err_log_file.name}")
                if attempt == max_retries:
                    break
                feedback_context = (
                    f"第 {attempt} 次运行非零退出，请根据以下去噪日志与故障签名定位修复（严禁吞错绕过）:\n{log_summary}"
                )
                continue

            # 零退出码 -> 探针体检与结果审核
            verdict = harvest_and_audit(
                task_dir=task_dir,
                auditor_model=args.auditor_model,
                watch=watch,
                target=target,
                bridge=bridge,
                prompts_dir=prompts_dir,
                agy_bin=args.agy_bin,
                agy_mode=args.agy_mode,
                project_map_path=project_map_path,
            )
            done_ok, retry_fb = _route_audit_verdict(verdict, attempt)
            if done_ok:
                return
            feedback_context = retry_fb

        # 超出最大重试次数触发熔断
        watch["phase"] = "CIRCUIT_BROKEN"
        save_watch_state(task_dir, watch)
        print("[触发熔断] 已达最大执行/验收重试上限，唤醒架构师汇总诊断...")
        diag_sections: list[str] = [f"=== 01_spec.md ===\n{spec_file.read_text(encoding='utf-8-sig')}"]
        audit_file = task_dir / "02_audit_result.md"
        if audit_file.is_file():
            diag_sections.append(f"=== 02_audit_result.md ===\n{read_text_utf8(audit_file, lossy=True).strip()}")
        probe_file = state_dir / "probe_summary.txt"
        if probe_file.is_file():
            probe_body = read_text_utf8(probe_file, lossy=True).strip()
            if len(probe_body) > 8000:
                probe_body = probe_body[:8000] + "\n... [probe_summary.txt 已截断至 8000 字符] ..."
            diag_sections.append(f"=== state/probe_summary.txt ===\n{probe_body}")
        for p in sorted(state_dir.glob("err_attempt_*.log")):
            diag_sections.append(f"=== {p.name} ===\n{read_text_utf8(p, lossy=True).strip()}")
        diag_context = "\n\n".join(diag_sections)
        run_agy_agent(
            role="architect_diagnose",
            model=getattr(args, "architect_model", MODEL_ARCHITECT),
            thinking="high",
            system_prompt_file=resolve_role_prompt_file(prompts_dir, "architect"),
            instruction=(
                f"MODE = DIAGNOSE\n连续 {max_retries} 次执行或结果验收失败触发熔断，请综合报错与审核记录输出 03_escalation.md。\n\n"
                f"{diag_context}"
            ),
            task_dir=task_dir,
            agy_bin=args.agy_bin,
            agy_mode=args.agy_mode,
            expected_output_file=escalation_file,
        )
        if escalation_file.is_file():
            record_plugin_feedback_if_flagged(task_dir, "architect_diagnose", read_text_utf8(escalation_file, lossy=True))
        update_project_map_on_escalation(task_dir, spec_file, project_map_path, "熔断 (CIRCUIT_BROKEN)")
        print_plugin_feedback_reminder(task_dir)
        sys.exit(1)
      finally:
        if bridge is not None:
            bridge.close()
