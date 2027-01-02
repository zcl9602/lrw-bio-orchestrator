"""会话级自动监听、正在运行守护进程反查绑定与严格单会话任务隔离。"""

from __future__ import annotations

import http.client
import json
import os
import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from .core import IS_WINDOWS, read_text_utf8
from .panel_disk_cache import get_disk_transcript_cache, put_disk_transcript_cache
from .project_map import resolve_project_map_path
from .state import (
    detect_current_conversation_id,
    get_panel_registry_path,
    is_local_pid_alive,
    load_watch_state,
    parse_spec_header,
    register_task_for_panel,
)
from .walkthrough import WALKTHROUGH_FILENAME


ACTIVE_RUN_PHASES = {"RUNNING", "PROBING", "CODE_WRITING", "CODE_REVIEWING", "WAITING_CODE_CONFIRM", "AUDITING"}

_PATH_TOKEN_RE = re.compile(
    r"(?:file:///[A-Za-z0-9_./:\\~%-]+|[A-Za-z]:(?:\\+|/)[A-Za-z0-9_./\\~-]+|/(?:home|Users|share|data|mnt|work|scratch|projects?|var|opt|lustre|gpfs)[A-Za-z0-9_./~-]+)"
)
_TASK_SERIES_PREFIX_RE = re.compile(r"^(\d{8}[_-][A-Za-z0-9]+)[_-]")
_LVL2_CONTAINER_RE = re.compile(r"^(?:stage|task|run|\d{2,8}[_-])", re.I)
_LVL2_CONTAINER_NAMES = {"tasks", "lrw_tasks", "stages", "subtasks", "runs", "analyses", "pipelines", "work"}
_NOISE_PATH_FRAGMENTS = (
    "/.venv/", "\\.venv\\", "/.cache/", "\\.cache\\", "/.pixi/", "\\.pixi\\",
    "/.rustup/", "\\.rustup\\", "/node_modules/", "\\node_modules\\",
    "/program files", "\\program files", "/codex/tools", "\\codex\\tools",
    "/antigravity/brain/", "\\antigravity\\brain\\",
    "/plugins/lrw-bio-orchestrator", "\\plugins\\lrw-bio-orchestrator",
    "scratch/lrw-bio-orchestrator", "scratch\\lrw-bio-orchestrator",
)
_TASK_MARKER_FILES = ("state/job_watch.json", "01_spec.md", "01_method_draft.md", "00_request.md", WALKTHROUGH_FILENAME)

_LS_CACHE: dict[str, Any] = {"ts": 0.0, "by_id": {}}
_CANDIDATES_CACHE: dict[str, Any] = {"ts": 0.0, "pid": "", "items": []}
_PATH_NORM_CACHE: dict[str, Path | None] = {}
_IS_TASK_DIR_CACHE: dict[str, tuple[float, bool]] = {}
_PROJ_ROOT_CACHE: dict[str, tuple[float, Path]] = {}
_REGISTRY_CACHE: dict[str, Any] = {"key": None, "entries": []}
_TRANSCRIPT_SCAN_CACHE: dict[tuple[str, bool, float, int, float], dict[str, Any]] = {}


def is_task_dir(p: Path) -> bool:
    s = str(p)
    use_ttl = not (os.environ.get("LRW_BIO_TASK_REGISTRY") or os.environ.get("LRW_BIO_BRAIN_DIR"))
    now = time.time()
    if use_ttl:
        hit = _IS_TASK_DIR_CACHE.get(s)
        if hit is not None and now - hit[0] < 2.5:
            return hit[1]
    ok = os.path.isdir(s) and any(os.path.isfile(os.path.join(s, rel)) for rel in _TASK_MARKER_FILES)
    if use_ttl:
        if len(_IS_TASK_DIR_CACHE) > 2048:
            _IS_TASK_DIR_CACHE.clear()
        _IS_TASK_DIR_CACHE[s] = (now, ok)
    return ok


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


