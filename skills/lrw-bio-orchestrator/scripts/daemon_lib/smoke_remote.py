"""远程 lrworkspace 环境上的极小数据 smoke_test 上传、执行与结果回写。"""

from __future__ import annotations

import json
import re
import shlex
import time

from .backends import query_lrw_job_once
from .core import now_iso, write_text_utf8_lf
from .gates import build_remote_smoke_entry_sh
from .state import _filter_batch_options, denoise_log_text, derive_default_jobname, list_clean_script_files


def _upload_smoke_tree(bridge: LrwMcpBridge, ws_id: str, rel_dir: str, smoke_dir: Path, max_file_bytes: int = 5 * 1024 * 1024) -> int:
    uploaded = 0
    for fp in sorted(smoke_dir.rglob("*")):
        if not fp.is_file():
            continue
        rel_parts = fp.relative_to(smoke_dir).parts
        if "outputs" in rel_parts or "__pycache__" in rel_parts:
            continue
        if fp.name.startswith(".") or fp.suffix in (".pyc", ".pyo"):
            continue
        if fp.stat().st_size > max_file_bytes:
            raise RuntimeError(
                f"smoke_test 文件过大 ({fp.stat().st_size} bytes > {max_file_bytes}): {fp}；"
                "smoke_test 只允许极小合成数据或极小切片。"
            )
        rel_in_smoke = fp.relative_to(smoke_dir).as_posix()
        bridge.call_tool(
            "workspace_write_file",
            {
                "workspace_id": ws_id,
                "relative_path": f"{rel_dir}/smoke_test/{rel_in_smoke}",
                "local_path": str(fp.resolve()),
                "transport": "auto",
                "timeout_sec": 120,
            },
        )
        uploaded += 1
    return uploaded


def _is_remote_ssh_unavailable_error(exc_text: str) -> bool:
    low = exc_text.lower()
    return any(
        k in low
        for k in (
            "no idle",
            "no available compute",
            "no compute node",
            "submit_only",
            "submit-only",
            "cannot run ssh",
            "busy",
            "unavailable for ssh",
            "use submit",
        )
    )


