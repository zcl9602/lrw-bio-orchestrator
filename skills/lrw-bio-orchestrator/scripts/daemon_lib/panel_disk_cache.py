"""跨进程持久化极速缓存（按文件 mtime/size 与脚本 SHA256 精确校验，彻底消除 MCP 冷启动重复扫描与 AST 解析）。"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any

from .core import read_text_utf8, write_text_utf8_lf

_LOCK = threading.RLock()
_LOADED = False
_DIRTY = False
_STORE: dict[str, dict[str, Any]] = {"transcripts": {}, "code_views": {}}
_TEXT_MEM_CACHE: dict[str, tuple[int, int, str]] = {}
_JSON_MEM_CACHE: dict[str, tuple[int, int, dict[str, Any]]] = {}


def read_text_cached(fp: Path, *, max_chars: int = 0) -> str:
    """按 (abspath, st_mtime_ns, st_size) 内存缓存文本读取，未变更文件 0 磁盘读取（~0.005ms）。"""
    s = os.path.abspath(str(fp))
    try:
        st = os.stat(s)
    except OSError:
        return ""
    hit = _TEXT_MEM_CACHE.get(s)
    if hit is not None and hit[0] == st.st_mtime_ns and hit[1] == st.st_size:
        txt = hit[2]
    else:
        txt = read_text_utf8(Path(s), lossy=True)
        if len(_TEXT_MEM_CACHE) > 320:
            _TEXT_MEM_CACHE.clear()
        _TEXT_MEM_CACHE[s] = (st.st_mtime_ns, st.st_size, txt)
    return txt[:max_chars] if max_chars > 0 else txt


def load_watch_json_cached(task_dir: Path) -> dict[str, Any]:
    """按 (st_mtime_ns, st_size) 内存缓存 job_watch.json 解析，消除单次快照内 20+ 次重复 JSON 反序列化。"""
    td_abs = os.path.abspath(str(task_dir))
    wf = os.path.join(td_abs, "state", "job_watch.json")
    try:
        st = os.stat(wf)
    except OSError:
        return {"task_dir": td_abs, "phase": "INIT", "attempt": 0, "updated_at": ""}
    hit = _JSON_MEM_CACHE.get(wf)
    if hit is not None and hit[0] == st.st_mtime_ns and hit[1] == st.st_size:
        return dict(hit[2])
    try:
        doc = json.loads(Path(wf).read_text(encoding="utf-8-sig"))
        if not isinstance(doc, dict):
            doc = {"task_dir": td_abs, "phase": "INIT", "attempt": 0, "updated_at": ""}
    except Exception:
        doc = {"task_dir": td_abs, "phase": "INIT", "attempt": 0, "updated_at": ""}
    if len(_JSON_MEM_CACHE) > 256:
        _JSON_MEM_CACHE.clear()
    _JSON_MEM_CACHE[wf] = (st.st_mtime_ns, st.st_size, doc)
    return dict(doc)


def _is_isolated_test_env() -> bool:
    return bool(os.environ.get("LRW_BIO_TASK_REGISTRY") or os.environ.get("LRW_BIO_BRAIN_DIR"))


def get_panel_fast_cache_path() -> Path:
    custom = os.environ.get("LRW_BIO_PANEL_FAST_CACHE")
    if custom:
        return Path(custom).expanduser().resolve()
    return (Path.home() / ".lrw-bio-orchestrator" / "panel_fast_cache.json").resolve()


def _ensure_loaded() -> None:
    global _LOADED, _STORE
    if _LOADED or _is_isolated_test_env():
        return
    with _LOCK:
        if _LOADED:
            return
        _LOADED = True
        fp = get_panel_fast_cache_path()
        if not fp.is_file():
            return
        try:
            doc = json.loads(read_text_utf8(fp, lossy=True))
            if isinstance(doc, dict) and doc.get("v") == 1:
                tr = doc.get("transcripts")
                cv = doc.get("code_views")
                if isinstance(tr, dict):
                    _STORE["transcripts"] = tr
                if isinstance(cv, dict):
                    _STORE["code_views"] = cv
        except Exception:
            _STORE = {"transcripts": {}, "code_views": {}}


def get_disk_transcript_cache(key: str) -> dict[str, Any] | None:
    if _is_isolated_test_env():
        return None
    _ensure_loaded()
    with _LOCK:
        val = _STORE["transcripts"].get(key)
        return dict(val) if isinstance(val, dict) else None


def put_disk_transcript_cache(key: str, val: dict[str, Any]) -> None:
    global _DIRTY
    if _is_isolated_test_env():
        return
    _ensure_loaded()
    with _LOCK:
        bucket = _STORE["transcripts"]
        if len(bucket) >= 64 and key not in bucket:
            for old_k in list(bucket.keys())[:16]:
                bucket.pop(old_k, None)
        bucket[key] = val
        _DIRTY = True


def get_disk_code_view_cache(key: str) -> dict[str, Any] | None:
    if _is_isolated_test_env():
        return None
    _ensure_loaded()
    with _LOCK:
        val = _STORE["code_views"].get(key)
        return dict(val) if isinstance(val, dict) else None


def put_disk_code_view_cache(key: str, val: dict[str, Any]) -> None:
    global _DIRTY
    if _is_isolated_test_env():
        return
    _ensure_loaded()
    with _LOCK:
        bucket = _STORE["code_views"]
        if len(bucket) >= 64 and key not in bucket:
            for old_k in list(bucket.keys())[:16]:
                bucket.pop(old_k, None)
        bucket[key] = val
        _DIRTY = True


def flush_panel_disk_cache() -> None:
    global _DIRTY
    if _is_isolated_test_env() or not _DIRTY:
        return
    with _LOCK:
        if not _DIRTY:
            return
        fp = get_panel_fast_cache_path()
        try:
            fp.parent.mkdir(parents=True, exist_ok=True)
            tmp = fp.with_suffix(".json.tmp")
            payload = json.dumps(
                {
                    "v": 1,
                    "transcripts": _STORE["transcripts"],
                    "code_views": _STORE["code_views"],
                },
                ensure_ascii=False,
            )
            write_text_utf8_lf(tmp, payload)
            os.replace(tmp, fp)
            _DIRTY = False
        except Exception:
            pass
