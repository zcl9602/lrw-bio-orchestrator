"""会话级任务四态分类排序（正在运行/未启动/已完成/错误）、总览与子任务三视图及各 Agent 角色产出数据组装。"""

from __future__ import annotations

import base64
import datetime as dt
import os
import re
from pathlib import Path
from typing import Any

from .agent_config import (
    build_agent_roster_snapshot,
    compute_pipeline_stages_state,
    detect_co_pi_completed,
)
from .core import (
    DEFAULT_CODE_CONFIRM_TIMEOUT_SEC,
    now_iso,
    read_text_utf8,
)
from .panel_agent_outputs import build_agent_outputs_map
from .panel_code_digest import build_final_code_view_cached as build_final_code_view
from .panel_disk_cache import flush_panel_disk_cache
from .panel_session import (
    ACTIVE_RUN_PHASES as ACTIVE_BUCKET_PHASES,
    discover_session_tasks as _discover_session_tasks_full,
    get_brain_root,
    is_task_daemon_alive,
    is_task_dir,
    resolve_session_and_candidates,
    scan_conversation_transcript_context,
)
from .project_map import resolve_project_map_path
from .state import (
    denoise_log_text,
    list_clean_script_files,
    load_watch_state,
    parse_spec_header,
)
from .walkthrough import WALKTHROUGH_FILENAME

__all__ = [
    "build_panel_snapshot",
    "build_task_detail_payload",
    "classify_task_status_bucket",
    "discover_present_html_files",
    "discover_result_figures",
    "discover_session_tasks",
    "file_uri",
    "get_brain_root",
    "is_task_daemon_alive",
    "is_task_dir",
    "resolve_session_conversation_id",
    "scan_conversation_transcript_context",
]

SERVER_EXEC_PHASES = {"RUNNING", "PROBING"}
DONE_PHASES = {"COMPLETED", "ARRAY_COMPLETED"}
ERROR_PHASES = {
    "EXEC_FAILED",
    "CIRCUIT_BROKEN",
    "ESCALATED_STATIC_REVIEW",
    "ESCALATED_DATA_ANOMALY",
    "AUDIT_RETRY",
    "AUDIT_ERROR",
    "ESCALATED",
    "UNKNOWN_NEEDS_CHECK",
    "CANCELLED",
}

BUCKET_LABELS = {
    "running": "正在运行",
    "not_started": "未启动",
    "completed": "已完成",
    "error": "错误",
}
BUCKET_SORT_RANK = {
    "running": 0,
    "not_started": 1,
    "completed": 2,
    "error": 3,
}

_FIGURES_CACHE: dict[tuple[str, int, float], list[dict[str, Any]]] = {}


def file_uri(p: Path) -> str:
    return Path(os.path.abspath(str(p))).as_uri()


def classify_task_status_bucket(phase: str, daemon_alive: bool, handle_id: str) -> tuple[str, str, int]:
    """将任务严格归为四态：正在运行(0) -> 未启动(1) -> 已完成(2) -> 错误(3)。"""
    p = (phase or "INIT").upper()
    if p in ERROR_PHASES:
        return ("error", BUCKET_LABELS["error"], BUCKET_SORT_RANK["error"])
    if p in DONE_PHASES:
        return ("completed", BUCKET_LABELS["completed"], BUCKET_SORT_RANK["completed"])
    if p in ACTIVE_BUCKET_PHASES or daemon_alive:
        return ("running", BUCKET_LABELS["running"], BUCKET_SORT_RANK["running"])
    return ("not_started", BUCKET_LABELS["not_started"], BUCKET_SORT_RANK["not_started"])


def resolve_session_conversation_id(
    explicit_cid: str | None = None,
    meta: dict[str, Any] | None = None,
    selected_task_dir: str | None = None,
    host_project_id: str | None = None,
) -> str:
    cid, _, _ = resolve_session_and_candidates(
        explicit_cid=explicit_cid,
        meta=meta,
        selected_task_dir=selected_task_dir,
        host_project_id=host_project_id,
    )
    return cid


def discover_session_tasks(
    *,
    conversation_id: str,
    hint_task_dir: str | None = None,
    cid_confirmed: bool = True,
) -> tuple[list[Path], Path | None, bool]:
    tasks, proj, has_co_pi, _ = _discover_session_tasks_full(
        conversation_id=conversation_id,
        hint_task_dir=hint_task_dir,
        cid_confirmed=cid_confirmed,
    )
    return tasks, proj, has_co_pi