def extract_meta_conversation_info(meta: dict[str, Any] | None) -> tuple[str, str]:
    """递归从 MCP tools/call params._meta 中提取 (conversation_id, project_id)。"""
    if not isinstance(meta, dict):
        return ("", "")
    cid = ""
    pid = ""

    def _walk(obj: Any, depth: int) -> None:
        nonlocal cid, pid
        if depth > 4 or not isinstance(obj, dict):
            return
        for k, v in obj.items():
            kl = str(k).lower()
            if isinstance(v, str) and v.strip():
                vs = v.strip()
                if not cid and kl in (
                    "conversationid",
                    "rootconversationid",
                    "conversation_id",
                    "root_conversation_id",
                    "com.google.antigravity/conversationid",
                ):
                    cid = vs
                elif not pid and kl in ("projectid", "project_id", "com.google.antigravity/projectid"):
                    pid = vs
            elif isinstance(v, dict):
                _walk(v, depth + 1)

    _walk(meta, 0)
    return (cid, pid)


def query_ls_conversations() -> dict[str, dict[str, Any]]:
    """直连 127.0.0.1 读取活跃会话标题与状态（绕过 Windows 注册表代理扫描与 localhost IPv6 超时，耗时 ~2ms）。"""
    if os.environ.get("LRW_BIO_TASK_REGISTRY") or os.environ.get("LRW_BIO_BRAIN_DIR"):
        return {}
    now = time.time()
    if now - float(_LS_CACHE.get("ts") or 0.0) < 4.0:
        return dict(_LS_CACHE.get("by_id") or {})
    addr = str(os.environ.get("ANTIGRAVITY_LS_ADDRESS") or "").strip()
    tok = str(os.environ.get("ANTIGRAVITY_CSRF_TOKEN") or "").strip()
    if not addr or not tok or addr == "test.invalid" or ":" not in addr:
        _LS_CACHE["ts"] = now
        _LS_CACHE["by_id"] = {}
        return {}
    host_raw, port_raw = addr.rsplit(":", 1)
    host = "127.0.0.1" if host_raw.strip().lower() in ("localhost", "[::1]", "::1") else host_raw.strip()
    try:
        port = int(port_raw.strip())
    except ValueError:
        _LS_CACHE["ts"] = now
        return {}
    conn: http.client.HTTPConnection | None = None
    try:
        conn = http.client.HTTPConnection(host, port, timeout=0.2)
        conn.request(
            "POST",
            "/product.v1.ConversationService/ListConversations",
            body=b'{"pageSize":25,"includeArchived":false}',
            headers={
                "Content-Type": "application/json",
                "Connect-Protocol-Version": "1",
                "x-antigravity-csrf-token": tok,
                "x-codeium-csrf-token": tok,
            },
        )
        resp = conn.getresponse()
        raw_bytes = resp.read()
        if resp.status != 200:
            _LS_CACHE["ts"] = now
            return {}
        doc = json.loads(raw_bytes.decode("utf-8", errors="replace"))
        by_id: dict[str, dict[str, Any]] = {}
        for c in (doc.get("conversations") or []):
            cid = str(c.get("id") or "").strip()
            if not cid:
                continue
            ann = c.get("annotations") if isinstance(c.get("annotations"), dict) else {}
            st = c.get("state") if isinstance(c.get("state"), dict) else {}
            md = c.get("metadata") if isinstance(c.get("metadata"), dict) else {}
            by_id[cid] = {
                "title": str(ann.get("title") or st.get("summary") or "").strip(),
                "run_state": str(st.get("runState") or ""),
                "project_id": str(md.get("projectId") or ""),
                "update_time": str(st.get("updateTime") or ""),
            }
        _LS_CACHE["ts"] = now
        _LS_CACHE["by_id"] = by_id
        return by_id
    except Exception:
        _LS_CACHE["ts"] = now
        return {}
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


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


