"""会话级任务主动探测与严格隔离、全局地图总-分聚合，以及代码查看/任务状态/结果查看三视图数据组装。"""

from __future__ import annotations

import base64
import datetime as dt
import json
import os
import re
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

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
from .project_map import resolve_project_map_path
from .state import (
    calc_scripts_sha256,
    denoise_log_text,
    detect_current_conversation_id,
    get_panel_registry_path,
    is_local_pid_alive,
    list_clean_script_files,
    load_watch_state,
    parse_spec_header,
    register_task_for_panel,
)
from .walkthrough import WALKTHROUGH_FILENAME, WALKTHROUGH_WAIT_NOTICE


RUNNING_PHASES = {"RUNNING", "PROBING"}
DONE_PHASES = {"COMPLETED", "ARRAY_COMPLETED"}
ATTN_PHASES = {
    "WAITING_CODE_CONFIRM",
    "DEBATING",
    "NEED_HUMAN",
    "EXEC_FAILED",
    "ESCALATED_STATIC_REVIEW",
    "ESCALATED_DATA_ANOMALY",
    "AUDIT_RETRY",
    "AUDIT_ERROR",
    "CIRCUIT_BROKEN",
    "ESCALATED",
    "UNKNOWN_NEEDS_CHECK",
}

_PATH_TOKEN_RE = re.compile(
    r"(?:file:///[A-Za-z0-9_./:\\~%-]+|[A-Za-z]:(?:\\\\|/)[A-Za-z0-9_./\\~-]+|/(?:home|Users|share|data|mnt|work|scratch|projects?|var|opt|lustre|gpfs)[A-Za-z0-9_./~-]+)"
)


def file_uri(p: Path) -> str:
    return p.resolve().as_uri()


def is_task_dir(p: Path) -> bool:
    if not p.is_dir():
        return False
    return any(
        (p / rel).is_file()
        for rel in ("state/job_watch.json", "01_spec.md", "01_method_draft.md", "00_request.md", WALKTHROUGH_FILENAME)
    )


def is_task_daemon_alive(task_dir: Path) -> bool:
    lf = task_dir / "state" / "daemon.lock"
    if not lf.is_file():
        return False
    try:
        pid = int(json.loads(read_text_utf8(lf, lossy=True)).get("pid") or 0)
        return bool(pid and is_local_pid_alive(pid))
    except Exception:
        return False


def get_brain_root() -> Path:
    override = os.environ.get("LRW_BIO_BRAIN_DIR")
    if override:
        return Path(override).expanduser().resolve()
    if os.environ.get("LRW_BIO_TASK_REGISTRY"):
        return (Path(os.environ["LRW_BIO_TASK_REGISTRY"]).expanduser().resolve().parent / "__isolated_brain__")
    app_data = os.environ.get("ANTIGRAVITY_APP_DATA_DIR")
    if app_data:
        return (Path(app_data).expanduser() / "brain").resolve()
    return (Path.home() / ".gemini" / "antigravity" / "brain").resolve()


def _is_interactive_root_conversation(conv_dir: Path, child_ids: set[str]) -> bool:
    if conv_dir.name in child_ids:
        return False
    tr = conv_dir / ".system_generated" / "logs" / "transcript.jsonl"
    if not tr.is_file():
        return False
    try:
        with tr.open("r", encoding="utf-8", errors="replace") as fh:
            first_line = fh.readline().strip()
        if not first_line or "[无头守护模式硬约束]" in first_line:
            return False
        obj = json.loads(first_line)
        return str(obj.get("source") or "") == "USER_EXPLICIT"
    except Exception:
        return False