def _stage_order_tuple(name: str) -> tuple[int, str]:
    m = re.match(r"^(?:stage[_-]?)?(\d{1,3}[a-zA-Z]?)[_.-]", name, re.I)
    if not m:
        m2 = re.search(r"[_-](?:stage[_-]?)?(\d{2}[a-zA-Z]?)[_-]", name, re.I)
        token = m2.group(1) if m2 else ""
    else:
        token = m.group(1)
    if token:
        nm = re.match(r"^(\d+)(.*)$", token)
        if nm:
            return (int(nm.group(1)), f"{nm.group(2).lower()}_{name.lower()}")
    return (999, name.lower())


def _extract_stage_tag(name: str, idx: int) -> str:
    m = re.match(r"^(?:stage[_-]?)?(\d{1,2}[a-zA-Z]?)[_.-]", name, re.I)
    if m:
        return f"STAGE {m.group(1).upper().zfill(2)}"
    m2 = re.search(r"[_-](?:stage[_-]?)?(\d{2}[a-zA-Z]?)[_-]", name, re.I)
    if m2:
        return f"STAGE {m2.group(1).upper()}"
    return f"TASK {idx + 1:02d}"


def _clean_summary_line(raw: str) -> str:
    s = re.sub(r"^[-*•\d.)>\s]+", "", raw.strip())
    s = re.sub(r"\*\*([^*]+)\*\*", r"\1", s)
    return s.replace("**", "").strip()


def _extract_one_line_task_summary(td: Path) -> str:
    for fn in ("README.md", "01_spec.md", "01_method_draft.md", "00_request.md"):
        fp = td / fn
        if not fp.is_file():
            continue
        for ln in read_text_utf8(fp, lossy=True).splitlines()[:45]:
            s = ln.strip()
            if not s or s.startswith(("#", "---", "```", ">", "STATUS:", "NEED_")):
                continue
            if re.match(r"^[-*]?\s*[A-Z_]{3,}\s*:", s):
                continue
            clean = _clean_summary_line(s)
            if len(clean) >= 8:
                return clean[:135] + ("…" if len(clean) > 135 else "")
    return "等待立项规格书或脚本产出。"


def discover_present_html_files(td: Path, proj_root: Path | None = None) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    seen: set[Path] = set()

    def _scan_dir(base: Path, scope: str, subdirs: tuple[str, ...]) -> None:
        if not base.is_dir():
            return
        cands: list[Path] = list(sorted(base.glob("*.html")))
        for sd in subdirs:
            sub = base / sd
            if sub.is_dir():
                cands.extend(sorted(sub.glob("*.html")))
        for hp in cands:
            rp = hp.resolve()
            if rp in seen or rp.name.startswith(".") or rp.name == "bio_panel.html":
                continue
            seen.add(rp)
            found.append({
                "label": rp.name,
                "path": str(rp),
                "uri": file_uri(rp),
                "size_kb": round(rp.stat().st_size / 1024.0, 1),
                "scope": scope,
            })

    _scan_dir(td, "task", ("docs", "results", "figures", "reports", "presentation"))
    if proj_root is not None and proj_root.resolve() != td.resolve():
        _scan_dir(proj_root.resolve(), "project", ("docs", "reports", "presentation", "present", "html"))
    return found[:12]


def discover_result_figures(td: Path, inline_limit: int = 3) -> list[dict[str, Any]]:
    cand_files: list[Path] = []
    seen_p: set[Path] = set()
    max_mt = 0.0
    for d in (td / "figures", td / "results" / "figures", td / "workspace" / "results" / "figures", td / "workspace" / "figures"):
        if not d.is_dir():
            continue
        for fp in sorted(d.iterdir()):
            if not fp.is_file() or fp.name.startswith("."):
                continue
            if fp.suffix.lower() not in (".png", ".webp", ".svg", ".pdf"):
                continue
            rp = fp.resolve()
            if rp not in seen_p:
                seen_p.add(rp)
                cand_files.append(rp)
                max_mt = max(max_mt, rp.stat().st_mtime)

    cache_key = (str(td.resolve()), len(cand_files), max_mt)
    if cache_key in _FIGURES_CACHE:
        return _FIGURES_CACHE[cache_key]

    figs: list[dict[str, Any]] = []
    inlined = 0
    for rp in cand_files[:16]:
        ext = rp.suffix.lower()
        sz = rp.stat().st_size
        preview_uri = ""
        if ext in (".png", ".webp") and sz <= 920_000 and inlined < inline_limit:
            mime = "image/png" if ext == ".png" else "image/webp"
            preview_uri = f"data:{mime};base64,{base64.b64encode(rp.read_bytes()).decode('ascii')}"
            inlined += 1
        figs.append({
            "label": rp.name,
            "path": str(rp),
            "uri": file_uri(rp),
            "ext": ext.lstrip(".").upper(),
            "size_kb": round(sz / 1024.0, 1),
            "preview_data_uri": preview_uri,
        })
    if len(_FIGURES_CACHE) > 48:
        _FIGURES_CACHE.clear()
    _FIGURES_CACHE[cache_key] = figs
    return figs