def _normalize_candidate_path(raw: str) -> Path | None:
    if raw in _PATH_NORM_CACHE:
        return _PATH_NORM_CACHE[raw]
    s = raw.strip().rstrip(".,;:'\"`)]}>\\/")
    if not s:
        _PATH_NORM_CACHE[raw] = None
        return None
    # Windows 下直接跳过 POSIX 远端集群路径，避免数千次无效 Win32 CreateFile 阻塞启动
    if IS_WINDOWS and s.startswith("/") and not s.startswith("//"):
        _PATH_NORM_CACHE[raw] = None
        return None
    if s.startswith("file:///"):
        try:
            parsed = urlparse(s)
            p_str = unquote(parsed.path or "")
            if re.match(r"^/[A-Za-z]:/", p_str):
                p_str = p_str[1:]
            s = p_str
        except Exception:
            _PATH_NORM_CACHE[raw] = None
            return None
    # 彻底还原多层 JSON 转义反斜杠（如 C:\\\\workspace\\\\project\\\\... -> C:\workspace\project\...）
    if re.match(r"^[A-Za-z]:\\", s):
        s = re.sub(r"\\{2,}", r"\\", s).rstrip("\\\"'")
    s_low = s.lower()
    if any(frag in s_low for frag in _NOISE_PATH_FRAGMENTS):
        _PATH_NORM_CACHE[raw] = None
        return None
    res: Path | None = None
    try:
        if os.path.exists(s):
            res = Path(os.path.abspath(s))
    except Exception:
        res = None
    if len(_PATH_NORM_CACHE) > 4096:
        _PATH_NORM_CACHE.clear()
    _PATH_NORM_CACHE[raw] = res
    return res


def project_root_of_task(td: Path) -> Path:
    key = os.path.abspath(str(td))
    use_ttl = not (os.environ.get("LRW_BIO_TASK_REGISTRY") or os.environ.get("LRW_BIO_BRAIN_DIR"))
    now = time.time()
    if use_ttl:
        hit = _PROJ_ROOT_CACHE.get(key)
        if hit is not None and now - hit[0] < 3.0:
            return hit[1]
    td_abs = Path(key)
    sf = td_abs / "01_spec.md"
    smeta = parse_spec_header(sf) if sf.is_file() else None
    pm = resolve_project_map_path(td_abs, spec_meta=smeta)
    root = Path(os.path.abspath(str(pm.parent))) if pm.is_file() else Path(os.path.abspath(str(td_abs.parent)))
    if use_ttl:
        if len(_PROJ_ROOT_CACHE) > 512:
            _PROJ_ROOT_CACHE.clear()
        _PROJ_ROOT_CACHE[key] = (now, root)
    return root


def _scan_project_stage_tasks(
    proj_root: Path,
    out_set: set[Path],
    out_list: list[Path],
    *,
    allowed_series_prefixes: set[str] | None = None,
    match_cid: str = "",
) -> None:
    if not proj_root.is_dir():
        return
    skip = {".git", "node_modules", "__pycache__", ".pixi", ".venv", "venv", "results", "logs", "scripts", "state", "figures", "docs"}

    def _accept_candidate(rp: Path) -> bool:
        if not is_task_dir(rp):
            return False
        w = load_watch_state(rp)
        w_cids = {
            str(x).strip()
            for x in [w.get("conversation_id"), *(w.get("conversation_ids") or [])]
            if str(x or "").strip()
        }
        if match_cid and w_cids:
            return match_cid in w_cids
        if allowed_series_prefixes:
            m = _TASK_SERIES_PREFIX_RE.match(rp.name)
            return bool(m and m.group(1).lower() in allowed_series_prefixes)
        return True

    try:
        lvl1 = sorted(proj_root.iterdir())
    except Exception:
        return
    for ch in lvl1:
        if not ch.is_dir() or ch.name.startswith(".") or ch.name in skip:
            continue
        rp = ch.resolve()
        if _accept_candidate(rp):
            if rp not in out_set:
                out_set.add(rp)
                out_list.append(rp)
        elif (ch.name.lower() in _LVL2_CONTAINER_NAMES or _LVL2_CONTAINER_RE.match(ch.name)) and not is_task_dir(rp):
            try:
                lvl2 = sorted(rp.iterdir())
            except Exception:
                continue
            for sub in lvl2:
                if sub.is_dir() and not sub.name.startswith(".") and sub.name not in skip:
                    srp = sub.resolve()
                    if _accept_candidate(srp) and srp not in out_set:
                        out_set.add(srp)
                        out_list.append(srp)


