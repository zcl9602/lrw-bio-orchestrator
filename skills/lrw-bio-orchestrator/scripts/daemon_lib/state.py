"""任务状态持久化、脚本 SHA256 哈希锁、日志去噪、进程探活与目标配置解析。"""

from __future__ import annotations

import ctypes
import datetime as dt
import hashlib
import json
import os
import re
import signal
import subprocess
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .core import (
    DEFAULT_SESSION_CACHE_TTL_SEC,
    DEFAULT_SESSION_MAX_TURNS,
    IS_WINDOWS,
    model_family_base,
    now_iso,
    read_text_utf8,
    write_text_utf8_lf,
)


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


def detect_current_conversation_id(explicit: str | None = None) -> str:
    """自动读取当前 Antigravity 会话 ID（优先根会话 ID，使子代理命令也归属到用户当前会话）。"""
    for cand in (
        explicit,
        os.environ.get("LRW_BIO_CONVERSATION_ID"),
        os.environ.get("ANTIGRAVITY_ROOT_CONVERSATION_ID"),
        os.environ.get("ANTIGRAVITY_CONVERSATION_ID"),
    ):
        val = str(cand or "").strip()
        if val:
            return val
    src_meta = os.environ.get("ANTIGRAVITY_SOURCE_METADATA")
    if src_meta:
        try:
            obj = json.loads(src_meta)
            if isinstance(obj, dict):
                for k in ("rootConversationId", "conversationId"):
                    v = str(obj.get(k) or "").strip()
                    if v:
                        return v
                tool_obj = obj.get("tool")
                if isinstance(tool_obj, dict):
                    v2 = str(tool_obj.get("conversationId") or "").strip()
                    if v2:
                        return v2
        except Exception:
            pass
    return ""


def stamp_watch_conversation_id(state: dict[str, Any], explicit: str | None = None) -> str:
    """将当前会话 ID 绑定进 job_watch.json，供侧边栏严格按会话隔离展示。"""
    cid = detect_current_conversation_id(explicit)
    if not cid:
        return str(state.get("conversation_id") or "").strip()
    if not state.get("conversation_id"):
        state["conversation_id"] = cid
    existing = state.get("conversation_ids")
    cids = [str(x).strip() for x in (existing if isinstance(existing, list) else []) if str(x).strip()]
    if state.get("conversation_id") and str(state["conversation_id"]) not in cids:
        cids.insert(0, str(state["conversation_id"]))
    if cid not in cids:
        cids.append(cid)
    state["conversation_ids"] = cids
    return cid


def get_panel_registry_path() -> Path:
    custom = os.environ.get("LRW_BIO_TASK_REGISTRY")
    if custom:
        return Path(custom).expanduser().resolve()
    return (Path.home() / ".lrw-bio-orchestrator" / "task_registry.json").resolve()


def register_task_for_panel(task_dir: Path, conversation_id: str | None = None) -> None:
    """将真实任务目录及其所属会话 ID 自动登记到本机面板注册表（跳过系统临时目录中的单测沙箱，零 Token 供会话面板秒级发现）。"""
    try:
        resolved = task_dir.resolve()
        tmp_root = Path(tempfile.gettempdir()).resolve()
        if not os.environ.get("LRW_BIO_TASK_REGISTRY") and (resolved == tmp_root or tmp_root in resolved.parents):
            return
        reg_path = get_panel_registry_path()
        reg_path.parent.mkdir(parents=True, exist_ok=True)
        entries: list[dict[str, Any]] = []
        if reg_path.is_file():
            raw = json.loads(read_text_utf8(reg_path, lossy=True))
            if isinstance(raw, dict) and isinstance(raw.get("tasks"), list):
                entries = [x for x in raw["tasks"] if isinstance(x, dict) and x.get("path")]
        norm_p = str(resolved)
        prev_entry = next((x for x in entries if str(x.get("path")) == norm_p), {})
        cids: list[str] = [
            str(x).strip()
            for x in (prev_entry.get("conversation_ids") or [])
            if str(x).strip()
        ]
        wf = resolved / "state" / "job_watch.json"
        if wf.is_file():
            try:
                wdoc = json.loads(wf.read_text(encoding="utf-8-sig"))
                for wc in [wdoc.get("conversation_id"), *(wdoc.get("conversation_ids") or [])]:
                    wcs = str(wc or "").strip()
                    if wcs and wcs not in cids:
                        cids.append(wcs)
            except Exception:
                pass
        cur_cid = detect_current_conversation_id(conversation_id)
        if cur_cid and cur_cid not in cids:
            cids.append(cur_cid)

        entries = [x for x in entries if str(x.get("path")) != norm_p]
        rec: dict[str, Any] = {"path": norm_p, "name": resolved.name, "updated_at": now_iso()}
        if cids:
            rec["conversation_ids"] = cids
        entries.insert(0, rec)
        entries = entries[:80]
        tmp_f = reg_path.with_name(f"task_registry.{os.getpid()}.tmp")
        write_text_utf8_lf(tmp_f, json.dumps({"tasks": entries}, ensure_ascii=False, indent=2) + "\n")
        tmp_f.replace(reg_path)
    except Exception:
        pass