def _collect_recent_log_tail(td: Path, watch: dict[str, Any]) -> str:
    state_dir = td / "state"
    chunks: list[str] = []
    lp = watch.get("last_poll") if isinstance(watch.get("last_poll"), dict) else {}
    if lp.get("status"):
        sig_s = f" | signatures={lp['signatures']}" if lp.get("signatures") else ""
        node_s = f" | node={lp['hostname']}" if lp.get("hostname") else ""
        chunks.append(f"[最近轮询 @ {lp.get('checked_at', '')}] status={lp.get('status')}{node_s}{sig_s}")

    live_log = state_dir / "daemon_live.log"
    err_logs = sorted(state_dir.glob("err_attempt_*.log"))
    chosen_log = live_log if live_log.is_file() else (err_logs[-1] if err_logs else None)
    if chosen_log is not None and chosen_log.is_file():
        try:
            sz = chosen_log.stat().st_size
            with chosen_log.open("rb") as fh:
                if sz > 24_000:
                    fh.seek(sz - 24_000)
                tail_raw = fh.read().decode("utf-8", errors="replace")
            denoised = denoise_log_text(tail_raw, max_lines=20).strip()
            if denoised:
                chunks.append(f"--- {chosen_log.name} ---\n{denoised}")
        except Exception:
            pass
    return "\n\n".join(chunks)


