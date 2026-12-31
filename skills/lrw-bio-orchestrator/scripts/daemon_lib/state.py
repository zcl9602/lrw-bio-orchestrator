"""任务状态持久化、脚本 SHA256 哈希锁、日志去噪、进程探活与目标配置解析。"""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import re
import signal
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .core import IS_WINDOWS, now_iso, read_text_utf8, write_text_utf8_lf


def load_watch_state(task_dir: Path) -> dict[str, Any]:
    watch_file = task_dir / "state" / "job_watch.json"
    if watch_file.is_file():
        return json.loads(watch_file.read_text(encoding="utf-8-sig"))
    return {"task_dir": str(task_dir.resolve()), "phase": "INIT", "attempt": 0, "updated_at": now_iso()}


ALERT_PHASES = {
    "UNKNOWN_NEEDS_CHECK",
    "DEBATING",
    "NEED_HUMAN",
    "ESCALATED",
    "EXEC_FAILED",
    "ESCALATED_STATIC_REVIEW",
    "ESCALATED_DATA_ANOMALY",
    "AUDIT_RETRY",
    "AUDIT_ERROR",
    "CIRCUIT_BROKEN",
    "CANCELLED",
}


def save_watch_state(task_dir: Path, state: dict[str, Any]) -> None:
    state_dir = task_dir / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    watch_file = state_dir / "job_watch.json"
    prev_phase = ""
    if watch_file.is_file():
        try:
            prev_phase = str(json.loads(watch_file.read_text(encoding="utf-8-sig")).get("phase") or "")
        except Exception:
            prev_phase = ""
    state["updated_at"] = now_iso()
    tmp = state_dir / f"job_watch.{os.getpid()}.tmp"
    try:
        write_text_utf8_lf(tmp, json.dumps(state, ensure_ascii=False, indent=2))
        tmp.replace(watch_file)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    new_phase = str(state.get("phase") or "")
    if new_phase and new_phase != prev_phase:
        tag = "异常" if new_phase in ALERT_PHASES else "摘要"
        print(
            f"[{tag}] {task_dir.name}: {prev_phase or 'INIT'} -> {new_phase} (attempt={state.get('attempt', 0)})",
            flush=True,
        )


def get_saved_conversation_id(watch: dict[str, Any] | None, session_key: str | None, resolved_model: str) -> str | None:
    if not watch or not session_key:
        return None
    convs = watch.get("conversations")
    if not isinstance(convs, dict):
        return None
    entry = convs.get(session_key)
    if not isinstance(entry, dict):
        return None
    cid = str(entry.get("id") or "").strip()
    if cid and str(entry.get("model") or "") == resolved_model:
        return cid
    return None


def record_conversation_id(
    task_dir: Path,
    watch: dict[str, Any] | None,
    session_key: str | None,
    conv_id: str | None,
    resolved_model: str,
) -> None:
    if watch is None or not session_key or not conv_id:
        return
    convs = watch.get("conversations")
    if not isinstance(convs, dict):
        convs = {}
        watch["conversations"] = convs
    convs[session_key] = {
        "id": str(conv_id),
        "model": resolved_model,
        "updated_at": now_iso(),
    }
    save_watch_state(task_dir, watch)


def list_clean_script_files(scripts_dir: Path) -> list[Path]:
    if not scripts_dir.is_dir():
        return []
    files: list[Path] = []
    for p in sorted(scripts_dir.rglob("*")):
        if not p.is_file():
            continue
        rel_parts = p.relative_to(scripts_dir).parts
        if "__pycache__" in rel_parts or p.name.startswith(".") or p.suffix in (".pyc", ".pyo"):
            continue
        files.append(p)
    return files


def calc_scripts_sha256(scripts_dir: Path) -> tuple[str, dict[str, str]]:
    """计算 scripts/ 联合 SHA256 与单文件 SHA256 映射（忽略 __pycache__ 与隐藏文件）"""
    files = list_clean_script_files(scripts_dir)
    if not files:
        return "", {}
    combined = hashlib.sha256()
    per_file: dict[str, str] = {}
    for f in files:
        rel_posix = f.relative_to(scripts_dir).as_posix()
        data = f.read_bytes()
        per_file[rel_posix] = hashlib.sha256(data).hexdigest()
        combined.update(rel_posix.encode("utf-8"))
        combined.update(b"\0")
        combined.update(data)
        combined.update(b"\0")
    return combined.hexdigest(), per_file


