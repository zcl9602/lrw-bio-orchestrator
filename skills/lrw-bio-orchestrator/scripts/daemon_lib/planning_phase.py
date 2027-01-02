"""Step 1 架构师立项定界、环境与数据自动补探（NEED_ENV_PROBE / NEED_DATA_RECON）及多轮争辩 / Co-PI 预审子流程。"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any, Callable

from .agy_client import read_first_status_line
from .co_pi import is_stage2_method_draft, run_co_pi_blueprint_review
from .core import (
    DEFAULT_MAX_CO_PI_ROUNDS,
    MODEL_ARCHITECT,
    MODEL_CO_PI,
    MODEL_ENGINEER_BASE,
    now_iso,
    read_text_utf8,
    resolve_role_prompt_file,
    write_text_utf8_lf,
)
from .env_probe import build_architect_env_index, parse_need_env_probe
from .project_map import load_project_map_excerpt, sync_method_draft_file
from .recon_brief import load_data_recon_block, parse_need_data_recon, run_engineer_recon
from .state import resolve_server_doc_path, save_watch_state

if TYPE_CHECKING:
    import argparse
    from pathlib import Path
    from .mcp_bridge import LrwMcpBridge


def _resolve_probe_target(
    *,
    pre_backend: str | None,
    pre_ws: str | None,
    req_file: Path,
    args: argparse.Namespace,
    bridge: LrwMcpBridge | None,
    ws_info: dict[str, Any],
    bridge_cls: Any,
) -> tuple[str, LrwMcpBridge | None, dict[str, Any], str | None]:
    eff_backend = pre_backend
    eff_ws = pre_ws
    if not eff_backend and not eff_ws and req_file.is_file():
        req_txt = read_text_utf8(req_file, lossy=True)
        if "lrw" in req_txt.lower():
            m_ws = re.search(r"lrw\s*[（(]\s*([A-Za-z0-9_.-]+)\s*[)）]", req_txt, re.I)
            if m_ws:
                eff_backend = "lrw"
                eff_ws = m_ws.group(1)
    if eff_backend == "lrw" or eff_ws:
        if bridge is None:
            bridge = bridge_cls(args.mcp_bin)
        if not ws_info and eff_ws:
            ws_info = bridge.ensure_workspace_ready(str(eff_ws), allow_login_popup=True)
        if not ws_info:
            all_ws = bridge.list_workspaces_detailed()
            if len(all_ws) == 1:
                ws_info = bridge.ensure_workspace_ready(
                    str(all_ws[0].get("name") or all_ws[0].get("workspace_id")),
                    allow_login_popup=True,
                )
            else:
                if not all_ws:
                    raise RuntimeError(
                        "环境补探失败：未注册任何 lrworkspace 远程工作区；请先注册工作区或通过 `--workspace <名称>` 显式指定。"
                    )
                avail = ", ".join(str(w.get("name") or w.get("workspace_id")) for w in all_ws)
                raise RuntimeError(
                    f"环境补探失败：检测到多个远程工作区 ({avail}) 且未明确唯一工作区；请通过 `--workspace <名称>` 显式指定。"
                )
        return ("lrw", bridge, ws_info, eff_ws)
    return ("local", bridge, ws_info, eff_ws)


def run_planning_and_debate_phase(
    *,
    task_dir: Path,
    args: argparse.Namespace,
    prompts_dir: Path,
    servers_dir: Path,
    spec_file: Path,
    req_file: Path,
    project_map_path: Path,
    cli_overrides: dict[str, Any],
    watch: dict[str, Any],
    bridge: LrwMcpBridge | None,
    ws_info: dict[str, Any],
    pre_backend: str | None,
    pre_ws: str | None,
    local_doc_default: Path,
    agent_runner: Callable[..., str],
    auto_probe_local_fn: Callable[..., Any],
    auto_probe_lrw_fn: Callable[..., Any],
    bridge_cls: Any,
    stdin_obj: Any,
    input_fn: Callable[[str], str] = input,
) -> tuple[bool, LrwMcpBridge | None, dict[str, Any]]:
    """
    执行 Step 1 架构师立项与多轮争辩：
    - 返回 (should_continue, bridge, ws_info)；当进入 DEBATING 等待用户 CLI 回应时返回 (False, bridge, ws_info)。
    """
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
            recon_txt = load_data_recon_block(task_dir)
            recon_block = f"\n\n{recon_txt}" if recon_txt else ""

            watch["phase"] = "PLANNING"
            save_watch_state(task_dir, watch)

            agent_runner(
                role="architect_plan",
                model=getattr(args, "architect_model", MODEL_ARCHITECT),
                thinking="high",
                system_prompt_file=resolve_role_prompt_file(prompts_dir, "architect"),
                instruction=(
                    f"MODE = PLAN (探测轮次 {probe_round}/3)\n{hint_block}\n\n"
                    f"=== 00_request.md ===\n{req_file.read_text(encoding='utf-8-sig')}{pm_block}{recon_block}\n\n"
                    f"{docs_text}"
                ),
                delta_instruction=(
                    f"MODE = PLAN (补探完成，第 {probe_round}/3 轮)\n"
                    f"已按你的请求更新环境索引或数据探路报告（原始需求见 {req_file}）：\n{docs_text}{recon_block}"
                ) if probe_round > 1 else None,
                session_key="architect",
                watch=watch,
                task_dir=task_dir,
                agy_bin=args.agy_bin,
                agy_mode=args.agy_mode,
                expected_output_file=spec_file,
            )

            cur_spec_txt = spec_file.read_text(encoding="utf-8-sig") if spec_file.is_file() else ""
            probe_req = parse_need_env_probe(cur_spec_txt) if cur_spec_txt else None
            recon_req = parse_need_data_recon(cur_spec_txt) if (cur_spec_txt and not probe_req) else None
            if (not probe_req and not recon_req) or probe_round == 3:
                break

            spec_file.unlink(missing_ok=True)
            try:
                eff_mode, bridge, ws_info, eff_ws = _resolve_probe_target(
                    pre_backend=pre_backend,
                    pre_ws=pre_ws,
                    req_file=req_file,
                    args=args,
                    bridge=bridge,
                    ws_info=ws_info,
                    bridge_cls=bridge_cls,
                )
            except Exception:
                spec_file.unlink(missing_ok=True)
                raise

            if probe_req:
                req_tools, req_paths = probe_req
                print(f"[架构师自主环境补探] 自动上机核查软件={req_tools}, 路径={req_paths} ...")
                if eff_mode == "lrw":
                    ws_doc_name = cli_overrides.get("server_doc") or str(ws_info.get("name") or eff_ws or "hpc_lrw")
                    rdoc = resolve_server_doc_path(servers_dir, ws_doc_name, "lrw")
                    auto_probe_lrw_fn(bridge, ws_info, rdoc, extra_tools=req_tools, extra_paths=req_paths)
                else:
                    auto_probe_local_fn(local_doc_default, extra_tools=req_tools, extra_paths=req_paths)
            elif recon_req:
                r_paths, r_questions = recon_req
                print(f"[架构师委托工程师数据探路] paths={r_paths} | questions={r_questions} ...", flush=True)
                run_engineer_recon(
                    task_dir=task_dir,
                    prompts_dir=prompts_dir,
                    backend=eff_mode,
                    engineer_model=getattr(args, "engineer_model", MODEL_ENGINEER_BASE),
                    agy_bin=args.agy_bin,
                    agy_mode=args.agy_mode,
                    watch=watch,
                    bridge=bridge,
                    ws_info=ws_info,
                    extra_paths=r_paths,
                    focus_questions=r_questions,
                )

        if spec_file.is_file():
            final_txt = spec_file.read_text(encoding="utf-8-sig")
            leftover_probe = parse_need_env_probe(final_txt)
            if leftover_probe:
                spec_file.unlink(missing_ok=True)
                raise RuntimeError(
                    f"架构师连续 3 轮环境补探后仍输出 NEED_ENV_PROBE (tools={leftover_probe[0]}, paths={leftover_probe[1]})；"
                    "已清理占位 01_spec.md。请先运行 `daemon_runner.py probe-env`（远程请带 `--workspace <名称>`）核实环境后再试。"
                )
            leftover_recon = parse_need_data_recon(final_txt)
            if leftover_recon:
                spec_file.unlink(missing_ok=True)
                raise RuntimeError(
                    f"架构师连续补探后仍输出 NEED_DATA_RECON (paths={leftover_recon[0]})；"
                    "已清理占位 01_spec.md。请先运行 `daemon_runner.py recon` 核实数据路径后再试。"
                )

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
            recon_cp = load_data_recon_block(task_dir)
            extra_cp = "".join(f"\n\n{blk}" for blk in (pm_cp, recon_cp) if blk)
            req_cp = req_file.read_text(encoding="utf-8-sig") if req_file.is_file() else ""
            arch_challenge, _ = run_co_pi_blueprint_review(
                task_dir=task_dir,
                draft_text=arch_challenge,
                req_text=req_cp,
                debate_text=prev_debate,
                docs_text=docs_cp,
                hint_block=hint_cp,
                pm_block=extra_cp,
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
        if not (getattr(args, "interactive", False) and stdin_obj.isatty()):
            print(
                f"[等待你的回应/反驳] 完整质疑已写入: {debate_file}\n"
                f"  - 直接回应或反驳架构师: python daemon_runner.py debate {task_dir} -m \"你的理由或反驳依据\"\n"
                f"  - 知晓风险强制按原方案推进: python daemon_runner.py debate {task_dir} -m \"已知风险坚持执行\" --force-accept-risk"
            )
            return (False, bridge, ws_info)

        user_reply = input_fn("\n请输入你的回应/反驳理由（直接回车暂停退出，输入 FORCE: 开头表示知晓风险强制立项）: ").strip()
        if not user_reply:
            print(f"[已暂停] 稍后可通过 `python daemon_runner.py debate {task_dir} -m \"...\"` 继续争辩。")
            return (False, bridge, ws_info)
        force_flag = user_reply.upper().startswith("FORCE:")
        reply_block = (
            f"\n## [研究者回应 @ {now_iso()}]"
            + (" (研究者已声明知晓风险，要求备案异议后强制立项)" if force_flag else "")
            + f"\n{user_reply}\n"
        )
        write_text_utf8_lf(debate_file, debate_file.read_text(encoding="utf-8-sig") + reply_block)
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
        recon_txt = load_data_recon_block(task_dir)
        extra_blk = "".join(f"\n\n{blk}" for blk in (pm_excerpt, recon_txt) if blk)
        agent_runner(
            role="architect_debate",
            model=args.architect_model,
            thinking="high",
            system_prompt_file=resolve_role_prompt_file(prompts_dir, "architect"),
            instruction=(
                "MODE = PLAN\n"
                + debate_goal_note
                + f"命令行约束:\n{hint_block}\n\n"
                + f"=== 00_request.md ===\n{req_file.read_text(encoding='utf-8-sig')}{extra_blk}\n\n"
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

    return (True, bridge, ws_info)