def resolve_session_conversation_id(
    explicit_cid: str | None = None,
    meta: dict[str, Any] | None = None,
    selected_task_dir: str | None = None,
) -> str:
    """
    解析面板当前所在的会话 ID：
    1. 优先取工具显式传入的 conversation_id 或宿主 _meta 中的会话标识；
    2. 其次取当前进程环境变量（单测或子进程直调场景）或显式传入 task_dir 已绑定的 conversation_id；
    3. 最后从 <appDataDir>/brain/ 自动定位最近活跃的根交互会话（排除 subagent 与无头 CLI 子会话）。
    """
    if explicit_cid and str(explicit_cid).strip():
        return str(explicit_cid).strip()
    if isinstance(meta, dict):
        for k in ("conversationId", "rootConversationId", "com.google.antigravity/conversationId"):
            v = str(meta.get(k) or "").strip()
            if v:
                return v
    env_cid = detect_current_conversation_id()
    if env_cid:
        return env_cid
    if selected_task_dir:
        cand = Path(selected_task_dir).expanduser()
        if is_task_dir(cand):
            w = load_watch_state(cand.resolve())
            w_cid = str(w.get("conversation_id") or "").strip()
            if w_cid:
                return w_cid

    brain = get_brain_root()
    if not brain.is_dir():
        return ""
    child_ids: set[str] = set()
    try:
        conv_dirs = [p for p in brain.iterdir() if p.is_dir()]
    except Exception:
        return ""
    for cd in conv_dirs:
        sa = cd / ".system_generated" / "subagents"
        if sa.is_dir():
            for f in sa.glob("*.json"):
                child_ids.add(f.stem)

    best_cid = ""
    best_mtime = -1.0
    for cd in conv_dirs:
        if not _is_interactive_root_conversation(cd, child_ids):
            continue
        tr = cd / ".system_generated" / "logs" / "transcript.jsonl"
        try:
            mt = tr.stat().st_mtime
        except Exception:
            continue
        if mt > best_mtime:
            best_mtime = mt
            best_cid = cd.name
    return best_cid


def _normalize_candidate_path(raw: str) -> Path | None:
    s = raw.strip().rstrip(".,;:'\"`)]}>\\")
    if not s:
        return None
    if s.startswith("file:///"):
        try:
            parsed = urlparse(s)
            p_str = unquote(parsed.path or "")
            if re.match(r"^/[A-Za-z]:/", p_str):
                p_str = p_str[1:]
            s = p_str
        except Exception:
            return None
    s = s.replace("\\\\", "\\")
    try:
        p = Path(s).expanduser()
        if p.exists():
            return p.resolve()
    except Exception:
        return None
    return None


def _scan_project_stage_tasks(proj_root: Path, out_set: set[Path], out_list: list[Path]) -> None:
    if not proj_root.is_dir():
        return
    skip = {".git", "node_modules", "__pycache__", ".pixi", ".venv", "venv", "results", "logs", "scripts", "state", "figures", "docs"}
    try:
        lvl1 = sorted(proj_root.iterdir())
    except Exception:
        return
    for ch in lvl1:
        if not ch.is_dir() or ch.name.startswith(".") or ch.name in skip:
            continue
        rp = ch.resolve()
        if is_task_dir(rp):
            if rp not in out_set:
                out_set.add(rp)
                out_list.append(rp)
        else:
            try:
                lvl2 = sorted(rp.iterdir())
            except Exception:
                continue
            for sub in lvl2:
                if sub.is_dir() and not sub.name.startswith(".") and sub.name not in skip:
                    srp = sub.resolve()
                    if is_task_dir(srp) and srp not in out_set:
                        out_set.add(srp)
                        out_list.append(srp)


