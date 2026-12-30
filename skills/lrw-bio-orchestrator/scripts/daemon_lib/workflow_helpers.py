"""交互式路由菜单、确定性归档 README、作业轮询与收获终审辅助函数。"""

from __future__ import annotations

import time
from pathlib import Path

from .agy_client import read_first_status_line, run_agy_agent
from .backends import fetch_remote_probe, query_local_job_once, query_lrw_job_once
from .core import (
    MODEL_RESULT_AUDITOR,
    discover_lrw_mcp_binary,
    now_iso,
    resolve_role_prompt_file,
    write_text_utf8_lf,
)
from .gates import collect_local_probe, zero_token_physical_probe_gate
from .mcp_bridge import LrwMcpBridge
from .state import list_clean_script_files, save_watch_state


def interactive_select_target(args: argparse.Namespace) -> dict[str, Any]:
    """当传入 -i / --interactive 时，列出本地与所有 lrworkspace 工作区供用户显式按键选择"""
    print("\n================ 显式选择执行目标与路由 ================")
    choices: list[dict[str, Any]] = [
        {"label": "[本地] local (在本机后台直接运行 run.py / run.ps1 / run.sh)", "backend": "local", "workspace": "local"}
    ]
    mcp_path = discover_lrw_mcp_binary(args.mcp_bin)
    if mcp_path:
        try:
            with LrwMcpBridge(mcp_path) as bridge:
                for w in bridge.list_workspaces_detailed():
                    auth_tag = "已就绪" if w.get("authentication_ready") else "需弹窗登录"
                    choices.append({
                        "label": (
                            f"[远程 lrworkspace] {w.get('name')} | host={w.get('remote_host')} | "
                            f"work={w.get('remote_work_dir')} | mode={w.get('node_execution_mode')} | "
                            f"sched={w.get('scheduler')} | {auth_tag}"
                        ),
                        "backend": "lrw",
                        "workspace": str(w.get("name") or w.get("workspace_id")),
                        "node_mode": str(w.get("node_execution_mode")),
                    })
        except Exception as exc:
            print(f"  (提示: 读取 lrworkspace 列表失败: {exc})")

    for idx, ch in enumerate(choices, 1):
        print(f"  {idx}. {ch['label']}")
    raw_idx = input(f"请选择目标编号 [1-{len(choices)}, 默认 1]: ").strip() or "1"
    if not raw_idx.isdigit():
        raise RuntimeError(f"无效的目标编号输入: {raw_idx!r}（请输入 1-{len(choices)} 的整数）")
    picked = choices[max(0, min(len(choices) - 1, int(raw_idx) - 1))]

    overrides: dict[str, Any] = {
        "backend": picked["backend"],
        "workspace": picked["workspace"],
    }
    if picked["backend"] == "lrw":
        print("\n可选远程执行路由 (--lrw-route):")
        print("  1. auto   (默认: 优先探测空闲计算节点两跳 SSH，无空闲节点自动提交 Slurm/PBS)")
        print("  2. ssh    (强制计算节点两跳后台 SSH，无空闲节点直接报错不排队)")
        print("  3. submit (强制提交 Slurm/PBS 调度队列)")
        print("  4. direct (仅限已确认的 single-server 单机直接后台运行)")
        print("  5. array  (通过 workspace_submit 提交 scripts/commands.txt Slurm/PBS 作业阵列)")
        r_map = {"1": "auto", "2": "ssh", "3": "submit", "4": "direct", "5": "array"}
        r_in = input("请选择远程路由 [1-5, 默认 1]: ").strip() or "1"
        route = r_map.get(r_in, "auto")
        overrides["lrw_route"] = route
        if route in ("submit", "array"):
            cpu_in = input("申请每任务 CPU 核数 (留空使用默认 1): ").strip()
            mem_in = input("申请内存如 16G (留空不额外限制): ").strip()
            if cpu_in.isdigit():
                overrides["cpu"] = int(cpu_in)
            if mem_in:
                overrides["mem"] = mem_in
            if route == "array":
                maxcpu_in = input("阵列总并发 CPU 上限 maxcpu (留空使用默认): ").strip()
                maxnum_in = input("阵列最大并发任务数 maxnum (留空使用默认): ").strip()
                if maxcpu_in.isdigit():
                    overrides["maxcpu"] = int(maxcpu_in)
                if maxnum_in.isdigit():
                    overrides["maxnum"] = int(maxnum_in)
    return overrides