def run_remote_smoke_test(
    bridge: LrwMcpBridge,
    ws_info: dict[str, Any],
    task_dir: Path,
    target: dict[str, Any],
    smoke_file: Path,
    *,
    poll_sec: int = 15,
    max_wait_sec: int = 1800,
) -> tuple[bool, str]:
    """将 scripts/ 与 state/smoke_test/ 上传至真实远端运行环境执行，结果回写 state/smoke_test.md。"""
    ws_id = str(ws_info["workspace_id"])
    ws_name = str(ws_info.get("name") or target.get("workspace") or ws_id)
    rel_dir = str(target["work_subdir"]).strip("/")
    scripts_dir = task_dir / "scripts"
    smoke_dir = task_dir / "state" / "smoke_test"
    node_mode = str(ws_info.get("node_execution_mode") or "")

    # 1. 上传 scripts/* 与 state/smoke_test/*（跳过 outputs/）
    for local_f in list_clean_script_files(scripts_dir):
        rel_in_scripts = local_f.relative_to(scripts_dir).as_posix()
        bridge.call_tool(
            "workspace_write_file",
            {
                "workspace_id": ws_id,
                "relative_path": f"{rel_dir}/scripts/{rel_in_scripts}",
                "local_path": str(local_f.resolve()),
                "transport": "auto",
                "timeout_sec": 300,
            },
        )
    uploaded_smoke = _upload_smoke_tree(bridge, ws_id, rel_dir, smoke_dir)
    bridge.call_tool(
        "workspace_write_file",
        {
            "workspace_id": ws_id,
            "relative_path": f"{rel_dir}/smoke_test/._smoke_entry.sh",
            "content": build_remote_smoke_entry_sh(),
            "transport": "auto",
            "timeout_sec": 120,
        },
    )

    remote_work_root = str(ws_info.get("remote_work_dir", "")).replace("\\", "/").rstrip("/")
    abs_remote_task_dir = f"{remote_work_root}/{rel_dir}" if remote_work_root else rel_dir
    safe_cmd = f"cd {shlex.quote(abs_remote_task_dir)} && bash {shlex.quote(abs_remote_task_dir + '/smoke_test/._smoke_entry.sh')}"

    base_batch = _filter_batch_options(target.get("batch"))
    raw_mem = str(base_batch.get("mem") or "8G").strip()
    m_mem = re.fullmatch(r"(\d+)\s*([GMK]?)B?", raw_mem, flags=re.I)
    if m_mem:
        num, unit = int(m_mem.group(1)), (m_mem.group(2) or "G").upper()
        if unit == "G" and num > 16:
            smoke_mem = "16G"
        elif unit == "M" and num > 16384:
            smoke_mem = "16G"
        else:
            smoke_mem = raw_mem
    else:
        smoke_mem = "8G"

    smoke_batch: dict[str, Any] = {
        "cpu": min(4, max(1, int(base_batch.get("cpu") or 1))),
        "mem": smoke_mem,
        "jobname": derive_default_jobname(task_dir, scheduler=ws_info.get("scheduler"), prefix="smk_"),
    }
    for k in ("partition", "queue", "pbs_flavor"):
        if base_batch.get(k):
            smoke_batch[k] = base_batch[k]

    def _run_submit_fallback() -> tuple[int, str, str, str]:
        sub_args: dict[str, Any] = {
            "workspace_id": ws_id,
            "working_dir": rel_dir,
            "command": safe_cmd,
            "force": "cluster",
            "execution_path": "submit",
            "batch": smoke_batch,
            "timeout_sec": 300,
        }
        res = bridge.call_tool("workspace_run", sub_args)
        job_id = res.get("job_id") or (res.get("job") or {}).get("job_id")
        if not job_id:
            result_obj = res.get("result") or {}
            rc_inline = result_obj.get("exit_code")
            if rc_inline is not None:
                return int(rc_inline), str(result_obj.get("stdout") or ""), str(result_obj.get("stderr") or ""), "remote-inline"
            raise RuntimeError(f"远端 smoke_test 调度提交未返回 job_id: {json.dumps(res, ensure_ascii=False)}")
        rec = {
            "backend": "lrw",
            "handle_type": "scheduler_job",
            "workspace_id": ws_id,
            "job_id": str(job_id),
        }
        print(f"[远端 smoke_test] 已提交轻量队列验证作业 job_id={job_id} (cpu={smoke_batch['cpu']}, mem={smoke_batch['mem']})", flush=True)
        waited = 0
        unknowns = 0
        while True:
            snap = query_lrw_job_once(bridge, rec, tail_lines=40)
            if snap.get("done"):
                return int(snap.get("exit_code") if snap.get("exit_code") is not None else 1), str(snap.get("stdout_tail") or ""), str(snap.get("stderr_tail") or ""), f"job_id={job_id}"
            if snap.get("unknown"):
                unknowns += 1
                if unknowns >= 3:
                    raise RuntimeError(f"远端 smoke_test 作业 {job_id} 连续 3 次状态 unknown，请核查集群调度器后再试。")
            else:
                unknowns = 0
            if waited >= max_wait_sec:
                raise RuntimeError(f"远端 smoke_test 作业 {job_id} 等待超过 {max_wait_sec}s 仍未结束，请先检查队列状态。")
            time.sleep(poll_sec)
            waited += poll_sec

    print(f"[远端 smoke_test] workspace={ws_name} | rel={rel_dir}/smoke_test | uploaded={uploaded_smoke} files", flush=True)
    t0 = time.monotonic()
    rc: int
    out_txt = ""
    err_txt = ""
    exec_where = ""

    if target["lrw_route"] == "direct" or node_mode in ("direct_compute", "single_server"):
        res = bridge.call_tool(
            "workspace_run",
            {
                "workspace_id": ws_id,
                "working_dir": rel_dir,
                "command": safe_cmd,
                "force": "direct",
                "background": False,
                "timeout_sec": 300,
            },
        )
        result_obj = res.get("result") or {}
        if result_obj.get("exit_code") is None:
            raise RuntimeError(f"远端直连 smoke_test 未返回 exit_code: {json.dumps(res, ensure_ascii=False)}")
        rc = int(result_obj["exit_code"])
        out_txt = str(result_obj.get("stdout") or "")
        err_txt = str(result_obj.get("stderr") or "")
        exec_where = str(res.get("compute_node") or ws_info.get("remote_host") or "direct")
    elif node_mode == "submit_only":
        rc, out_txt, err_txt, exec_where = _run_submit_fallback()
    else:
        try:
            res = bridge.call_tool(
                "workspace_run",
                {
                    "workspace_id": ws_id,
                    "working_dir": rel_dir,
                    "command": safe_cmd,
                    "force": "cluster",
                    "execution_path": "ssh",
                    "background": False,
                    "timeout_sec": 300,
                },
            )
            result_obj = res.get("result") or {}
            if result_obj.get("exit_code") is not None:
                rc = int(result_obj["exit_code"])
                out_txt = str(result_obj.get("stdout") or "")
                err_txt = str(result_obj.get("stderr") or "")
                exec_where = str(res.get("compute_node") or "compute-ssh")
            elif res.get("task_id"):
                rec = {"backend": "lrw", "handle_type": "ssh_task", "workspace_id": ws_id, "task_id": str(res["task_id"])}
                waited = 0
                while True:
                    snap = query_lrw_job_once(bridge, rec, tail_lines=40)
                    if snap.get("done"):
                        rc = int(snap.get("exit_code") if snap.get("exit_code") is not None else 1)
                        out_txt = str(snap.get("stdout_tail") or "")
                        err_txt = str(snap.get("stderr_tail") or "")
                        exec_where = str(snap.get("hostname") or res.get("compute_node") or f"task_id={res['task_id']}")
                        break
                    if waited >= max_wait_sec:
                        raise RuntimeError(f"远端 smoke_test task_id={res['task_id']} 等待超过 {max_wait_sec}s 仍未结束。")
                    time.sleep(poll_sec)
                    waited += poll_sec
            elif res.get("job_id"):
                rec = {"backend": "lrw", "handle_type": "scheduler_job", "workspace_id": ws_id, "job_id": str(res["job_id"])}
                waited = 0
                while True:
                    snap = query_lrw_job_once(bridge, rec, tail_lines=40)
                    if snap.get("done"):
                        rc = int(snap.get("exit_code") if snap.get("exit_code") is not None else 1)
                        out_txt = str(snap.get("stdout_tail") or "")
                        err_txt = str(snap.get("stderr_tail") or "")
                        exec_where = f"job_id={res['job_id']}"
                        break
                    if waited >= max_wait_sec:
                        raise RuntimeError(f"远端 smoke_test job_id={res['job_id']} 等待超过 {max_wait_sec}s 仍未结束。")
                    time.sleep(poll_sec)
                    waited += poll_sec
            else:
                raise RuntimeError(f"远端 smoke_test 返回了未识别结构: {json.dumps(res, ensure_ascii=False)}")
        except Exception as exc:
            if not _is_remote_ssh_unavailable_error(str(exc)):
                raise
            print(f"[远端 smoke_test] 计算节点 SSH 暂不可用，回退提交轻量队列验证作业 ({exc})", flush=True)
            rc, out_txt, err_txt, exec_where = _run_submit_fallback()

    elapsed = time.monotonic() - t0
    status_line = "STATUS: PASS" if rc == 0 else "STATUS: FAIL"
    out_tail = denoise_log_text(out_txt, max_lines=15).strip()
    err_tail = denoise_log_text(err_txt, max_lines=15).strip()
    lines = [
        status_line,
        f"- 执行环境: lrw/{ws_name} ({exec_where}) | 远端目录: {rel_dir}/smoke_test",
        f"- ExitCode: {rc} | 耗时: {elapsed:.1f}s | 执行时间: {now_iso()}",
        "- 保留结构: 本地 state/smoke_test/ 与远端 smoke_test/（inputs/、outputs/、run_smoke.sh）均保留便于复测",
    ]
    if out_tail:
        lines.append("=== STDOUT (denoised tail) ===")
        lines.append(out_tail)
    if err_tail:
        lines.append("=== STDERR (denoised tail) ===")
        lines.append(err_tail)
    report_text = "\n".join(lines[:40]) + "\n"
    write_text_utf8_lf(smoke_file, report_text)
    print(f"[远端 smoke_test 完成] {status_line} | where={exec_where} | rc={rc} | time={elapsed:.1f}s", flush=True)
    return rc == 0, report_text