def _extract_co_pi_subagent_review(brain: Path, conv_root: Path) -> str:
    """从当前会话的子代理记录中提取 bio-co-pi 红队审稿原文（若存在）。"""
    sa_dir = conv_root / ".system_generated" / "subagents"
    if not sa_dir.is_dir():
        return ""
    excerpts: list[str] = []
    for sf in sorted(sa_dir.glob("*.json"), key=lambda f: f.stat().st_mtime, reverse=True)[:16]:
        try:
            meta = json.loads(read_text_utf8(sf, lossy=True))
        except Exception:
            continue
        spec_obj = meta.get("spec") if isinstance(meta.get("spec"), dict) else {}
        tname = str(spec_obj.get("typeName") or meta.get("typeName") or "").lower()
        role = str(spec_obj.get("role") or meta.get("role") or "").lower()
        if "co-pi" not in tname and "co_pi" not in tname and "co-pi" not in role:
            continue
        sub_tr = brain / sf.stem / ".system_generated" / "logs" / "transcript.jsonl"
        if not sub_tr.is_file():
            continue
        try:
            lines = read_text_utf8(sub_tr, lossy=True).splitlines()
        except Exception:
            continue
        for raw in reversed(lines):
            try:
                step = json.loads(raw)
            except Exception:
                continue
            content = str(step.get("content") or "").strip()
            if step.get("source") == "MODEL" and len(content) >= 40:
                excerpts.append(content[:8000])
                break
    return "\n\n---\n\n".join(excerpts[:3])


