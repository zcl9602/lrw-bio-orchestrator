"""总览多任务远程服务器实时状态汇总与代码结构化摘要入口。"""

from __future__ import annotations

import os
from pathlib import Path

from .agy_client import run_agy_agent
from .core import (
    discover_lrw_mcp_binary,
    read_text_utf8,
    resolve_dir_default,
    resolve_role_prompt_file,
    write_text_utf8_lf,
)
from .mcp_bridge import LrwMcpBridge
from .panel_code_digest import (
    analyze_custom_scripts_semantic,
    build_final_code_view_cached as build_final_code_view,
    extract_core_tool_commands,
)
from .project_map import load_project_map_excerpt
from .recon_brief import probe_live_task_snapshot
from .state import (
    build_effective_target,
    load_watch_state,
    parse_spec_header,
)

__all__ = [
    "analyze_custom_scripts_semantic",
    "build_final_code_view",
    "extract_core_tool_commands",
    "run_overview_multi_task_brief",
]


def run_overview_multi_task_brief(
    *,
    running_tasks: list[Path],
    proj_root: Path,
    question: str,
    prompts_dir: Path | None = None,
    mcp_bin: str | None = None,
    agy_bin: str = "agy",
    allow_login: bool = False,
) -> Path:
    """对总览下全部正在运行（或当前项目内）的任务一次性连接远程服务器探查实时进展，生成总览状态总结。"""
    eff_prompts = resolve_dir_default(str(prompts_dir) if prompts_dir else None, "prompts")
    pm_path = proj_root / "PROJECT_MAP.md"
    pm_txt = load_project_map_excerpt(pm_path, max_chars=2400) if pm_path.is_file() else ""

    task_snapshots: list[str] = []
    has_lrw = any(load_watch_state(td).get("receipt", {}).get("backend") == "lrw" for td in running_tasks)
    eff_mcp = discover_lrw_mcp_binary(mcp_bin)

    def _collect_all(br: LrwMcpBridge | None) -> None:
        for td in running_tasks[:8]:
            w = load_watch_state(td)
            sf = td / "01_spec.md"
            smeta = parse_spec_header(sf) if sf.is_file() else {}
            tgt = build_effective_target(td, smeta, {}, w.get("target"))
            live = probe_live_task_snapshot(
                td,
                w,
                tgt,
                mcp_bin=eff_mcp,
                allow_login=allow_login,
                bridge=br,
            )
            spec_goal = "\n".join(read_text_utf8(sf, lossy=True).splitlines()[:18]) if sf.is_file() else ""
            task_snapshots.append(
                f"### 子任务 {td.name} (phase={w.get('phase')}, attempt={w.get('attempt', 0)})\n"
                + (f"目标摘要:\n{spec_goal}\n" if spec_goal else "")
                + f"远程/本地实时探查:\n{live or '(尚无活跃运行句柄)'}"
            )

    if has_lrw and eff_mcp:
        try:
            with LrwMcpBridge(eff_mcp) as bridge:
                _collect_all(bridge)
        except Exception:
            _collect_all(None)
    else:
        _collect_all(None)

    anchor_dir = running_tasks[0]
    out_file = anchor_dir / "state" / "overview_brief.md"
    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.unlink(missing_ok=True)

    prompt = (
        f"当前共有 {len(running_tasks)} 个任务处于总览监控范围。请基于下方从远程/本地服务器实时拉取的各任务状态、调度队列与产出文件快照，"
        "用直白简洁的中文（总计 12～22 行）汇总：\n"
        "1. **各正在运行任务的实时进展**：逐个点明每个任务目前跑到哪一步、子任务/节点状态、已生成哪些中间或结果文件，有无报错风险；\n"
        "2. **整体推进判断**：哪些即将完成、是否存在阻塞；\n"
        + (f"3. **针对用户提问**：{question.strip()}\n" if question.strip() else "")
        + "（严禁调用任何工具重复读盘，严禁编造未出现的数字。）\n\n"
        + (f"{pm_txt}\n\n" if pm_txt else "")
        + "\n\n".join(task_snapshots)
    )
    eff_agy = os.environ.get("AGY_BIN") or agy_bin
    raw = run_agy_agent(
        role="result_briefer",
        model="helium",
        thinking="low",
        system_prompt_file=resolve_role_prompt_file(eff_prompts, "result_auditor"),
        instruction=prompt,
        task_dir=anchor_dir,
        agy_bin=eff_agy,
        agy_mode="stdin",
        expected_output_file=out_file,
        quiet=True,
    )
    if raw.strip() and not out_file.is_file():
        write_text_utf8_lf(out_file, raw.strip() + "\n")
    proj_cache = proj_root / ".lrw_overview_brief.md"
    if out_file.is_file():
        try:
            write_text_utf8_lf(proj_cache, read_text_utf8(out_file, lossy=True))
        except Exception:
            pass
    return out_file