def build_task_detail_payload(
    td: Path,
    *,
    proj_root: Path | None = None,
    session_has_co_pi: bool = False,
    co_pi_excerpt: str = "",
) -> dict[str, Any]:
    td = td.resolve()
    w = load_watch_state(td)
    phase = str(w.get("phase") or ("SPEC_READY" if (td / "01_spec.md").is_file() else "INIT")).upper()
    tgt = w.get("target") or {}
    rec = w.get("receipt") or {}
    daemon_alive = is_task_daemon_alive(td)
    handle_id = str(rec.get("job_id") or rec.get("task_id") or rec.get("pid") or "-")
    bucket, bucket_label, _ = classify_task_status_bucket(phase, daemon_alive, handle_id)
    co_pi_done = detect_co_pi_completed(td, w, session_has_co_pi=session_has_co_pi)

    remaining_sec: int | None = None
    since_raw = str(w.get("pending_confirm_since") or "").strip()
    if phase == "WAITING_CODE_CONFIRM" and since_raw:
        try:
            since_dt = dt.datetime.fromisoformat(since_raw)
            if since_dt.tzinfo is None:
                since_dt = since_dt.replace(tzinfo=dt.timezone.utc)
            elapsed = (dt.datetime.now(dt.timezone.utc) - since_dt.astimezone(dt.timezone.utc)).total_seconds()
            remaining_sec = max(0, int(DEFAULT_CODE_CONFIRM_TIMEOUT_SEC - elapsed))
        except Exception:
            remaining_sec = DEFAULT_CODE_CONFIRM_TIMEOUT_SEC

    brief_file = td / "state" / "latest_brief.md"
    brief_text = read_text_utf8(brief_file, lossy=True).strip()[:12000] if brief_file.is_file() else ""
    brief_mtime = (
        dt.datetime.fromtimestamp(brief_file.stat().st_mtime).astimezone().isoformat(timespec="seconds")
        if brief_file.is_file()
        else ""
    )

    readme_file = td / "README.md"
    readme_txt = read_text_utf8(readme_file, lossy=True).strip()[:14000] if readme_file.is_file() else ""
    audit_file = td / "02_audit_result.md"
    audit_txt = read_text_utf8(audit_file, lossy=True).strip()[:10000] if audit_file.is_file() else ""
    esc_file = td / "03_escalation.md"
    esc_txt = read_text_utf8(esc_file, lossy=True).strip()[:4000] if esc_file.is_file() else ""

    spec_file = td / "01_spec.md"
    spec_meta = parse_spec_header(spec_file) if spec_file.is_file() else {}
    pm_file = resolve_project_map_path(td, spec_meta=spec_meta)

    task_htmls = discover_present_html_files(td, None)
    all_htmls_for_viz = discover_present_html_files(td, proj_root)
    figures = discover_result_figures(td)
    has_results = bool(
        bucket == "completed"
        or readme_txt
        or ("STATUS: PASS" in audit_txt[:200].upper())
        or task_htmls
        or figures
    )

    files_links: list[dict[str, str]] = []
    for label, cand in [
        ("01_spec.md", spec_file),
        ("01b_code_walkthrough.md", td / WALKTHROUGH_FILENAME),
        ("README.md", readme_file),
        ("02_audit_result.md", audit_file),
        ("03_escalation.md", esc_file),
        ("provenance.json", td / "state" / "provenance.json"),
        ("PROJECT_MAP.md", pm_file),
    ]:
        if cand.is_file():
            files_links.append({"label": label, "path": str(cand), "uri": file_uri(cand)})

    backend = str(tgt.get("backend") or rec.get("backend") or "-")
    workspace = str(tgt.get("workspace") or rec.get("workspace_name") or "-")
    compute_node = str((w.get("last_poll") or {}).get("hostname") or rec.get("compute_node") or "-")
    code_view = build_final_code_view(td, w)
    agent_outputs = build_agent_outputs_map(
        td,
        watch=w,
        pm_file=pm_file if pm_file.is_file() else None,
        code_view=code_view,
        brief_text=brief_text,
        brief_updated_at=brief_mtime,
        figures=figures,
        present_html_files=all_htmls_for_viz,
        co_pi_done=co_pi_done,
        co_pi_transcript_excerpt=co_pi_excerpt,
    )

    return {
        "task_dir": str(td),
        "name": td.name,
        "summary": _extract_one_line_task_summary(td),
        "phase": phase,
        "bucket": bucket,
        "bucket_label": bucket_label,
        "attempt": int(w.get("attempt") or 0),
        "updated_at": str(w.get("updated_at") or ""),
        "daemon_alive": daemon_alive,
        "backend": backend,
        "workspace": workspace,
        "route": str(tgt.get("lrw_route") or rec.get("handle_type") or "-"),
        "handle_id": handle_id,
        "compute_node": compute_node,
        "co_pi_done": co_pi_done,
        "sha_locked": bool(w.get("approved_sha256") or (td / "state" / "approved.sha256").is_file()),
        "provenance_ready": (td / "state" / "provenance.json").is_file(),
        "approved_sha256": str(w.get("approved_sha256") or "")[:16],
        "confirmed_count": len(w.get("confirmed_file_shas") or {}),
        "waiting_confirm": phase == "WAITING_CODE_CONFIRM",
        "confirm_remaining_sec": remaining_sec,
        "walkthrough_text": code_view["walkthrough_md"],
        "brief_text": brief_text,
        "brief_updated_at": brief_mtime,
        "escalation_text": esc_txt,
        "log_tail": _collect_recent_log_tail(td, w),
        "code_view": code_view,
        "agent_outputs": agent_outputs,
        "result_view": {
            "ready": has_results,
            "conclusion_md": readme_txt or audit_txt or brief_text,
            "source_label": "README.md" if readme_txt else ("02_audit_result.md" if audit_txt else "状态总结"),
            "present_html_files": task_htmls,
            "figures": figures,
        },
        "files": files_links,
    }


def _extract_project_goal_summary(pm_text: str, tasks: list[Path]) -> str:
    if pm_text:
        kept: list[str] = []
        in_sec1 = False
        for raw in pm_text.splitlines():
            ln = raw.strip()
            if not ln:
                continue
            if ln.startswith("## "):
                if any(k in ln for k in ("1", "一", "目标", "科学问题", "总览", "Overview")):
                    in_sec1 = True
                    continue
                if in_sec1 and kept:
                    break
            if ln.startswith(("# ", "|", "---", "```", "<!--")):
                continue
            clean = _clean_summary_line(ln)
            if len(clean) >= 8:
                kept.append(clean)
                if len(kept) >= 3:
                    break
        if kept:
            return " ".join(kept)[:360]
    return _extract_one_line_task_summary(tasks[0]) if tasks else ""