def scan_conversation_transcript_context(conversation_id: str, *, fast_only: bool = False) -> dict[str, Any]:
    """扫描指定会话的 transcript 与后台运行日志（带 mtime/size 内存缓存，命中耗时 < 0.1 ms）。"""
    empty = {
        "tasks": [],
        "proj_roots": [],
        "has_co_pi": False,
        "co_pi_excerpt": "",
        "is_plugin_dev": False,
        "max_log_mtime": 0.0,
    }
    if not conversation_id:
        return empty
    brain = get_brain_root()
    conv_root = brain / conversation_id
    if not conv_root.is_dir():
        return empty

    files_to_scan: list[Path] = []
    main_mtime = 0.0
    main_size = 0
    max_tlog_mtime = 0.0
    main_tr = conv_root / ".system_generated" / "logs" / "transcript.jsonl"
    if main_tr.is_file():
        files_to_scan.append(main_tr)
        try:
            st = main_tr.stat()
            main_mtime = st.st_mtime
            main_size = st.st_size
        except Exception:
            pass
    tasks_log_dir = conv_root / ".system_generated" / "tasks"
    if tasks_log_dir.is_dir():
        tlogs = sorted(tasks_log_dir.glob("*.log"), key=lambda x: x.stat().st_mtime, reverse=True)[: (4 if fast_only else 12)]
        files_to_scan.extend(tlogs)
        for tl in tlogs:
            try:
                max_tlog_mtime = max(max_tlog_mtime, tl.stat().st_mtime)
            except Exception:
                pass

    cache_key = (conversation_id, fast_only, main_mtime, main_size, max_tlog_mtime)
    cached = _TRANSCRIPT_SCAN_CACHE.get(cache_key)
    if cached is not None:
        return cached

    disk_key = f"{conversation_id}:{int(fast_only)}:{main_mtime:.3f}:{main_size}:{max_tlog_mtime:.3f}"
    disk_hit = get_disk_transcript_cache(disk_key)
    if disk_hit is not None:
        restored = {
            "tasks": [Path(p) for p in (disk_hit.get("tasks") or []) if is_task_dir(Path(p))],
            "proj_roots": [Path(p) for p in (disk_hit.get("proj_roots") or []) if os.path.isdir(p)],
            "has_co_pi": bool(disk_hit.get("has_co_pi")),
            "co_pi_excerpt": str(disk_hit.get("co_pi_excerpt") or ""),
            "is_plugin_dev": bool(disk_hit.get("is_plugin_dev")),
            "max_log_mtime": float(disk_hit.get("max_log_mtime") or 0.0),
        }
        _TRANSCRIPT_SCAN_CACHE[cache_key] = restored
        return restored

    if not fast_only:
        sa_dir = conv_root / ".system_generated" / "subagents"
        if sa_dir.is_dir():
            for sf in sorted(sa_dir.glob("*.json"))[:10]:
                sub_tr = brain / sf.stem / ".system_generated" / "logs" / "transcript.jsonl"
                if sub_tr.is_file():
                    files_to_scan.append(sub_tr)

    raw_tokens: list[str] = []
    seen_tok: set[str] = set()
    has_co_pi = False
    is_plugin_dev = False
    head_bytes = 65_536 if fast_only else 1_000_000
    tail_bytes = 320_000 if fast_only else 4_500_000
    cap_bytes = head_bytes + tail_bytes

    for fp in files_to_scan:
        try:
            sz = fp.stat().st_size
            with fp.open("rb") as fh:
                if sz > cap_bytes:
                    chunk = fh.read(head_bytes) + b"\n"
                    fh.seek(max(0, sz - tail_bytes))
                    chunk += fh.read()
                else:
                    chunk = fh.read()
            txt = chunk.decode("utf-8", errors="replace")
        except Exception:
            continue
        low = txt.lower()
        if "bio-co-pi" in low or "co_pi_review" in low or " co-pi " in low:
            has_co_pi = True
        if "scratch/lrw-bio-orchestrator" in low or "scratch\\\\lrw-bio-orchestrator" in low or "bio_panel_client.js" in low:
            is_plugin_dev = True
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
            pr = project_root_of_task(rp)
            if pr not in proj_roots:
                proj_roots.append(pr)

    for tok in raw_tokens:
        p = _normalize_candidate_path(tok)
        if p is None:
            continue
        p_posix = p.as_posix().lower()
        if "/plugins/lrw-bio-orchestrator" in p_posix or "scratch/lrw-bio-orchestrator" in p_posix or "/antigravity/brain/" in p_posix:
            continue
        if p.is_file():
            if p.name == "PROJECT_MAP.md":
                pr = p.parent.resolve()
                if pr not in proj_roots:
                    proj_roots.append(pr)
                continue
            for anc in (p.parent, p.parent.parent, p.parent.parent.parent):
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

    co_pi_excerpt = "" if fast_only else _extract_co_pi_subagent_review(brain, conv_root)
    if co_pi_excerpt:
        has_co_pi = True

    result = {
        "tasks": tasks_list,
        "proj_roots": proj_roots,
        "has_co_pi": has_co_pi,
        "co_pi_excerpt": co_pi_excerpt,
        "is_plugin_dev": is_plugin_dev,
        "max_log_mtime": max(main_mtime, max_tlog_mtime),
    }
    if len(_TRANSCRIPT_SCAN_CACHE) > 64:
        _TRANSCRIPT_SCAN_CACHE.clear()
    _TRANSCRIPT_SCAN_CACHE[cache_key] = result
    put_disk_transcript_cache(
        disk_key,
        {
            "tasks": [str(p) for p in tasks_list],
            "proj_roots": [str(p) for p in proj_roots],
            "has_co_pi": has_co_pi,
            "co_pi_excerpt": co_pi_excerpt,
            "is_plugin_dev": is_plugin_dev,
            "max_log_mtime": max(main_mtime, max_tlog_mtime),
        },
    )
    return result


def _load_valid_registry_entries() -> list[tuple[Path, list[str]]]:
    """按 mtime/size 缓存读取 task_registry.json，避免候选会话循环内重复读盘与 resolve。"""
    reg_p = get_panel_registry_path()
    if not reg_p.is_file():
        return []
    try:
        st = reg_p.stat()
        ck = (str(reg_p), st.st_mtime, st.st_size)
    except Exception:
        return []
    if _REGISTRY_CACHE.get("key") == ck:
        return list(_REGISTRY_CACHE["entries"])
    entries: list[tuple[Path, list[str]]] = []
    try:
        raw = json.loads(read_text_utf8(reg_p, lossy=True))
        for item in (raw.get("tasks") or []):
            if not isinstance(item, dict) or not item.get("path"):
                continue
            cand = Path(str(item["path"]))
            if not is_task_dir(cand):
                continue
            rp = Path(os.path.abspath(str(cand)))
            w = load_watch_state(rp)
            watch_cids = [
                str(wc).strip()
                for wc in [w.get("conversation_id"), *(w.get("conversation_ids") or [])]
                if str(wc or "").strip()
            ]
            reg_cids = [str(x).strip() for x in (item.get("conversation_ids") or []) if str(x).strip()]
            all_cids = list(dict.fromkeys([*watch_cids, *reg_cids]))
            entries.append((rp, all_cids))
    except Exception:
        entries = []
    _REGISTRY_CACHE["key"] = ck
    _REGISTRY_CACHE["entries"] = entries
    return entries


