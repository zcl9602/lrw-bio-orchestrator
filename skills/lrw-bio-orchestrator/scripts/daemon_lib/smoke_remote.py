"""远程 lrworkspace 环境上的极小数据 smoke_test 上传、执行与结果回写。"""

from __future__ import annotations

import json
import re
import shlex
import time
from typing import TYPE_CHECKING, Any

from .agy_client import read_first_status_line
from .backends import query_lrw_job_once, upload_scripts_tree
from .core import now_iso, read_text_utf8, write_text_utf8_lf
from .state import _filter_batch_options, denoise_log_text, derive_default_jobname, list_clean_script_files

if TYPE_CHECKING:
    from pathlib import Path
    from .mcp_bridge import LrwMcpBridge


def check_engineer_smoke_test(smoke_file: Path, scripts_dir: Path) -> tuple[str, str | None]:
    """核验本地 backend=local 工程师在实际本机环境完成的极小数据 smoke_test 记录。
    返回 (state, error_msg)，state 取值: pass / fail / stale / missing
    """
    if not smoke_file.is_file():
        return (
            "missing",
            "未检测到 state/smoke_test.md；请在 state/smoke_test/ 下按整洁结构（inputs/、outputs/、run_smoke.*）用极小数据在实际本地环境完成 smoke_test"
            "（核验路径、文件读写、表头/分隔符、ID 匹配与输出格式），保留该目录便于复测并写入 state/smoke_test.md（首行 STATUS: PASS 或 STATUS: FAIL）。",
        )
    status = read_first_status_line(smoke_file)
    if status == "STATUS: FAIL":
        detail = read_text_utf8(smoke_file, lossy=True).strip()
        return ("fail", f"工程师自测 smoke_test 未通过，请修复后重跑并更新 state/smoke_test.md：\n{detail}")
    if status != "STATUS: PASS":
        return (
            "fail",
            f"本地模式下 state/smoke_test.md 首行状态必须为 STATUS: PASS 或 STATUS: FAIL（当前: {status!r}）。",
        )
    s_files = list_clean_script_files(scripts_dir)
    if s_files:
        newest_script_ns = max(f.stat().st_mtime_ns for f in s_files)
        if smoke_file.stat().st_mtime_ns < newest_script_ns:
            return (
                "stale",
                "state/smoke_test.md 早于 scripts/ 中最新修改的脚本；请在最新代码上重跑极小数据 smoke_test 并刷新 state/smoke_test.md。",
            )
    return ("pass", None)


def build_remote_smoke_entry_sh() -> str:
    """生成远端极小数据 smoke_test 包装脚本（不触碰正式 results/，仅覆盖 smoke_test/outputs/）。"""
    return r"""#!/usr/bin/env bash
set -uo pipefail
TASK_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$TASK_ROOT" || exit 76
mkdir -p "$TASK_ROOT/smoke_test/outputs"

export PYTHONUTF8=1
export PYTHONIOENCODING=utf-8
export PYTHONHASHSEED="${PYTHONHASHSEED:-42}"
case "${LC_ALL:-${LC_CTYPE:-${LANG:-}}}" in
    *UTF-8*|*utf8*|*UTF8*) ;;
    *)
        if command -v locale >/dev/null 2>&1; then
            _utf8_loc="$(locale -a 2>/dev/null | grep -iE '^(C|en_US|zh_CN)\.(utf-?8)$' | head -n 1 || true)"
            if [ -n "$_utf8_loc" ]; then
                export LC_CTYPE="$_utf8_loc"
            fi
        fi
        ;;
esac

trap 'rm -f "$TASK_ROOT/smoke_test/._run_smoke_lf.sh"' EXIT
while IFS= read -r _sf; do
    [ -f "$_sf" ] || continue
    bash -n "$_sf" || exit 78
done < <(find "$TASK_ROOT/scripts" -type f -name '*.sh' 2>/dev/null | sort)
if command -v python3 >/dev/null 2>&1; then
    while IFS= read -r _pf; do
        [ -f "$_pf" ] || continue
        python3 -m py_compile "$_pf" || exit 78
    done < <(find "$TASK_ROOT/scripts" -type f -name '*.py' -not -path '*/__pycache__/*' 2>/dev/null | sort)
fi
LC_ALL=C awk 'NR==1{sub(/^\357\273\277/,"")} {sub(/\r$/,""); print}' "$TASK_ROOT/smoke_test/run_smoke.sh" > "$TASK_ROOT/smoke_test/._run_smoke_lf.sh"
bash -n "$TASK_ROOT/smoke_test/._run_smoke_lf.sh" || exit 78
bash "$TASK_ROOT/smoke_test/._run_smoke_lf.sh"
rc=$?
exit "$rc"
"""