def scan_conversation_transcript_context(conversation_id: str) -> tuple[list[Path], list[Path], bool]:
    """
    零 Token 扫描指定会话（及其直接创建的 subagent 与后台任务日志）在磁盘上触达的任务目录与项目根目录。
    返回 `(task_dirs, project_roots, session_has_co_pi)`，严格只读当前会话自己的目录，绝不跨会话串台。
    """
    if not conversation_id:
        return [], [], False
    brain = get_brain_root()
    conv_root = brain / conversation_id
    if not conv_root.is_dir():
        return [], [], False

    files_to_scan: list[Path] = []
    main_tr = conv_root / ".system_generated" / "logs" / "transcript.jsonl"
    if main_tr.is_file():
        files_to_scan.append(main_tr)
    tasks_log_dir = conv_root / ".system_generated" / "tasks"
    if tasks_log_dir.is_dir():
        files_to_scan.extend(sorted(tasks_log_dir.glob("*.log"), key=lambda x: x.stat().st_mtime, reverse=True)[:12])
    sa_dir = conv_root / ".system_generated" / "subagents"
    if sa_dir.is_dir():
        for sf in sorted(sa_dir.glob("*.json"))[:16]:
            sub_tr = brain / sf.stem / ".system_generated" / "logs" / "transcript.jsonl"
            if sub_tr.is_file():
                files_to_scan.append(sub_tr)

    raw_tokens: list[str] = []
    seen_tok: set[str] = set()
    has_co_pi = False

    for fp in files_to_scan:
        try:
            sz = fp.stat().st_size
            with fp.open("rb") as fh:
                # 超长会话读取头 256KB + 尾 1.5MB，保证开局项目路径与最新阶段任务都在毫秒级命中
                if sz > 1_800_000:
                    chunk = fh.read(262_144) + b"\n"
                    fh.seek(max(0, sz - 1_500_000))
                    chunk += fh.read()
                else:
                    chunk = fh.read()
            txt = chunk.decode("utf-8", errors="replace")
        except Exception:
            continue
        low = txt.lower()
        if "bio-co-pi" in low or "co_pi_review" in low or " co-pi " in low:
            has_co_pi = True
        for m in _PATH_TOKEN_RE.finditer(txt):
            tok = m.group(0)
            if tok not in seen_tok:
                seen_tok.add(tok)
                raw_tokens.append(tok)

    tasks_set: set[Path] = set()
    tasks_list: list[Path] = []
    proj_roots: list[Path] = []

    def _add_task(td: Path) -> None:
        rp = td.resolve()
        if rp not in tasks_set and is_task_dir(rp):
            tasks_set.add(rp)
            tasks_list.append(rp)
            pm = resolve_project_map_path(rp)
            if pm.is_file() and pm.parent.resolve() not in proj_roots:
                proj_roots.append(pm.parent.resolve())

    for tok in raw_tokens:
        p = _normalize_candidate_path(tok)
        if p is None:
            continue
        # 跳过插件源码目录与系统临时目录
        p_posix = p.as_posix().lower()
        if "/plugins/lrw-bio-orchestrator" in p_posix or "/antigravity/brain/" in p_posix:
            continue
        if p.is_file():
            if p.name == "PROJECT_MAP.md":
                pr = p.parent.resolve()
                if pr not in proj_roots:
                    proj_roots.append(pr)
                continue
            for anc in (p.parent, p.parent.parent):
                if is_task_dir(anc):
                    _add_task(anc)
                    break
        elif p.is_dir():
            if is_task_dir(p):
                _add_task(p)
            elif (p / "PROJECT_MAP.md").is_file():
                pr = p.resolve()
                if pr not in proj_roots:
                    proj_roots.append(pr)

    # 将本会话触达项目根目录（含 PROJECT_MAP.md）下的同项目分阶段子任务一并纳入总-分视图
    for pr in list(proj_roots):
        _scan_project_stage_tasks(pr, tasks_set, tasks_list)

    return tasks_list, proj_roots, has_co_pi