def save_watch_state(task_dir: Path, state: dict[str, Any]) -> None:
    state_dir = task_dir / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    watch_file = state_dir / "job_watch.json"
    prev_phase = ""
    if watch_file.is_file():
        try:
            old_doc = json.loads(watch_file.read_text(encoding="utf-8-sig"))
            prev_phase = str(old_doc.get("phase") or "")
            if not state.get("conversation_ids") and old_doc.get("conversation_ids"):
                state["conversation_ids"] = list(old_doc["conversation_ids"])
            if not state.get("conversation_id") and old_doc.get("conversation_id"):
                state["conversation_id"] = old_doc["conversation_id"]
        except Exception:
            prev_phase = ""
    cid = stamp_watch_conversation_id(state)
    state["updated_at"] = now_iso()
    tmp = state_dir / f"job_watch.{os.getpid()}.tmp"
    try:
        write_text_utf8_lf(tmp, json.dumps(state, ensure_ascii=False, indent=2))
        tmp.replace(watch_file)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    new_phase = str(state.get("phase") or "")
    register_task_for_panel(task_dir, conversation_id=cid or None)
    if new_phase and new_phase != prev_phase:
        tag = "异常" if new_phase in ALERT_PHASES else "摘要"
        print(
            f"[{tag}] {task_dir.name}: {prev_phase or 'INIT'} -> {new_phase} (attempt={state.get('attempt', 0)})",
            flush=True,
        )


def get_saved_conversation_state(
    watch: dict[str, Any] | None,
    session_key: str | None,
    resolved_model: str,
    *,
    max_idle_sec: int | None = DEFAULT_SESSION_CACHE_TTL_SEC,
    max_turns: int | None = DEFAULT_SESSION_MAX_TURNS,
) -> tuple[str | None, str | None, float | None]:
    """
    查询已保存会话状态，返回 `(warm_cid, expired_cid, idle_sec)`：
    - 按模型家族（`model_family_base`）匹配，允许同底座跨档位（如 `gemini-4-neon-high` ↔ `gemini-4-neon-medium`）复用会话与缓存；
    - 当 `updated_at` 闲置时间超过 `max_idle_sec`（默认 ~55 分钟缓存热窗口）或连续续聊轮次达到 `max_turns`（默认 6 轮防雪球）时，
      不返回 `warm_cid`，改返回 `expired_cid` 供调用方新开轻量会话并按需 `@[conversation:...]` 引用，避免冷读或雪球膨胀。
    """
    if not watch or not session_key:
        return None, None, None
    convs = watch.get("conversations")
    if not isinstance(convs, dict):
        return None, None, None
    entry = convs.get(session_key)
    if not isinstance(entry, dict):
        return None, None, None
    cid = str(entry.get("id") or "").strip()
    saved_model = str(entry.get("model") or "").strip()
    if not cid or not saved_model:
        return None, None, None
    if model_family_base(saved_model) != model_family_base(resolved_model):
        return None, None, None

    idle_sec: float | None = None
    raw_updated = str(entry.get("updated_at") or "").strip()
    if raw_updated:
        try:
            updated_dt = dt.datetime.fromisoformat(raw_updated)
            if updated_dt.tzinfo is None:
                updated_dt = updated_dt.replace(tzinfo=dt.timezone.utc)
            now_utc = dt.datetime.now(dt.timezone.utc)
            idle_sec = max(0.0, (now_utc - updated_dt.astimezone(dt.timezone.utc)).total_seconds())
        except Exception:
            idle_sec = None

    if max_idle_sec is not None and max_idle_sec > 0 and idle_sec is not None and idle_sec > max_idle_sec:
        return None, cid, idle_sec
    try:
        turns = int(entry.get("turns") or 0)
    except Exception:
        turns = 0
    if max_turns is not None and max_turns > 0 and turns >= max_turns:
        return None, cid, idle_sec
    return cid, None, idle_sec


