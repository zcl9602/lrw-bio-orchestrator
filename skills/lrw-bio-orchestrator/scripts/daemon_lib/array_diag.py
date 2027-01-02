"""Slurm/PBS 作业阵列 (workspace_submit) 失败子任务与未落盘幽灵子任务零 Token 诊断采集。"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .mcp_bridge import LrwMcpBridge


def _extract_search_relpaths(sf_res: Any) -> list[str]:
    if not isinstance(sf_res, dict):
        return []
    entries = sf_res.get("files") or sf_res.get("entries") or sf_res.get("matches") or []
    paths: list[str] = []
    if isinstance(entries, list):
        for it in entries:
            if isinstance(it, dict):
                p = str(it.get("relative_path") or it.get("path") or it.get("name") or "").replace("\\", "/").strip("/")
                if p:
                    paths.append(p)
            elif isinstance(it, str) and it.strip():
                paths.append(it.replace("\\", "/").strip("/"))
    return paths


def match_array_tid_from_filename(fname: str, job_id: str) -> int | None:
    """从 lrworkspace 阵列产出文件名（status.<job>-<tid>.<att>.tsv / <name>.<job>-<tid>.<att>.err / scheduler.<job>_<tid>.err）提取 task_id。"""
    base = fname.rsplit("/", 1)[-1]
    esc_job = re.escape(job_id)
    for pat in (
        rf"{esc_job}[-_](\d+)(?:\.|$)",
        r"^status\.[^/]*-(\d+)\.[^/]+\.tsv$",
        r"^status\.(\d+)\.tsv$",
        r"^scheduler\.[^/]*_(\d+)\.(?:out|err)$",
    ):
        m = re.search(pat, base)
        if m:
            return int(m.group(1))
    return None


def collect_array_failure_diagnostics(
    bridge: LrwMcpBridge,
    receipt: dict[str, Any],
    *,
    max_inspect_tasks: int = 5,
) -> tuple[str, str]:
    """
    针对非零退出的 scheduler_array 作业：
    1. 扫描 <run_relative>/array.0001/out/status.*.tsv 定位 exit_status != 0 的失败子任务；
    2. 对照 manifest.tsv / array_tasks 揪出根本未生成 status/out/err 文件的缺失子任务（如节点异常、OOM 强杀或启动前失败），
       并按 <job_id>_<tid> 单独调 workspace_diagnose_job 查询调度器级死因；
    3. 优先拉取失败子任务自身的 .err / .out 日志，避免被成功子任务的 stdout 掩盖真实报错。
    """
    ws_id = str(receipt["workspace_id"])
    job_id = str(receipt.get("job_id") or "").strip()
    run_rel = str(receipt.get("run_relative") or "").replace("\\", "/").strip("/")
    arr_base = f"{run_rel}/array.0001" if run_rel else ""

    expected_tids: list[int] = []
    manifest_ranges: dict[int, tuple[int, int]] = {}
    commands_by_idx: dict[int, str] = {}

    if arr_base:
        try:
            mf = bridge.call_tool(
                "workspace_read_file",
                {"workspace_id": ws_id, "root": "work", "relative_path": f"{arr_base}/manifest.tsv", "timeout_sec": 60},
            )
            for ln in str(mf.get("content") or "").splitlines()[1:]:
                cols = ln.split("\t")
                if len(cols) >= 3 and cols[0].strip().isdigit():
                    tid = int(cols[0].strip())
                    expected_tids.append(tid)
                    if cols[1].strip().isdigit() and cols[2].strip().isdigit():
                        manifest_ranges[tid] = (int(cols[1].strip()), int(cols[2].strip()))
        except Exception:
            pass

        try:
            cf = bridge.call_tool(
                "workspace_read_file",
                {"workspace_id": ws_id, "root": "work", "relative_path": f"{arr_base}/commands.tsv", "timeout_sec": 60},
            )
            for ln in str(cf.get("content") or "").splitlines()[1:]:
                cols = ln.split("\t", 2)
                if len(cols) >= 3 and cols[0].strip().isdigit():
                    commands_by_idx[int(cols[0].strip())] = cols[2].strip()
        except Exception:
            pass

    if not expected_tids:
        raw_n = receipt.get("array_tasks") or receipt.get("command_count")
        if isinstance(raw_n, int) and raw_n > 0:
            expected_tids = list(range(1, min(raw_n, 1000) + 1))

    out_files: list[str] = []
    err_files: list[str] = []
    if arr_base:
        for sub, bucket in (("out", out_files), ("err", err_files)):
            try:
                sf = bridge.call_tool(
                    "workspace_search_files",
                    {"workspace_id": ws_id, "root": "work", "relative_path": f"{arr_base}/{sub}", "max_results": 500, "timeout_sec": 60},
                )
                for p in _extract_search_relpaths(sf):
                    rel_p = p if p.startswith(arr_base) else f"{arr_base}/{sub}/{p.rsplit('/', 1)[-1]}"
                    bucket.append(rel_p)
            except Exception:
                pass

    status_files_by_tid: dict[int, list[str]] = {}
    out_logs_by_tid: dict[int, list[str]] = {}
    err_logs_by_tid: dict[int, list[str]] = {}

    for p in out_files:
        tid = match_array_tid_from_filename(p, job_id)
        if tid is None:
            continue
        if p.rsplit("/", 1)[-1].startswith("status.") and p.endswith(".tsv"):
            status_files_by_tid.setdefault(tid, []).append(p)
        else:
            out_logs_by_tid.setdefault(tid, []).append(p)

    for p in err_files:
        tid = match_array_tid_from_filename(p, job_id)
        if tid is not None:
            err_logs_by_tid.setdefault(tid, []).append(p)

    failed_by_status: dict[int, list[str]] = {}
    for tid, sfiles in sorted(status_files_by_tid.items()):
        if len(status_files_by_tid) > 200 and len(failed_by_status) >= max_inspect_tasks:
            break
        latest_sf = sorted(sfiles)[-1]
        try:
            s_res = bridge.call_tool(
                "workspace_read_file",
                {"workspace_id": ws_id, "root": "work", "relative_path": latest_sf, "timeout_sec": 60},
            )
            rows = [ln.strip() for ln in str(s_res.get("content") or "").splitlines()[1:] if ln.strip()]
            if not rows:
                failed_by_status[tid] = ["status.tsv 无完成记录（子任务中途异常中断）"]
            else:
                bad = []
                for r in rows:
                    parts = r.split("\t")
                    if len(parts) >= 2 and parts[1].strip() != "0":
                        bad.append(f"cmd_idx={parts[0].strip()}(rc={parts[1].strip()})")
                if bad:
                    failed_by_status[tid] = bad
        except Exception:
            pass

    seen_any_tid = set(status_files_by_tid) | set(out_logs_by_tid) | set(err_logs_by_tid)
    missing_no_file_tids = [t for t in expected_tids if t not in seen_any_tid]
    missing_status_only_tids = [t for t in expected_tids if t not in status_files_by_tid and t in seen_any_tid]

    ordered_suspects: list[int] = []
    for t in [*sorted(failed_by_status), *missing_status_only_tids, *missing_no_file_tids]:
        if t not in ordered_suspects:
            ordered_suspects.append(t)

    if not ordered_suspects and not arr_base:
        return "", ""

    err_blocks: list[str] = [
        f"[ARRAY_FAILURE_SUMMARY] job_id={job_id} | expected_tasks={len(expected_tids) or '?'} | "
        f"nonzero_status_tasks={sorted(failed_by_status)} | missing_status_tasks={missing_status_only_tids[:20]} | "
        f"missing_all_log_tasks={missing_no_file_tids[:20]}"
    ]
    out_blocks: list[str] = []

    for tid in ordered_suspects[:max_inspect_tasks]:
        cmd_hint = ""
        if tid in manifest_ranges:
            c_start, c_end = manifest_ranges[tid]
            sample_cmd = commands_by_idx.get(c_start, "")[:220]
            cmd_hint = f" | cmds={c_start}..{c_end}" + (f" ({sample_cmd})" if sample_cmd else "")
        reason_tag = (
            f"status_nonzero({', '.join(failed_by_status[tid])})"
            if tid in failed_by_status
            else ("no_log_or_status_on_disk" if tid in missing_no_file_tids else "missing_status_tsv")
        )
        err_blocks.append(f"--- [FAILED/MISSING SUBTASK task_id={tid} | {reason_tag}{cmd_hint}] ---")

        if tid in missing_no_file_tids or not err_logs_by_tid.get(tid):
            if job_id:
                try:
                    sub_diag = bridge.call_tool(
                        "workspace_diagnose_job",
                        {"workspace_id": ws_id, "job_id": f"{job_id}_{tid}"},
                    )
                    err_blocks.append(
                        f"[调度器子作业 {job_id}_{tid} 诊断] state={sub_diag.get('state')} | "
                        f"exit_code={sub_diag.get('exit_code')} | signatures={sub_diag.get('signatures', [])}"
                    )
                    if sub_diag.get("stderr_tail"):
                        err_blocks.append(str(sub_diag["stderr_tail"]).strip())
                except Exception as exc:
                    err_blocks.append(f"(子作业 {job_id}_{tid} 未落盘任何 out/err 文件，且调度器子作业查询不可用: {exc})")

        for ef in sorted(err_logs_by_tid.get(tid, []))[-2:]:
            try:
                er = bridge.call_tool(
                    "workspace_read_file",
                    {"workspace_id": ws_id, "root": "work", "relative_path": ef, "timeout_sec": 60},
                )
                etxt = str(er.get("content") or "").strip()
                if etxt:
                    err_blocks.append(f"[{ef}]\n" + "\n".join(etxt.splitlines()[-35:]))
            except Exception:
                pass

        for of in sorted(out_logs_by_tid.get(tid, []))[-1:]:
            try:
                ores = bridge.call_tool(
                    "workspace_read_file",
                    {"workspace_id": ws_id, "root": "work", "relative_path": of, "timeout_sec": 60},
                )
                otxt = str(ores.get("content") or "").strip()
                if otxt:
                    out_blocks.append(f"[FAILED SUBTASK task_id={tid} | {of}]\n" + "\n".join(otxt.splitlines()[-25:]))
            except Exception:
                pass

    return "\n".join(err_blocks), "\n".join(out_blocks)