def discover_session_tasks(
    *,
    conversation_id: str,
    hint_task_dir: str | None = None,
) -> tuple[list[Path], list[Path], bool]:
    """
    严格按会话隔离发现当前会话内的全部任务（禁止跨会话展示其他项目的历史任务）：
    1. 主动扫描当前会话 `transcript.jsonl` 触达的任务与同项目分阶段任务（无需先跑 daemon_runner.py 也能即时发现）；
    2. 合并 `task_registry.json` / `job_watch.json` 中已绑定同一 `conversation_id` 的任务；
    3. 若当前会话显式传入 `hint_task_dir`（如主对话调用 `open_bio_panel(task_dir=...)`），将该任务自动绑定到当前会话并纳入同项目子任务。
    """
    seen: set[Path] = set()
    tasks: list[Path] = []
    proj_roots: list[Path] = []

    def _collect(td: Path) -> None:
        try:
            rp = td.resolve()
        except Exception:
            return
        if rp not in seen and is_task_dir(rp):
            seen.add(rp)
            tasks.append(rp)
            pm = resolve_project_map_path(rp)
            if pm.is_file() and pm.parent.resolve() not in proj_roots:
                proj_roots.append(pm.parent.resolve())

    if hint_task_dir:
        hp = Path(hint_task_dir).expanduser()
        if hp.exists():
            hp_r = hp.resolve()
            if is_task_dir(hp_r):
                if conversation_id:
                    register_task_for_panel(hp_r, conversation_id=conversation_id)
                _collect(hp_r)
            elif hp_r.is_dir():
                if (hp_r / "PROJECT_MAP.md").is_file() and hp_r not in proj_roots:
                    proj_roots.append(hp_r)
                _scan_project_stage_tasks(hp_r, seen, tasks)

    tr_tasks, tr_roots, has_co_pi = scan_conversation_transcript_context(conversation_id)
    for pr in tr_roots:
        if pr not in proj_roots:
            proj_roots.append(pr)
    for td in tr_tasks:
        _collect(td)

    reg_p = get_panel_registry_path()
    if reg_p.is_file():
        try:
            raw = json.loads(read_text_utf8(reg_p, lossy=True))
            for item in (raw.get("tasks") or []):
                if not isinstance(item, dict) or not item.get("path"):
                    continue
                cand = Path(str(item["path"]))
                if not is_task_dir(cand):
                    continue
                rp = cand.resolve()
                reg_cids = [str(x).strip() for x in (item.get("conversation_ids") or []) if str(x).strip()]
                w = load_watch_state(rp)
                for wc in [w.get("conversation_id"), *(w.get("conversation_ids") or [])]:
                    wcs = str(wc or "").strip()
                    if wcs and wcs not in reg_cids:
                        reg_cids.append(wcs)
                if conversation_id:
                    if conversation_id in reg_cids:
                        _collect(rp)
                elif not hint_task_dir and os.environ.get("LRW_BIO_TASK_REGISTRY"):
                    # 仅在无脑目录的隔离单测显式指定 LRW_BIO_TASK_REGISTRY 时兼容空会话读取
                    _collect(rp)
        except Exception:
            pass

    for pr in list(proj_roots):
        _scan_project_stage_tasks(pr, seen, tasks)

    # 按自然阶段编号排序（如 01_xxx -> 02_xxx -> 03_xxx），无阶段前缀按创建时间升序，符合总-分叙事脉络
    def _stage_sort_key(td: Path) -> tuple[int, str]:
        m = re.match(r"^(?:stage[_-]?)?(\d{1,3}[a-zA-Z]?)[_.-]", td.name, re.I)
        if not m:
            m2 = re.search(r"[_-](\d{2}[a-zA-Z]?)[_-]", td.name)
            token = m2.group(1) if m2 else ""
        else:
            token = m.group(1)
        if token:
            num_m = re.match(r"^(\d+)(.*)$", token)
            if num_m:
                return (int(num_m.group(1)), f"{num_m.group(2).lower()}_{td.name.lower()}")
        return (999, td.name.lower())

    tasks.sort(key=_stage_sort_key)
    return tasks[:40], proj_roots, has_co_pi


def _extract_stage_tag(name: str, idx: int) -> str:
    m = re.match(r"^(?:stage[_-]?)?(\d{1,2}[a-zA-Z]?)[_.-]", name, re.I)
    if m:
        return f"STAGE {m.group(1).upper().zfill(2)}"
    m2 = re.search(r"[_-](\d{2}[a-zA-Z]?)[_-]", name)
    if m2:
        return f"STAGE {m2.group(1).upper()}"
    return f"TASK {idx + 1:02d}"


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
            clean = re.sub(r"^[-*•\d.)\s]+", "", s)
            clean = re.sub(r"\*\*([^*]+)\*\*", r"\1", clean).strip()
            if len(clean) >= 8:
                return clean[:130] + ("…" if len(clean) > 130 else "")
    return "已登记任务目录，等待立项规格书或脚本产出。"


def discover_present_html_files(td: Path, proj_root: Path | None = None) -> list[dict[str, Any]]:
    """探测任务目录及项目根目录下由 present-html 生成的静态 HTML 汇报/结果文件。"""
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
            sz_kb = round(rp.stat().st_size / 1024.0, 1)
            found.append({
                "label": rp.name,
                "path": str(rp),
                "uri": file_uri(rp),
                "size_kb": sz_kb,
                "scope": scope,
            })

    _scan_dir(td, "task", ("docs", "results", "figures", "reports", "presentation"))
    if proj_root is not None and proj_root.resolve() != td.resolve():
        _scan_dir(proj_root.resolve(), "project", ("docs", "reports", "presentation", "present", "html"))
    return found[:12]