def format_smoke_script_excerpt(state_dir: Path, max_lines: int = 180) -> str:
    """若存在极小数据冒烟入口脚本，返回带行号的精简摘录内联给代码审核员，避免审码员额外开工具轮次读盘。"""
    smoke_dir = state_dir / "smoke_test"
    for fname in ("run_smoke.sh", "run_smoke.py", "run_smoke.ps1"):
        cand = smoke_dir / fname
        if cand.is_file():
            raw_lines = read_text_utf8(cand, lossy=True).splitlines()
            shown = raw_lines[:max_lines]
            numbered = "\n".join(f"{idx:03d}: {ln}" for idx, ln in enumerate(shown, 1))
            tail_note = f"\n... [其余 {len(raw_lines) - max_lines} 行略，完整文件见 {cand}] ..." if len(raw_lines) > max_lines else ""
            return f"=== 冒烟入口脚本 (state/smoke_test/{fname}, 共 {len(raw_lines)} 行) ===\n{numbered}{tail_note}"
    return ""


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
    upload_scripts_tree(bridge, ws_id, rel_dir, scripts_dir)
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
    # 全局规则：默认不写 mem/time 限制；仅当用户显式指定时才按需规范化透传
    smoke_batch: dict[str, Any] = {
        "cpu": min(4, max(1, int(base_batch.get("cpu") or 1))),
        "jobname": derive_default_jobname(task_dir, scheduler=ws_info.get("scheduler"), prefix="smk_"),
    }
    if base_batch.get("mem"):
        raw_mem = str(base_batch["mem"]).strip()
        m_mem = re.fullmatch(r"(\d+)\s*([GMK]?)B?", raw_mem, flags=re.I)
        if m_mem:
            num, unit = int(m_mem.group(1)), (m_mem.group(2) or "G").upper()
            if unit == "G" and num > 16:
                num = 16
            smoke_batch["mem"] = f"{num}{unit}"
        else:
            smoke_batch["mem"] = raw_mem
    if base_batch.get("time"):
        smoke_batch["time"] = str(base_batch["time"]).strip()
    for k in ("partition", "queue", "pbs_flavor"):
        if base_batch.get(k):
            smoke_batch[k] = base_batch[k]

    def _poll_smoke_handle(rec: dict[str, Any], label: str, fallback_where: str = "") -> tuple[int, str, str, str]:
        waited = 0
        unknowns = 0
        poll_errors = 0
        while True:
            try:
                snap = query_lrw_job_once(bridge, rec, tail_lines=40)
                poll_errors = 0
            except Exception as exc:
                poll_errors += 1
                if poll_errors >= 3 or waited >= max_wait_sec:
                    raise
                print(f"[远端 smoke_test 轮询抖动重试 {poll_errors}/3] {exc}", flush=True)
                time.sleep(poll_sec)
                waited += poll_sec
                continue
            if snap.get("done"):
                where = fallback_where or str(snap.get("hostname") or label)
                return (
                    int(snap.get("exit_code") if snap.get("exit_code") is not None else 1),
                    str(snap.get("stdout_tail") or ""),
                    str(snap.get("stderr_tail") or ""),
                    where,
                )
            if snap.get("unknown"):
                unknowns += 1
                if unknowns >= 3:
                    raise RuntimeError(f"远端 smoke_test {label} 连续 3 次状态 unknown，请核查集群调度器后再试。")
            else:
                unknowns = 0
            if waited >= max_wait_sec:
                if rec.get("handle_type") == "scheduler_job" and rec.get("job_id"):
                    try:
                        bridge.call_tool(
                            "workspace_slurm_cancel",
                            {"workspace_id": ws_id, "job_id": str(rec["job_id"])},
                        )
                    except Exception as cancel_exc:
                        print(f"[警告] smoke_test 超时取消作业 {rec['job_id']} 失败: {cancel_exc}", flush=True)
                raise RuntimeError(f"远端 smoke_test {label} 等待超过 {max_wait_sec}s 仍未结束，请先检查队列状态。")
            time.sleep(poll_sec)
            waited += poll_sec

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
        mem_note = f", mem={smoke_batch['mem']}" if "mem" in smoke_batch else ""
        print(f"[远端 smoke_test] 已提交轻量队列验证作业 job_id={job_id} (cpu={smoke_batch['cpu']}{mem_note})", flush=True)
        return _poll_smoke_handle(rec, f"作业 {job_id}", fallback_where=f"job_id={job_id}")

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
            ssh_args: dict[str, Any] = {
                "workspace_id": ws_id,
                "working_dir": rel_dir,
                "command": safe_cmd,
                "force": "cluster",
                "execution_path": "ssh",
                "background": False,
                "timeout_sec": 300,
            }
            if target.get("compute_node"):
                ssh_args["compute_node"] = str(target["compute_node"])
            res = bridge.call_tool("workspace_run", ssh_args)
            result_obj = res.get("result") or {}
            if result_obj.get("exit_code") is not None:
                rc = int(result_obj["exit_code"])
                out_txt = str(result_obj.get("stdout") or "")
                err_txt = str(result_obj.get("stderr") or "")
                exec_where = str(res.get("compute_node") or "compute-ssh")
            elif res.get("task_id"):
                rec = {"backend": "lrw", "handle_type": "ssh_task", "workspace_id": ws_id, "task_id": str(res["task_id"])}
                rc, out_txt, err_txt, exec_where = _poll_smoke_handle(
                    rec,
                    f"task_id={res['task_id']}",
                    fallback_where=str(res.get("compute_node") or f"task_id={res['task_id']}"),
                )
            elif res.get("job_id"):
                rec = {"backend": "lrw", "handle_type": "scheduler_job", "workspace_id": ws_id, "job_id": str(res["job_id"])}
                rc, out_txt, err_txt, exec_where = _poll_smoke_handle(
                    rec,
                    f"job_id={res['job_id']}",
                    fallback_where=f"job_id={res['job_id']}",
                )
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