def _task_mtime(td: Path) -> float:
    best = 0.0
    for rel in ("state/job_watch.json", "state/daemon_live.log", WALKTHROUGH_FILENAME, "01_spec.md", "01_method_draft.md", "00_request.md"):
        fp = td / rel
        if fp.is_file():
            try:
                best = max(best, fp.stat().st_mtime)
            except Exception:
                pass
    return best


def discover_session_tasks(
    *,
    conversation_id: str,
    hint_task_dir: str | None = None,
    cid_confirmed: bool = True,
    fast_only: bool = False,
) -> tuple[list[Path], Path | None, bool, str]:
    """
    严格探测并收敛到当前会话所在的单一项目（最多只展示同一项目内的任务，绝不跨项目混排）。
    返回: (tasks_list, active_proj_root, session_has_co_pi, co_pi_excerpt)
    """
    seen: set[Path] = set()
    cands: list[Path] = []
    bound_set: set[Path] = set()

    tr_ctx = scan_conversation_transcript_context(conversation_id, fast_only=fast_only)
    tr_tasks: list[Path] = tr_ctx["tasks"]
    tr_roots: list[Path] = tr_ctx["proj_roots"]
    has_co_pi = bool(tr_ctx["has_co_pi"])
    co_pi_excerpt = str(tr_ctx["co_pi_excerpt"] or "")
    is_plugin_dev = bool(tr_ctx["is_plugin_dev"])

    def _collect(td: Path, is_bound: bool = False) -> None:
        try:
            rp = td.resolve()
        except Exception:
            return
        if is_task_dir(rp):
            if rp not in seen:
                seen.add(rp)
                cands.append(rp)
            if is_bound:
                bound_set.add(rp)

    pinned_proj: Path | None = None
    if hint_task_dir:
        hp = Path(hint_task_dir).expanduser()
        if hp.exists():
            hp_r = hp.resolve()
            if is_task_dir(hp_r):
                if conversation_id and cid_confirmed and not is_plugin_dev:
                    register_task_for_panel(hp_r, conversation_id=conversation_id)
                _collect(hp_r, is_bound=True)
                pinned_proj = project_root_of_task(hp_r)
            elif hp_r.is_dir():
                pinned_proj = hp_r
                _scan_project_stage_tasks(hp_r, seen, cands)

    if not is_plugin_dev:
        for rp, all_cids in _load_valid_registry_entries():
            if conversation_id:
                if conversation_id in all_cids:
                    _collect(rp, is_bound=True)
            elif not hint_task_dir and os.environ.get("LRW_BIO_TASK_REGISTRY"):
                _collect(rp, is_bound=True)

    for td in tr_tasks:
        _collect(td, is_bound=False)

    if not cands and tr_roots:
        for pr in tr_roots:
            _scan_project_stage_tasks(pr, seen, cands)

    if not cands:
        return [], pinned_proj or (tr_roots[-1] if tr_roots else None), has_co_pi, co_pi_excerpt

    by_proj: dict[Path, list[Path]] = {}
    for td in cands:
        pr = project_root_of_task(td)
        by_proj.setdefault(pr, []).append(td)

    if pinned_proj is not None and pinned_proj in by_proj:
        active_proj = pinned_proj
    elif len(by_proj) == 1:
        active_proj = next(iter(by_proj.keys()))
    else:
        def _proj_score(pr: Path) -> tuple[int, int, float]:
            pts = by_proj[pr]
            has_bound = int(any(t in bound_set for t in pts))
            running_n = sum(
                1 for t in pts
                if is_task_daemon_alive(t) or str(load_watch_state(t).get("phase") or "").upper() in ACTIVE_RUN_PHASES
            )
            latest_mt = max((_task_mtime(t) for t in pts), default=0.0)
            return (has_bound, running_n, latest_mt)

        active_proj = max(by_proj.keys(), key=_proj_score)

    scoped_set: set[Path] = set(by_proj.get(active_proj, []))
    scoped_list: list[Path] = list(scoped_set)

    # 仅扩展同系列前缀（如 20270101_t2t_*）或显式绑定到当前 conversation_id 的同项目阶段，绝不混入共享目录下另一会话的其他课题
    series_prefixes: set[str] = set()
    for t in scoped_list:
        m = _TASK_SERIES_PREFIX_RE.match(t.name)
        if m:
            series_prefixes.add(m.group(1).lower())
    _scan_project_stage_tasks(
        active_proj,
        scoped_set,
        scoped_list,
        allowed_series_prefixes=series_prefixes if series_prefixes else None,
        match_cid=conversation_id,
    )

    # 再次硬断言所有返回任务均严格属于同一 active_proj，绝不跨项目混入
    same_proj_tasks = [t for t in scoped_list if project_root_of_task(t) == active_proj]
    return same_proj_tasks[:40], active_proj, has_co_pi, co_pi_excerpt