def discover_result_figures(td: Path, inline_limit: int = 3) -> list[dict[str, Any]]:
    """探测任务产出图表（对前几张 <=900KB 的 PNG/WebP 附带纯白画框内嵌 Base64 预览，零裂图）。"""
    figs: list[dict[str, Any]] = []
    seen: set[Path] = set()
    inlined = 0
    search_dirs = [
        td / "figures",
        td / "results" / "figures",
        td / "workspace" / "results" / "figures",
        td / "workspace" / "figures",
    ]
    for d in search_dirs:
        if not d.is_dir():
            continue
        for fp in sorted(d.iterdir()):
            if not fp.is_file() or fp.name.startswith("."):
                continue
            ext = fp.suffix.lower()
            if ext not in (".png", ".webp", ".svg", ".pdf"):
                continue
            rp = fp.resolve()
            if rp in seen:
                continue
            seen.add(rp)
            sz = rp.stat().st_size
            preview_uri = ""
            if ext in (".png", ".webp") and sz <= 920_000 and inlined < inline_limit:
                mime = "image/png" if ext == ".png" else "image/webp"
                b64 = base64.b64encode(rp.read_bytes()).decode("ascii")
                preview_uri = f"data:{mime};base64,{b64}"
                inlined += 1
            figs.append({
                "label": rp.name,
                "path": str(rp),
                "uri": file_uri(rp),
                "ext": ext.lstrip(".").upper(),
                "size_kb": round(sz / 1024.0, 1),
                "preview_data_uri": preview_uri,
            })
    return figs[:16]