def get_saved_conversation_id(
    watch: dict[str, Any] | None,
    session_key: str | None,
    resolved_model: str,
    *,
    max_idle_sec: int | None = DEFAULT_SESSION_CACHE_TTL_SEC,
    max_turns: int | None = DEFAULT_SESSION_MAX_TURNS,
) -> str | None:
    warm_cid, _, _ = get_saved_conversation_state(
        watch,
        session_key,
        resolved_model,
        max_idle_sec=max_idle_sec,
        max_turns=max_turns,
    )
    return warm_cid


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
    prev = convs.get(session_key)
    prev_turns = 0
    if isinstance(prev, dict) and str(prev.get("id") or "").strip() == str(conv_id):
        try:
            prev_turns = int(prev.get("turns") or 1)
        except Exception:
            prev_turns = 1
    convs[session_key] = {
        "id": str(conv_id),
        "model": resolved_model,
        "turns": prev_turns + 1,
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
        if max_lines <= 2:
            return "\n".join(deduped[-max(1, max_lines):])
        head_n = min(20, max(1, max_lines // 3))
        tail_n = max(1, max_lines - head_n)
        head_part = deduped[:head_n]
        tail_part = deduped[-tail_n:]
        omitted = max(0, len(deduped) - head_n - tail_n)
        return "\n".join(head_part + [f"... [中间省略 {omitted} 行] ..."] + tail_part)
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
    """过滤有效调度参数；默认不附带 mem/time，仅当用户显式指定时原样透传。"""
    if not batch:
        return {}
    return {k: v for k, v in batch.items() if k in WS_SUBMIT_BATCH_KEYS and v not in (None, "")}


class TaskProcessLock:
    """同任务目录单实例 PID 锁（state/daemon.lock），防止误双开并发踩踏 job_watch.json 与远端目录。"""

    def __init__(self, task_dir: Path):
        self.lock_file = task_dir / "state" / "daemon.lock"
        self._acquired = False

    def __enter__(self) -> "TaskProcessLock":
        self.lock_file.parent.mkdir(parents=True, exist_ok=True)
        my_pid = os.getpid()
        if self.lock_file.is_file():
            try:
                old = json.loads(self.lock_file.read_text(encoding="utf-8-sig"))
                old_pid = int(old.get("pid") or 0)
            except Exception:
                old_pid = 0
            if old_pid and old_pid != my_pid and is_local_pid_alive(old_pid):
                raise RuntimeError(
                    f"检测到另一守护进程 (PID={old_pid}) 正在操作此任务目录，已拒绝双开以防状态踩踏。\n"
                    f"  - 锁文件: {self.lock_file}\n"
                    "  - 如需查看进度请运行 `daemon_runner.py status`；确认旧进程已异常僵死可先结束该 PID 后重试。"
                )
        payload = {"pid": my_pid, "acquired_at": now_iso()}
        tmp = self.lock_file.with_name(f"daemon.{my_pid}.lock.tmp")
        try:
            write_text_utf8_lf(tmp, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
            tmp.replace(self.lock_file)
        except Exception:
            tmp.unlink(missing_ok=True)
            raise
        self._acquired = True
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if not self._acquired:
            return
        try:
            if self.lock_file.is_file():
                cur = json.loads(self.lock_file.read_text(encoding="utf-8-sig"))
                if int(cur.get("pid") or 0) == os.getpid():
                    self.lock_file.unlink(missing_ok=True)
        except Exception:
            pass
        self._acquired = False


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