def build_deterministic_readme(
    task_dir: Path,
    target: dict[str, Any],
    approved_sha256: str,
    receipt: dict[str, Any],
    audit_text: str,
    probe_text: str,
) -> None:
    """由 Python 原样截取真实参数、SHA256、作业句柄与审核员 ARCHIVE_NOTES 组装最终 README.md"""
    notes = ""
    if "=== ARCHIVE_NOTES ===" in audit_text:
        notes = audit_text.split("=== ARCHIVE_NOTES ===", 1)[1].strip()
    else:
        notes = audit_text.strip()

    scripts_dir = task_dir / "scripts"
    header_blocks: list[str] = []
    for f in list_clean_script_files(scripts_dir):
        top_lines = "\n".join(f.read_text(encoding="utf-8-sig").splitlines()[:28])
        header_blocks.append(f"### `scripts/{f.relative_to(scripts_dir).as_posix()}` 头部生效参数\n```text\n{top_lines}\n```")

    file_listing = probe_text.split("=== 2.", 1)[0].strip()
    handle_desc = (
        f"local PID `{receipt.get('pid')}` (`{receipt.get('work_dir')}`)"
        if target["backend"] == "local"
        else (
            f"lrworkspace `{receipt.get('workspace_name')}` (`{receipt.get('remote_host')}`) | "
            f"路径 `{receipt.get('rel_work_dir')}` | "
            + (
                f"调度作业 `job_id={receipt.get('job_id')}`"
                if receipt.get("handle_type") == "scheduler_job"
                else (
                    f"调度作业阵列 `job_id={receipt.get('job_id')}` "
                    f"(tasks={receipt.get('array_tasks') or '-'}, parallel={receipt.get('array_parallel') or '-'}, "
                    f"run={receipt.get('run_relative') or '-'})"
                    if receipt.get("handle_type") == "scheduler_array"
                    else f"计算节点 `{receipt.get('compute_node')}` 后台 `task_id={receipt.get('task_id')}`"
                )
            )
        )
    )

    readme = (
        f"# 任务归档报告：{task_dir.name}\n\n"
        f"- **完成时间**：`{now_iso()}`\n"
        f"- **执行后端**：`{target['backend']}` ({handle_desc})\n"
        f"- **签发脚本联合 SHA256**：`{approved_sha256}`\n\n"
        f"## 一、结果解读、清理建议与下一步衔接\n\n"
        f"{notes}\n\n"
        f"## 二、实际生效的软件路径与核心参数（Python 原样摘录）\n\n"
        + "\n\n".join(header_blocks)
        + f"\n\n## 三、产出文件物理清单\n\n```text\n{file_listing}\n```\n"
    )
    write_text_utf8_lf(task_dir / "README.md", readme)


def poll_active_job_loop(
    task_dir: Path,
    watch: dict[str, Any],
    bridge: LrwMcpBridge | None,
    poll_sec: int,
) -> tuple[int, str]:
    receipt = watch["receipt"]
    backend = receipt["backend"]
    consecutive_unknowns = 0

    print(
        f"[观察员轮询] backend={backend} | handle={receipt.get('handle_type')} | "
        f"id={receipt.get('job_id') or receipt.get('task_id') or receipt.get('pid')} | interval={poll_sec}s"
    )
    while True:
        if backend == "local":
            snap = query_local_job_once(receipt)
        else:
            assert bridge is not None
            snap = query_lrw_job_once(bridge, receipt)

        watch["last_poll"] = {
            "checked_at": now_iso(),
            "status": snap.get("status"),
            "hostname": snap.get("hostname"),
            "signatures": snap.get("signatures", []),
        }
        save_watch_state(task_dir, watch)

        if snap.get("done"):
            rc = int(snap.get("exit_code") if snap.get("exit_code") is not None else 1)
            sigs = snap.get("signatures") or []
            summary = (
                f"Backend={backend} | FinalStatus={snap.get('status')} | ExitCode={rc} | Signatures={sigs}\n"
                f"=== STDERR TAIL ===\n{snap.get('stderr_tail', '')}\n"
                f"=== STDOUT TAIL ===\n{snap.get('stdout_tail', '')}\n"
            )
            return rc, summary

        if snap.get("unknown"):
            consecutive_unknowns += 1
            if consecutive_unknowns >= 3:
                watch["phase"] = "UNKNOWN_NEEDS_CHECK"
                save_watch_state(task_dir, watch)
                raise RuntimeError(
                    "连续 3 次轮询状态为 unknown；根据 lrworkspace 安全规范不自动盲目重提。"
                    f"请用 `python daemon_runner.py status {task_dir}` 核实后再 `resume`。"
                )
        else:
            consecutive_unknowns = 0

        time.sleep(poll_sec)