def build_final_code_view(td: Path, watch: dict[str, Any]) -> dict[str, Any]:
    """提取工程师提交给用户/架构师审核的最终版本代表性执行命令、步骤简要解释与已锁 SHA 脚本列表。"""
    scripts_dir = td / "scripts"
    cur_sha, per_file_sha = calc_scripts_sha256(scripts_dir)
    approved_sha = str(watch.get("approved_sha256") or "")
    confirmed_sha = str(watch.get("confirmed_combined_sha256") or "")
    hist = watch.get("code_confirm_history") if isinstance(watch.get("code_confirm_history"), list) else []
    last_conf = hist[-1] if hist and isinstance(hist[-1], dict) else {}
    conf_by = str(last_conf.get("by") or "")

    phase = str(watch.get("phase") or "INIT").upper()
    if approved_sha and (not cur_sha or cur_sha == approved_sha):
        if "architect" in conf_by:
            ver_badge = "10m 架构师代审确认 + 异构审码已锁 SHA"
        else:
            ver_badge = "用户确认 + 异构审码已锁最终版 SHA"
    elif confirmed_sha and cur_sha == confirmed_sha:
        ver_badge = "10m 架构师代审已确认" if "architect" in conf_by else "用户已确认方案"
    elif phase == "WAITING_CODE_CONFIRM":
        ver_badge = "待确认最终代码方案"
    elif cur_sha:
        ver_badge = "脚本编写/审核中"
    else:
        ver_badge = "尚未生成脚本"

    # 1. 提取代表性主入口命令（commands.txt / run.sh / run.py / run.ps1）
    rep_cmds: list[str] = []
    entry_source = ""
    for entry_name in ("commands.txt", "run.sh", "run.py", "run.ps1"):
        ef = scripts_dir / entry_name
        if not ef.is_file():
            continue
        entry_source = f"scripts/{entry_name}"
        for raw_ln in read_text_utf8(ef, lossy=True).splitlines():
            s = raw_ln.strip()
            if not s or s.startswith("#!"):
                continue
            if s.startswith(("set -e", "set -u", "set -o", "export PYTHON", "cd ", "mkdir -p")):
                continue
            rep_cmds.append(raw_ln.rstrip())
            if len(rep_cmds) >= 38:
                break
        if rep_cmds:
            break

    # 2. 提取每个脚本的职责简述与代表性调用（供无 01b_code_walkthrough.md 的历史任务也能清晰展示）
    script_items: list[dict[str, Any]] = []
    for fp in list_clean_script_files(scripts_dir):
        rel = fp.relative_to(scripts_dir).as_posix()
        txt = read_text_utf8(fp, lossy=True)
        lines = txt.splitlines()
        brief_doc = ""
        m_doc = re.search(r'(?:"""|\'\'\')(.*?)(?:"""|\'\'\')', "\n".join(lines[:25]), re.S)
        if m_doc:
            first_doc_ln = next((x.strip() for x in m_doc.group(1).splitlines() if x.strip()), "")
            brief_doc = first_doc_ln[:140]
        if not brief_doc:
            for ln in lines[:18]:
                ls = ln.strip()
                if ls.startswith("#") and not ls.startswith("#!"):
                    cand_c = ls.lstrip("# ").strip()
                    if len(cand_c) >= 6 and not cand_c.startswith("===="):
                        brief_doc = cand_c[:140]
                        break
        script_items.append({
            "label": f"scripts/{rel}",
            "path": str(fp),
            "uri": file_uri(fp),
            "lines": len(lines),
            "sha": (per_file_sha.get(rel) or "")[:10],
            "summary": brief_doc,
        })

    # 3. 读取工程师提交给用户/架构师的走查解释（剥离末尾等待提示语，保留清晰解释与代表性代码）
    wt_file = td / WALKTHROUGH_FILENAME
    wt_clean = ""
    if wt_file.is_file():
        raw_wt = read_text_utf8(wt_file, lossy=True).strip()
        cleaned_lines = [
            ln for ln in raw_wt.splitlines()
            if WALKTHROUGH_WAIT_NOTICE not in ln
        ]
        wt_clean = "\n".join(cleaned_lines).strip()[:16000]

    arch_conf_file = td / "state" / "architect_code_confirm.md"
    arch_note = read_text_utf8(arch_conf_file, lossy=True).strip()[:1500] if arch_conf_file.is_file() else ""

    return {
        "has_code": bool(script_items or wt_clean),
        "version_badge": ver_badge,
        "sha_short": (approved_sha or confirmed_sha or cur_sha)[:12],
        "confirmed_by": conf_by,
        "entry_source": entry_source,
        "representative_commands": "\n".join(rep_cmds),
        "scripts": script_items,
        "walkthrough_md": wt_clean,
        "architect_confirm_note": arch_note,
    }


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
            denoised = denoise_log_text(tail_raw, max_lines=22).strip()
            if denoised:
                chunks.append(f"--- {chosen_log.name} 最新输出 ---\n{denoised}")
        except Exception:
            pass
    return "\n\n".join(chunks)


def build_task_detail_payload(
    td: Path,
    *,
    proj_root: Path | None = None,
    session_has_co_pi: bool = False,
) -> dict[str, Any]:
    """构建单个任务的代码查看 (`code_view`)、任务状态 (`status_view`) 与结果查看 (`result_view`) 完整数据。"""
    td = td.resolve()
    w = load_watch_state(td)
    phase = str(w.get("phase") or ("SPEC_READY" if (td / "01_spec.md").is_file() else "INIT")).upper()
    tgt = w.get("target") or {}
    rec = w.get("receipt") or {}
    daemon_alive = is_task_daemon_alive(td)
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

    spec_file = td / "01_spec.md"
    spec_meta = parse_spec_header(spec_file) if spec_file.is_file() else {}
    pm_file = resolve_project_map_path(td, spec_meta=spec_meta)
    eff_proj_root = proj_root or (pm_file.parent.resolve() if pm_file.is_file() else td.parent.resolve())

    present_htmls = discover_present_html_files(td, eff_proj_root)
    figures = discover_result_figures(td)
    has_results = bool(
        phase in DONE_PHASES
        or readme_txt
        or ("STATUS: PASS" in audit_txt[:200].upper())
        or any(h["scope"] == "task" for h in present_htmls)
        or figures
    )

    files_links: list[dict[str, str]] = []
    for label, cand in [
        ("01_spec.md", spec_file),
        ("01b_code_walkthrough.md", td / WALKTHROUGH_FILENAME),
        ("README.md", readme_file),
        ("02_audit_result.md", audit_file),
        ("03_escalation.md", td / "03_escalation.md"),
        ("co_pi_review.md", td / "state" / "co_pi_review.md"),
        ("data_recon.md", td / "state" / "data_recon.md"),
        ("provenance.json", td / "state" / "provenance.json"),
        ("PROJECT_MAP.md", pm_file),
    ]:
        if cand.is_file():
            files_links.append({"label": label, "path": str(cand), "uri": file_uri(cand)})

    handle_id = str(rec.get("job_id") or rec.get("task_id") or rec.get("pid") or "-")
    backend = str(tgt.get("backend") or rec.get("backend") or "-")
    workspace = str(tgt.get("workspace") or rec.get("workspace_name") or "-")
    compute_node = str((w.get("last_poll") or {}).get("hostname") or rec.get("compute_node") or "-")
    code_view = build_final_code_view(td, w)

    return {
        "task_dir": str(td),
        "name": td.name,
        "summary": _extract_one_line_task_summary(td),
        "phase": phase,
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
        "log_tail": _collect_recent_log_tail(td, w),
        "code_view": code_view,
        "result_view": {
            "ready": has_results,
            "conclusion_md": readme_txt or audit_txt or brief_text,
            "source_label": "README.md (终审归档报告)" if readme_txt else ("02_audit_result.md" if audit_txt else "Agent 总结"),
            "present_html_files": present_htmls,
            "figures": figures,
        },
        "files": files_links,
    }