def denoise_log_text(raw_text: str, max_lines: int = 90) -> str:
    """折叠含 \\r 的进度条刷屏行，并合并连续重复超 3 次的相同 Warning/日志行"""
    cleaned_lines: list[str] = []
    for raw_ln in raw_text.splitlines():
        if "\r" in raw_ln:
            segments = [seg.strip() for seg in raw_ln.split("\r") if seg.strip()]
            if not segments:
                continue
            raw_ln = segments[-1]
        cleaned_lines.append(raw_ln)

    deduped: list[str] = []
    prev_norm: str | None = None
    repeat_count = 0
    for ln in cleaned_lines:
        norm = re.sub(r"\b\d+(\.\d+)?%?\b", "<N>", ln.strip())
        if norm and norm == prev_norm:
            repeat_count += 1
            if repeat_count <= 3:
                deduped.append(ln)
            elif repeat_count == 4:
                deduped.append("    ... [相似刷屏日志已折叠] ...")
        else:
            prev_norm = norm
            repeat_count = 1
            deduped.append(ln)

    if len(deduped) > max_lines:
        head_part = deduped[:20]
        tail_part = deduped[-(max_lines - 20):]
        return "\n".join(head_part + [f"... [中间省略 {len(deduped) - max_lines} 行] ..."] + tail_part)
    return "\n".join(deduped)


def is_local_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if IS_WINDOWS:
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return exit_code.value == STILL_ACTIVE
            return False
        finally:
            kernel32.CloseHandle(handle)
    else:
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True


def terminate_local_pid(pid: int) -> None:
    if pid <= 0:
        return
    if IS_WINDOWS:
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True, text=False)
    else:
        try:
            os.killpg(pid, signal.SIGTERM)
        except Exception:
            try:
                os.kill(pid, signal.SIGTERM)
            except Exception:
                pass


WS_SUBMIT_BATCH_KEYS = {
    "cpu",
    "jobname",
    "maxcpu",
    "maxnum",
    "mem",
    "nodes",
    "ntasks",
    "outdir",
    "partition",
    "pbs_flavor",
    "queue",
    "shuffle_seed",
    "time",
}


def _filter_batch_options(batch: dict[str, Any] | None) -> dict[str, Any]:
    if not batch:
        return {}
    return {k: v for k, v in batch.items() if k in WS_SUBMIT_BATCH_KEYS and v not in (None, "")}


def _normalize_commands_relpath(raw: str | None) -> str:
    rel = str(raw or "commands.txt").replace("\\", "/").strip().lstrip("/")
    if rel.startswith("scripts/"):
        rel = rel[len("scripts/"):]
    return rel or "commands.txt"


def parse_spec_header(spec_file: Path) -> dict[str, str]:
    """解析 01_spec.md 顶部的键值元数据"""
    allowed_keys = {
        "BACKEND",
        "WORKSPACE",
        "SERVER_DOC",
        "SERVER",
        "WORK_SUBDIR",
        "REMOTE_DIR",
        "LRW_ROUTE",
        "SCHEDULER",
        "COMPUTE_NODE",
        "BATCH_CPU",
        "BATCH_MEM",
        "BATCH_TIME",
        "BATCH_PARTITION",
        "BATCH_QUEUE",
        "BATCH_MAXCPU",
        "BATCH_MAXNUM",
        "BATCH_NODES",
        "BATCH_NTASKS",
        "BATCH_OUTDIR",
        "BATCH_JOBNAME",
        "JOBNAME",
        "JOB_NAME",
        "COMMANDS_FILE",
        "PBS_FLAVOR",
        "PROJECT_MAP",
    }
    meta: dict[str, str] = {}
    for line in spec_file.read_text(encoding="utf-8-sig").splitlines()[:40]:
        stripped = line.strip().lstrip("-*").strip()
        if stripped.startswith("## "):
            break
        if ":" not in stripped:
            continue
        k, v = stripped.split(":", 1)
        k = k.strip().strip("*`").strip().upper()
        v = v.strip().strip("*`").strip()
        if k in allowed_keys and v and not v.startswith("<"):
            meta[k] = v
    return meta