def _collect_fast_candidate_projects(
    eff_pid: str = "",
) -> list[tuple[tuple[int, int, int, float], dict[str, Any]]]:
    """毫秒级扫描近期交互式会话（带 3 秒内存缓存，避免遍历全量历史 brain 目录），每个项目严格仅保留一条代表会话。"""
    use_global_cache = not (os.environ.get("LRW_BIO_TASK_REGISTRY") or os.environ.get("LRW_BIO_BRAIN_DIR"))
    now = time.time()
    if (
        use_global_cache
        and now - float(_CANDIDATES_CACHE.get("ts") or 0.0) < 3.0
        and _CANDIDATES_CACHE.get("pid") == eff_pid
        and _CANDIDATES_CACHE.get("items")
    ):
        return list(_CANDIDATES_CACHE["items"])

    brain = get_brain_root()
    if not brain.is_dir():
        return []

    ls_map = query_ls_conversations()
    root_entries: list[tuple[float, Path]] = []

    if ls_map:
        # ConversationService 已原生排除子代理与归档会话，直接按活跃顺序取前 15 个会话，零全盘目录遍历
        for idx, cid in enumerate(ls_map.keys()):
            if idx >= 15:
                break
            cd = brain / cid
            tr = cd / ".system_generated" / "logs" / "transcript.jsonl"
            if tr.is_file():
                mt = tr.stat().st_mtime
                root_entries.append((mt, cd))
    else:
        # 无 LS 地址时：先仅对 transcript.jsonl 做轻量 stat 取最新 24 个目录，绝不打开几百个历史会话文件
        stat_dirs: list[tuple[float, Path]] = []
        try:
            with os.scandir(brain) as it:
                for entry in it:
                    if not entry.is_dir():
                        continue
                    tr = Path(entry.path) / ".system_generated" / "logs" / "transcript.jsonl"
                    try:
                        stat_dirs.append((tr.stat().st_mtime, Path(entry.path)))
                    except OSError:
                        continue
        except Exception:
            return []
        stat_dirs.sort(key=lambda x: x[0], reverse=True)
        top_dirs = [x[1] for x in stat_dirs[:24]]
        child_ids: set[str] = set()
        for cd in top_dirs:
            sa = cd / ".system_generated" / "subagents"
            if sa.is_dir():
                for f in sa.glob("*.json"):
                    child_ids.add(f.stem)
        for mt, cd in stat_dirs[:24]:
            if _is_interactive_root_conversation(cd, child_ids):
                root_entries.append((mt, cd))

    scored_bio: list[tuple[tuple[int, int, int, float], dict[str, Any]]] = []
    for base_mt, cd in root_entries[:14]:
        cid = cd.name
        tr_ctx = scan_conversation_transcript_context(cid, fast_only=True)
        if tr_ctx["is_plugin_dev"]:
            continue
        tasks, proj_root, _, _ = discover_session_tasks(conversation_id=cid, cid_confirmed=False, fast_only=True)
        if not tasks:
            continue
        live_daemons = 0
        running_phases = 0
        waiting_confirm = 0
        latest_task_act = base_mt
        for t in tasks:
            alive = is_task_daemon_alive(t)
            w = load_watch_state(t)
            ph = str(w.get("phase") or "").upper()
            if alive:
                live_daemons += 1
            if alive or ph in ACTIVE_RUN_PHASES:
                running_phases += 1
            if ph == "WAITING_CODE_CONFIRM":
                waiting_confirm += 1
            latest_task_act = max(latest_task_act, _task_mtime(t))

        eff_proj = proj_root or tasks[0].parent
        ls_info = ls_map.get(cid) or {}
        proj_match = int(bool(eff_pid and ls_info.get("project_id") == eff_pid))
        proj_name = eff_proj.name
        title = str(ls_info.get("title") or proj_name)
        entry = {
            "conversation_id": cid,
            "title": title[:48],
            "project_name": proj_name,
            "project_root": str(eff_proj.resolve()),
            "task_count": len(tasks),
            "running_count": running_phases,
            "live_daemon_count": live_daemons,
        }
        score = (proj_match, int(live_daemons > 0 or running_phases > 0), waiting_confirm, latest_task_act)
        scored_bio.append((score, entry))

    scored_bio.sort(key=lambda x: x[0], reverse=True)
    # 严格按 project_root 去重：同一个项目绝不重复出现多条胶囊
    dedup: list[tuple[tuple[int, int, int, float], dict[str, Any]]] = []
    seen_roots: set[str] = set()
    for sc, ent in scored_bio:
        pr_key = ent["project_root"]
        if pr_key in seen_roots:
            continue
        seen_roots.add(pr_key)
        dedup.append((sc, ent))
        if len(dedup) >= 4:
            break
    if use_global_cache:
        _CANDIDATES_CACHE["ts"] = now
        _CANDIDATES_CACHE["pid"] = eff_pid
        _CANDIDATES_CACHE["items"] = dedup
    return dedup