def _extract_project_goal_summary(pm_text: str, tasks: list[Path]) -> str:
    if pm_text:
        lines = [ln.strip() for ln in pm_text.splitlines() if ln.strip()]
        kept: list[str] = []
        in_sec1 = False
        for ln in lines:
            if ln.startswith("## "):
                if any(k in ln for k in ("1", "一", "目标", "科学问题", "总览", "Overview")):
                    in_sec1 = True
                    continue
                if in_sec1 and kept:
                    break
            if ln.startswith(("# ", "|", "---", "```", "<!--")):
                continue
            clean = re.sub(r"^[-*•>\s]+", "", ln)
            clean = re.sub(r"\*\*([^*]+)\*\*", r"\1", clean).strip()
            if len(clean) >= 8:
                kept.append(clean)
                if len(kept) >= 3:
                    break
        if kept:
            return " ".join(kept)[:360]
    if tasks:
        return _extract_one_line_task_summary(tasks[0])
    return ""


def build_panel_snapshot(
    data_dir: Path | None,
    *,
    selected_task_dir: str | None = None,
    conversation_id: str | None = None,
    meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """构建严格绑定到当前会话的完整面板快照（架构 + 服务器运行贴纸 + 总-分全局地图 + 代码/状态/结果三视图）。"""
    _ = data_dir
    eff_cid = resolve_session_conversation_id(
        explicit_cid=conversation_id,
        meta=meta,
        selected_task_dir=selected_task_dir,
    )
    tasks, proj_roots, session_has_co_pi = discover_session_tasks(
        conversation_id=eff_cid,
        hint_task_dir=selected_task_dir,
    )

    pm_file: Path | None = None
    for pr in proj_roots:
        if (pr / "PROJECT_MAP.md").is_file():
            pm_file = (pr / "PROJECT_MAP.md").resolve()
            break
    if pm_file is None and tasks:
        cand_pm = resolve_project_map_path(tasks[0])
        if cand_pm.is_file():
            pm_file = cand_pm.resolve()

    proj_root = pm_file.parent if pm_file is not None else (proj_roots[0] if proj_roots else (tasks[0].parent if tasks else None))
    pm_text = read_text_utf8(pm_file, lossy=True).strip()[:12000] if (pm_file and pm_file.is_file()) else ""

    items: list[dict[str, Any]] = []
    running_items: list[dict[str, Any]] = []
    for idx, td in enumerate(tasks):
        w = load_watch_state(td)
        phase = str(w.get("phase") or ("SPEC_READY" if (td / "01_spec.md").is_file() else "INIT")).upper()
        tgt = w.get("target") or {}
        rec = w.get("receipt") or {}
        alive = is_task_daemon_alive(td)
        hid = str(rec.get("job_id") or rec.get("task_id") or rec.get("pid") or "-")
        is_srv_running = phase in RUNNING_PHASES or (alive and hid != "-" and phase not in DONE_PHASES)
        co_pi_ok = detect_co_pi_completed(td, w, session_has_co_pi=session_has_co_pi)
        p_htmls = discover_present_html_files(td, proj_root)
        has_res = bool(
            phase in DONE_PHASES
            or (td / "README.md").is_file()
            or any(h["scope"] == "task" for h in p_htmls)
        )
        has_code = bool(list_clean_script_files(td / "scripts") or (td / WALKTHROUGH_FILENAME).is_file())
        row = {
            "task_dir": str(td),
            "name": td.name,
            "stage_tag": _extract_stage_tag(td.name, idx),
            "project": proj_root.name if proj_root else td.parent.name,
            "summary": _extract_one_line_task_summary(td),
            "phase": phase,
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
            "present_html_count": len(p_htmls),
            "waiting_confirm": phase == "WAITING_CODE_CONFIRM",
        }
        items.append(row)
        if is_srv_running:
            running_items.append(row)

    chosen: Path | None = None
    if selected_task_dir:
        cand = Path(selected_task_dir).expanduser()
        if cand.exists() and cand.resolve() in tasks:
            chosen = cand.resolve()
    if chosen is None and tasks:
        waiting = next((Path(it["task_dir"]) for it in items if it["waiting_confirm"]), None)
        running_first = Path(running_items[0]["task_dir"]) if running_items else None
        chosen = waiting or running_first or tasks[-1]

    chosen_watch = load_watch_state(chosen) if chosen is not None else {}
    detail = (
        build_task_detail_payload(chosen, proj_root=proj_root, session_has_co_pi=session_has_co_pi)
        if chosen is not None
        else None
    )

    if running_items:
        r0 = running_items[0]
        ws_lbl = r0["workspace"] if r0["workspace"] not in ("-", "local") else ("本地进程" if r0["backend"] == "local" else "远程集群")
        hid_lbl = f" #{r0['handle_id']}" if r0["handle_id"] != "-" else ""
        srv_activity = {
            "is_running": True,
            "running_count": len(running_items),
            "target_task_dir": r0["task_dir"],
            "target_task_name": r0["name"],
            "backend": r0["backend"],
            "workspace": r0["workspace"],
            "handle_id": r0["handle_id"],
            "badge": f"正在运行 · {ws_lbl}{hid_lbl}",
            "hint": f"点击跳转到 {r0['name']} 任务状态",
        }
    else:
        srv_activity = {
            "is_running": False,
            "running_count": 0,
            "target_task_dir": str(chosen) if chosen else "",
            "target_task_name": chosen.name if chosen else "",
            "backend": detail["backend"] if detail else "-",
            "workspace": detail["workspace"] if detail else "-",
            "handle_id": detail["handle_id"] if detail else "-",
            "badge": f"{detail['workspace']} · 空闲/已完结" if (detail and detail["workspace"] != "-") else "计算服务器待命",
            "hint": "点击查看当前任务运行状态",
        }

    proj_htmls = discover_present_html_files(proj_root, None) if (proj_root and proj_root.is_dir()) else []
    overview = {
        "project_name": proj_root.name if proj_root else "当前会话项目",
        "project_root": str(proj_root) if proj_root else "",
        "scientific_goal": _extract_project_goal_summary(pm_text, tasks),
        "project_map_path": str(pm_file) if pm_file else "",
        "project_map_uri": file_uri(pm_file) if pm_file else "",
        "project_map_text": pm_text,
        "present_html_files": proj_htmls,
        "counts": {
            "total": len(items),
            "completed": sum(1 for it in items if it["phase"] in DONE_PHASES),
            "running": len(running_items),
            "waiting_confirm": sum(1 for it in items if it["waiting_confirm"]),
            "attention": sum(1 for it in items if it["phase"] in ATTN_PHASES),
        },
    }

    return {
        "generated_at": now_iso(),
        "conversation_id": eff_cid,
        "overview": overview,
        "server_activity": srv_activity,
        "tasks": items,
        "selected": detail,
        "pipeline": compute_pipeline_stages_state(chosen_watch, chosen, session_has_co_pi=session_has_co_pi),
        "agent_system": build_agent_roster_snapshot(chosen, chosen_watch, session_has_co_pi=session_has_co_pi),
    }