def build_effective_target(
    task_dir: Path,
    spec_meta: dict[str, str],
    cli_overrides: dict[str, Any],
    saved_target: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """按优先级合并：本次显式 CLI 参数 > job_watch 已保存显式配置 > 01_spec.md 头部字段"""
    saved = saved_target or {}

    def pick(cli_key: str, spec_keys: tuple[str, ...], default: Any = None) -> Any:
        val = cli_overrides.get(cli_key)
        if val is not None and val != "" and val != "auto":
            return val
        if cli_key in saved and saved[cli_key] not in (None, "", "auto"):
            return saved[cli_key]
        for sk in spec_keys:
            if spec_meta.get(sk):
                return spec_meta[sk]
        return default

    backend = pick("backend", ("BACKEND",), None)
    workspace = pick("workspace", ("WORKSPACE", "SERVER"), None)
    if backend is None:
        if workspace and workspace.lower() != "local":
            backend = "lrw"
        else:
            backend = "local"
    backend = str(backend).lower()
    if backend not in ("local", "lrw"):
        raise RuntimeError(f"不支持的 BACKEND='{backend}'，必须为 local 或 lrw。")

    if backend == "local":
        workspace = "local"
        default_doc = "local"
        default_subdir = "workspace"
        default_route = "direct"
    else:
        if not workspace or workspace.lower() == "local":
            raise RuntimeError(
                "当前选择远程 lrw 后端，但未指定目标工作区。请通过 `--workspace <名称或UUID>` 显式指定，"
                "或运行 `python daemon_runner.py workspaces` 查看可用工作区。"
            )
        default_doc = str(workspace)
        default_subdir = f"tasks/{task_dir.name}"
        default_route = "auto"

    server_doc_name = pick("server_doc", ("SERVER_DOC", "SERVER"), default_doc)
    work_subdir = pick("work_subdir", ("WORK_SUBDIR", "REMOTE_DIR"), default_subdir)
    lrw_route = str(pick("lrw_route", ("LRW_ROUTE", "SCHEDULER"), default_route)).lower()
    if lrw_route == "slurm" or lrw_route == "pbs":
        lrw_route = "submit"
    elif lrw_route == "nohup":
        lrw_route = "auto" if backend == "lrw" else "direct"

    batch: dict[str, Any] = {}
    for b_cli, b_spec, b_field in [
        ("cpu", ("BATCH_CPU",), "cpu"),
        ("maxcpu", ("BATCH_MAXCPU",), "maxcpu"),
        ("maxnum", ("BATCH_MAXNUM",), "maxnum"),
        ("nodes", ("BATCH_NODES",), "nodes"),
        ("ntasks", ("BATCH_NTASKS",), "ntasks"),
    ]:
        raw_int = pick(b_cli, b_spec, None)
        if raw_int is not None:
            iv = int(raw_int)
            if iv < 1:
                raise RuntimeError(f"调度参数 {b_field} 必须为正整数，当前值: {raw_int!r}")
            batch[b_field] = iv
    for b_cli, b_spec, b_field in [
        ("mem", ("BATCH_MEM",), "mem"),
        ("time_limit", ("BATCH_TIME",), "time"),
        ("partition", ("BATCH_PARTITION",), "partition"),
        ("queue", ("BATCH_QUEUE",), "queue"),
        ("outdir", ("BATCH_OUTDIR",), "outdir"),
        ("pbs_flavor", ("PBS_FLAVOR",), "pbs_flavor"),
        ("jobname", ("BATCH_JOBNAME", "JOBNAME", "JOB_NAME"), "jobname"),
    ]:
        b_val = pick(b_cli, b_spec, None)
        if b_val:
            batch[b_field] = str(b_val)

    return {
        "backend": backend,
        "workspace": str(workspace),
        "server_doc": str(server_doc_name),
        "work_subdir": str(work_subdir).strip("/\\") if backend == "lrw" else str(work_subdir),
        "lrw_route": lrw_route,
        "compute_node": pick("compute_node", ("COMPUTE_NODE",), None),
        "commands_file": _normalize_commands_relpath(pick("commands_file", ("COMMANDS_FILE",), "commands.txt")),
        "batch": batch,
    }


def derive_default_jobname(task_dir: Path, scheduler: str | None = None, prefix: str = "") -> str:
    """从任务目录名派生可读且符合 Slurm/PBS 校验的默认作业名（避免回落为无意义的 'job'）。"""
    raw = re.sub(r"^\d{8}[_-]+", "", task_dir.name) or task_dir.name
    clean = re.sub(r"[^A-Za-z0-9_.-]+", "_", raw).strip("_.-")
    if prefix:
        clean = f"{prefix}{clean}" if clean else prefix.rstrip("_.-")
    if not clean:
        clean = "lrw_task"
    if not (clean[0].isascii() and clean[0].isalpha()):
        clean = f"t_{clean}"
    sched = str(scheduler or "").lower()
    max_len = 15 if ("pbs" in sched or "torque" in sched) else 48
    out = clean[:max_len].rstrip("_.-")
    if not out or not (out[0].isascii() and out[0].isalpha()):
        return "lrw_task"[:max_len]
    return out


def resolve_server_doc_path(servers_dir: Path, server_doc_spec: str, backend: str) -> Path:
    p = Path(server_doc_spec)
    if p.is_file():
        return p.resolve()
    servers_dir.mkdir(parents=True, exist_ok=True)
    name = server_doc_spec if server_doc_spec.endswith(".md") else f"{server_doc_spec}.md"
    return (servers_dir / name).resolve()


def record_plugin_feedback_if_flagged(task_dir: Path, source: str, report_text: str) -> bool:
    """提取报告中的 [PLUGIN_ISSUE] 行并追加到 state/plugin_feedback.md（按文本去重，零 Token）。"""
    if "[PLUGIN_ISSUE]" not in (report_text or ""):
        return False
    lines = report_text.splitlines()
    hits: list[str] = []
    i = 0
    while i < len(lines):
        if "[PLUGIN_ISSUE]" in lines[i]:
            block = [lines[i].strip()]
            j = i + 1
            while j < len(lines) and j <= i + 3 and lines[j].startswith(("  ", "\t", "- ")):
                block.append(lines[j].rstrip())
                j += 1
            hits.append("\n".join(block))
            i = j
        else:
            i += 1
    if not hits:
        return False
    fb_file = task_dir / "state" / "plugin_feedback.md"
    fb_file.parent.mkdir(parents=True, exist_ok=True)
    existing = read_text_utf8(fb_file, lossy=True) if fb_file.is_file() else ""
    new_blocks = [h for h in hits if h not in existing]
    if not new_blocks:
        return False
    header = "# 插件硬编码与设置改进待讨论记录\n" if not existing else existing.rstrip() + "\n"
    addition = "".join(f"\n## [{source} @ {now_iso()}]\n{b}\n" for b in new_blocks)
    write_text_utf8_lf(fb_file, header + addition)
    print(f"[插件问题已记账] 来源={source} -> {fb_file}（任务完成后请与用户交互讨论改进）", flush=True)
    return True


def print_plugin_feedback_reminder(task_dir: Path) -> None:
    """任务结束或熔断退出时，若存在待讨论的插件反馈记录则打印醒目提醒。"""
    fb_file = task_dir / "state" / "plugin_feedback.md"
    if fb_file.is_file() and read_text_utf8(fb_file, lossy=True).strip():
        print(
            f"\n[插件改进待讨论] 检测到 {fb_file}\n"
            "  - 请在任务结束后向用户展示上述问题并开展交互式讨论，经确认后再修改插件（勿中途静默改动）。",
            flush=True,
        )