def resolve_session_and_candidates(
    *,
    explicit_cid: str | None = None,
    meta: dict[str, Any] | None = None,
    selected_task_dir: str | None = None,
    host_project_id: str | None = None,
    manual_switch_able: bool = False,
) -> tuple[str, bool, list[dict[str, Any]]]:
    """
    毫秒级定位当前会话与所属项目：
    - 若由会话 Agent 显式传入 conversation_id / _meta / 环境变量，则零跨会话扫描，仅查当前会话（< 20ms）；
    - 若从侧栏 '+' 菜单无参打开（或用户手动切换项目），仅快速扫描最近 7 个会话尾部并按项目严格去重，
      同时始终保留同机并行项目列表，使选择后仍可随时点「后退 / 切换项目」重新选择，无需重开面板。
    """
    meta_cid, meta_pid = extract_meta_conversation_info(meta)
    eff_pid = str(host_project_id or meta_pid or "").strip()

    if explicit_cid and str(explicit_cid).strip():
        cands = [x[1] for x in _collect_fast_candidate_projects(eff_pid)] if manual_switch_able else []
        return (str(explicit_cid).strip(), True, cands)

    if meta_cid:
        return (meta_cid, True, [])

    env_cid = detect_current_conversation_id()
    if env_cid:
        return (env_cid, True, [])

    if selected_task_dir:
        cand = Path(selected_task_dir).expanduser()
        if is_task_dir(cand):
            w = load_watch_state(cand.resolve())
            w_cid = str(w.get("conversation_id") or "").strip()
            if w_cid:
                return (w_cid, True, [])

    dedup_bio = _collect_fast_candidate_projects(eff_pid)
    if dedup_bio:
        best_cid = dedup_bio[0][1]["conversation_id"]
        return (best_cid, False, [x[1] for x in dedup_bio])

    return ("", False, [])