def harvest_and_audit(
    *,
    task_dir: Path,
    auditor_model: str = MODEL_RESULT_AUDITOR,
    watch: dict[str, Any],
    target: dict[str, Any],
    bridge: LrwMcpBridge | None,
    prompts_dir: Path,
    agy_bin: str,
    agy_mode: str,
) -> str:
    """零退出码后执行：采集折叠探针 -> 零额度物理断言 -> Argon 单轮审核与归档二合一"""
    state_dir = task_dir / "state"
    spec_file = task_dir / "01_spec.md"
    probe_file = state_dir / "probe_summary.txt"
    audit_file = task_dir / "02_audit_result.md"
    receipt = watch["receipt"]

    watch["phase"] = "PROBING"
    save_watch_state(task_dir, watch)

    if target["backend"] == "local":
        collect_local_probe(Path(receipt["work_dir"]), probe_file)
    else:
        assert bridge is not None
        fetch_remote_probe(bridge, receipt, probe_file)

    probe_text = probe_file.read_text(encoding="utf-8-sig")
    phys_errors = zero_token_physical_probe_gate(probe_text)
    if phys_errors:
        msg = "STATUS: RETRY_CODE\n\n[零额度物理探针直接拦截，未消耗审核员 Token]\n- " + "\n- ".join(phys_errors)
        write_text_utf8_lf(audit_file, msg + "\n")
        return "STATUS: RETRY_CODE"

    watch["phase"] = "AUDITING"
    save_watch_state(task_dir, watch)

    packed_audit_input = (
        "请严格对照下方 01_spec.md 的硬性验收边界与实地采集的 probe_summary.txt 完成核验，"
        "直接输出完整的 02_audit_result.md 内容（首行必须是 STATUS: PASS / RETRY_CODE / ESCALATE_ARCHITECT；"
        "当且仅当 STATUS: PASS 时，在末尾附 `=== ARCHIVE_NOTES ===` 给出 5~8 句结论、清理建议与下一步衔接）。\n\n"
        f"=== 01_spec.md ===\n{spec_file.read_text(encoding='utf-8-sig')}\n\n"
        f"=== state/probe_summary.txt ===\n{probe_text}"
    )
    run_agy_agent(
        role="result_auditor",
        model=auditor_model,
        thinking="high",
        system_prompt_file=resolve_role_prompt_file(prompts_dir, "result_auditor"),
        instruction=packed_audit_input,
        task_dir=task_dir,
        agy_bin=agy_bin,
        agy_mode=agy_mode,
        expected_output_file=audit_file,
    )
    verdict = read_first_status_line(audit_file)
    if verdict == "STATUS: PASS":
        build_deterministic_readme(
            task_dir=task_dir,
            target=target,
            approved_sha256=watch.get("approved_sha256", ""),
            receipt=receipt,
            audit_text=audit_file.read_text(encoding="utf-8-sig"),
            probe_text=probe_text,
        )
        watch["phase"] = "COMPLETED"
        save_watch_state(task_dir, watch)
        print(f"[全流程通过] 已生成归档报告: {task_dir / 'README.md'}")
    return verdict