def build_panel_snapshot(
    data_dir: Path | None,
    *,
    selected_task_dir: str | None = None,
    conversation_id: str | None = None,
    meta: dict[str, Any] | None = None,
    host_project_id: str | None = None,
    manual_switch_able: bool = False,
) -> dict[str, Any]:
    _ = data_dir
    eff_cid, cid_confirmed, candidate_sessions = resolve_session_and_candidates(
        explicit_cid=conversation_id,
        meta=meta,
        selected_task_dir=selected_task_dir,
        host_project_id=host_project_id,
        manual_switch_able=manual_switch_able,
    )
    tasks, proj_root, session_has_co_pi, co_pi_excerpt = _discover_session_tasks_full(
        conversation_id=eff_cid,
        hint_task_dir=selected_task_dir,
        cid_confirmed=cid_confirmed,
    )

    pm_file: Path | None = None
    if proj_root and (proj_root / "PROJECT_MAP.md").is_file():
        pm_file = (proj_root / "PROJECT_MAP.md").resolve()
    elif tasks:
        cand_pm = resolve_project_map_path(tasks[0])
        if cand_pm.is_file():
            pm_file = cand_pm.resolve()
            proj_root = pm_file.parent.resolve()
    pm_text = read_text_utf8(pm_file, lossy=True).strip()[:12000] if (pm_file and pm_file.is_file()) else ""

    raw_items: list[tuple[tuple[int, int, str], dict[str, Any], Path]] = []
    server_running_dirs: list[Path] = []

    for idx, td in enumerate(tasks):
        w = load_watch_state(td)
        phase = str(w.get("phase") or ("SPEC_READY" if (td / "01_spec.md").is_file() else "INIT")).upper()
        tgt = w.get("target") or {}
        rec = w.get("receipt") or {}
        alive = is_task_daemon_alive(td)
        hid = str(rec.get("job_id") or rec.get("task_id") or rec.get("pid") or "-")
        bucket, bucket_label, rank = classify_task_status_bucket(phase, alive, hid)
        is_srv_running = phase in SERVER_EXEC_PHASES or (alive and hid != "-" and bucket == "running")
        if is_srv_running:
            server_running_dirs.append(td)

        co_pi_ok = detect_co_pi_completed(td, w, session_has_co_pi=session_has_co_pi)
        own_htmls = discover_present_html_files(td, None)
        has_res = bool(bucket == "completed" or (td / "README.md").is_file() or own_htmls)
        has_code = bool(list_clean_script_files(td / "scripts") or (td / WALKTHROUGH_FILENAME).is_file())
        st_num, st_key = _stage_order_tuple(td.name)

        row = {
            "task_dir": str(td),
            "name": td.name,
            "stage_tag": _extract_stage_tag(td.name, idx),
            "project": proj_root.name if proj_root else td.parent.name,
            "summary": _extract_one_line_task_summary(td),
            "phase": phase,
            "bucket": bucket,
            "bucket_label": bucket_label,
            "attempt": int(w.get("attempt") or 0),
            "backend": str(tgt.get("backend") or rec.get("backend") or "-"),
            "workspace": str(tgt.get("workspace") or rec.get("workspace_name") or "-"),
            "handle_id": hid,
            "daemon_alive": alive,
            "is_server_running": is_srv_running,
            "co_pi_done": co_pi_ok,
            "updated_at": str(w.get("updated_at") or ""),
            "has_code": has_code,
            "has_results": has_res,
            "present_html_count": len(own_htmls),
            "waiting_confirm": phase == "WAITING_CODE_CONFIRM",
        }
        raw_items.append(((rank, st_num, st_key), row, td))

    raw_items.sort(key=lambda x: x[0])
    items = [x[1] for x in raw_items]
    ordered_paths = [x[2] for x in raw_items]

    chosen: Path | None = None
    if selected_task_dir:
        cand = Path(selected_task_dir).expanduser()
        if cand.exists() and cand.resolve() in ordered_paths:
            chosen = cand.resolve()
    if chosen is None and ordered_paths:
        waiting = next((Path(it["task_dir"]) for it in items if it["waiting_confirm"]), None)
        chosen = waiting or ordered_paths[0]

    chosen_watch = load_watch_state(chosen) if chosen is not None else {}
    detail = (
        build_task_detail_payload(
            chosen,
            proj_root=proj_root,
            session_has_co_pi=session_has_co_pi,
            co_pi_excerpt=co_pi_excerpt,
        )
        if chosen is not None
        else None
    )

    running_paths = [Path(it["task_dir"]) for it in items if it["bucket"] == "running"]
    focus_for_active = running_paths if running_paths else ordered_paths[:6]
    ov_code_list = [build_final_code_view(p, load_watch_state(p)) for p in focus_for_active]
    ov_status_list = []
    for p in focus_for_active:
        pw = load_watch_state(p)
        ptgt = pw.get("target") or {}
        prec = pw.get("receipt") or {}
        ov_status_list.append({
            "task_dir": str(p),
            "name": p.name,
            "phase": str(pw.get("phase") or "INIT").upper(),
            "attempt": int(pw.get("attempt") or 0),
            "backend": str(ptgt.get("backend") or prec.get("backend") or "-"),
            "workspace": str(ptgt.get("workspace") or prec.get("workspace_name") or "-"),
            "handle_id": str(prec.get("job_id") or prec.get("task_id") or prec.get("pid") or "-"),
            "compute_node": str((pw.get("last_poll") or {}).get("hostname") or prec.get("compute_node") or "-"),
            "log_tail": _collect_recent_log_tail(p, pw),
        })

    ov_brief_text = ""
    ov_brief_mtime = ""
    ov_brief_candidates = [
        *([proj_root / ".lrw_overview_brief.md"] if proj_root else []),
        *([p / "state" / "overview_brief.md" for p in focus_for_active]),
    ]
    for obf in ov_brief_candidates:
        if obf.is_file():
            ov_brief_text = read_text_utf8(obf, lossy=True).strip()[:14000]
            ov_brief_mtime = dt.datetime.fromtimestamp(obf.stat().st_mtime).astimezone().isoformat(timespec="seconds")
            break

    proj_htmls = discover_present_html_files(proj_root, None) if (proj_root and proj_root.is_dir()) else []
    completed_summaries: list[dict[str, str]] = []
    for p in ordered_paths:
        rf = p / "README.md"
        if rf.is_file():
            completed_summaries.append({
                "name": p.name,
                "excerpt": "\n".join(read_text_utf8(rf, lossy=True).strip().splitlines()[:32]),
                "uri": file_uri(rf),
                "path": str(rf),
            })

    srv_activity = {
        "is_running": bool(server_running_dirs),
        "running_count": len(server_running_dirs),
        "jump_scope": "overview" if len(server_running_dirs) > 1 else "task",
        "target_task_dir": str(server_running_dirs[0]) if server_running_dirs else (str(chosen) if chosen else ""),
    }

    overview = {
        "project_name": proj_root.name if proj_root else "当前会话项目",
        "project_root": str(proj_root) if proj_root else "",
        "scientific_goal": _extract_project_goal_summary(pm_text, ordered_paths),
        "project_map_path": str(pm_file) if pm_file else "",
        "project_map_uri": file_uri(pm_file) if pm_file else "",
        "project_map_text": pm_text,
        "present_html_files": proj_htmls,
        "counts": {
            "total": len(items),
            "running": sum(1 for it in items if it["bucket"] == "running"),
            "not_started": sum(1 for it in items if it["bucket"] == "not_started"),
            "completed": sum(1 for it in items if it["bucket"] == "completed"),
            "error": sum(1 for it in items if it["bucket"] == "error"),
            "waiting_confirm": sum(1 for it in items if it["waiting_confirm"]),
        },
        "views": {
            "is_running_only": bool(running_paths),
            "focus_count": len(focus_for_active),
            "code_items": ov_code_list,
            "status_items": ov_status_list,
            "brief_text": ov_brief_text,
            "brief_updated_at": ov_brief_mtime,
            "completed_results": completed_summaries,
        },
    }

    flush_panel_disk_cache()
    return {
        "generated_at": now_iso(),
        "conversation_id": eff_cid,
        "cid_confirmed": cid_confirmed,
        "candidate_sessions": candidate_sessions,
        "overview": overview,
        "server_activity": srv_activity,
        "tasks": items,
        "selected": detail,
        "pipeline": compute_pipeline_stages_state(chosen_watch, chosen, session_has_co_pi=session_has_co_pi),
        "agent_system": build_agent_roster_snapshot(chosen, chosen_watch, session_has_co_pi=session_has_co_pi),
    }
