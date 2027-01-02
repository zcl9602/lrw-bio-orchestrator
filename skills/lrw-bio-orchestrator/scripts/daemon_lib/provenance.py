"""生信可重复性五道物理硬锁：时间戳防旧文件冒充、溯源账本 provenance.json + results_sha256.tsv、阵列脚本锁、确定性环境与归档数字溯源校验。"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import shlex
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .core import now_iso, read_text_utf8, utf8_child_env, write_text_utf8_lf

if TYPE_CHECKING:
    from .mcp_bridge import LrwMcpBridge


RUN_START_MARKER_REL = "logs/._run_start_marker"
PROVENANCE_JSON_REL = "logs/provenance.json"
RESULTS_SHA256_REL = "logs/results_sha256.tsv"

_FAST_HASH_THRESHOLD_BYTES = 64 * 1024 * 1024       # 输入文件 <= 64MB 算全量 SHA256，超大文件算首尾 4MB 快速指纹
_RESULT_FULL_HASH_MAX_BYTES = 256 * 1024 * 1024     # 结果文件 <= 256MB 算全量 SHA256，超大 BAM/FASTQ 算首尾 4MB 快速指纹
_CHUNK_4MB = 4 * 1024 * 1024
_SKIP_RESULT_DIRS = {"tmp", "temp", "checkpoints", "cache", "smoke_test", "figures"}


def compute_fast_file_fingerprint(path: Path, full_max_bytes: int = _RESULT_FULL_HASH_MAX_BYTES) -> str:
    """对中小型文件计算标准 sha256:<hex>；对百 GB 级超大生信文件计算首尾 4MB + 文件大小的秒级确定性指纹。"""
    sz = path.stat().st_size
    h = hashlib.sha256()
    with path.open("rb") as fh:
        if sz <= full_max_bytes:
            for buf in iter(lambda: fh.read(1024 * 1024), b""):
                h.update(buf)
            return f"sha256:{h.hexdigest()}"
        head = fh.read(_CHUNK_4MB)
        fh.seek(max(0, sz - _CHUNK_4MB))
        tail = fh.read(_CHUNK_4MB)
    h.update(f"size={sz}\n".encode("utf-8"))
    h.update(head)
    h.update(tail)
    return f"fast_ht4m_sha256:{h.hexdigest()}"


def is_file_older_than_run_start(file_path: Path, marker_path: Path, tolerance_sec: float = 1.5) -> bool:
    """判断结果文件修改时间是否早于本轮任务启动标记（拦截上次遗留旧文件冒充本轮新产出）。"""
    if not marker_path.is_file() or not file_path.is_file():
        return False
    try:
        raw = marker_path.read_text(encoding="utf-8-sig").strip()
        start_ts = float(raw) if raw else marker_path.stat().st_mtime
    except Exception:
        start_ts = marker_path.stat().st_mtime
    return (file_path.stat().st_mtime + tolerance_sec) < start_ts


def _extract_top_declared_vars(script_text: str, max_lines: int = 35) -> tuple[dict[str, str], dict[str, str]]:
    """从主入口脚本前 35 行提取显式声明的软件二进制 (*_BIN/*_EXEC) 与输入文件/参考路径。"""
    top = "\n".join(script_text.splitlines()[:max_lines])
    bins: dict[str, str] = {}
    inputs: dict[str, str] = {}
    inp_suffixes = ("_IN", "_REF", "_FA", "_FASTA", "_GFF", "_GFF3", "_GTF", "_BAM", "_VCF", "_FQ", "_FASTQ", "_BED", "_TSV", "_CSV")
    for m in re.finditer(r"^\s*([A-Z][A-Z0-9_]*)\s*=\s*[rR]?[\"']([^\"'$\n]+)[\"']", top, re.M):
        var_name, val = m.group(1), m.group(2).strip()
        if var_name.endswith(("_BIN", "_EXEC")):
            bins[var_name] = val
        elif var_name.endswith(inp_suffixes):
            inputs[var_name] = val
    return bins, inputs


def _probe_binary_version_local(bin_path: str) -> str:
    p = Path(bin_path)
    if not (p.is_file() or os.sep not in bin_path):
        return "missing"
    for flag in ("--version", "-version", "version", "-V"):
        try:
            res = subprocess.run(
                [bin_path, flag],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=utf8_child_env(),
                timeout=2,
            )
            txt = (res.stdout or res.stderr or "").strip()
            if txt:
                first_ln = next((ln.strip() for ln in txt.splitlines() if ln.strip()), "")
                if first_ln and "unrecognized option" not in first_ln.lower() and "invalid option" not in first_ln.lower():
                    return first_ln[:160]
        except Exception:
            continue
    return "present_version_unknown"


def iter_formal_result_files(work_dir: Path) -> list[Path]:
    """枚举 results/ 下正式交付文件（排除 figures/ 与 tmp/temp/checkpoints/cache/隐藏文件）。"""
    res_dir = work_dir / "results"
    if not res_dir.is_dir():
        return []
    out: list[Path] = []
    for p in sorted(res_dir.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(res_dir)
        if any(part.startswith(".") for part in rel.parts):
            continue
        if any(part.lower() in _SKIP_RESULT_DIRS for part in rel.parts[:-1]):
            continue
        out.append(p)
    return out


def collect_local_provenance_and_hashes(
    *,
    task_dir: Path,
    work_dir: Path,
    state_dir: Path,
    approved_sha256: str,
) -> None:
    """本地任务 exit=0 后自动生成 provenance.json 与 results_sha256.tsv（同时落盘至 logs/ 与 state/）。"""
    logs_dir = work_dir / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    state_dir.mkdir(parents=True, exist_ok=True)

    scripts_dir = task_dir / "scripts"
    entry_txt = ""
    for fn in ("run.py", "run.ps1", "run.sh"):
        cand = scripts_dir / fn
        if cand.is_file():
            entry_txt = read_text_utf8(cand, lossy=True)
            break
    bins_map, inputs_map = _extract_top_declared_vars(entry_txt)

    sw_versions: dict[str, str] = {}
    for k, bpath in sorted(bins_map.items()):
        sw_versions[f"{k} ({bpath})"] = _probe_binary_version_local(bpath)

    pixi_locks: dict[str, str] = {}
    for lock_cand in (work_dir / "pixi.lock", task_dir / "pixi.lock"):
        if lock_cand.is_file():
            pixi_locks[str(lock_cand)] = compute_fast_file_fingerprint(lock_cand, full_max_bytes=_FAST_HASH_THRESHOLD_BYTES)

    inp_records: dict[str, Any] = {}
    for k, ipath in sorted(inputs_map.items()):
        ip = Path(ipath) if Path(ipath).is_absolute() else (work_dir / ipath)
        if ip.is_file():
            st = ip.stat()
            inp_records[k] = {
                "path": str(ip),
                "size_bytes": st.st_size,
                "mtime_epoch": int(st.st_mtime),
                "fingerprint": compute_fast_file_fingerprint(ip, full_max_bytes=_FAST_HASH_THRESHOLD_BYTES),
            }
        elif ip.is_dir():
            inp_records[k] = {"path": str(ip), "type": "directory"}

    marker = logs_dir / "._run_start_marker"
    started_epoch: float | None = None
    if marker.is_file():
        try:
            started_epoch = float(marker.read_text(encoding="utf-8-sig").strip())
        except Exception:
            started_epoch = marker.stat().st_mtime

    formal_results = iter_formal_result_files(work_dir)
    tsv_lines: list[str] = []
    stale_files: list[str] = []
    for rf in formal_results:
        rel_posix = rf.relative_to(work_dir).as_posix()
        st = rf.stat()
        fp = compute_fast_file_fingerprint(rf, full_max_bytes=_RESULT_FULL_HASH_MAX_BYTES)
        tsv_lines.append(f"{fp}\t{st.st_size}\t{int(st.st_mtime)}\t{rel_posix}")
        if is_file_older_than_run_start(rf, marker):
            stale_files.append(rel_posix)

    prov = {
        "backend": "local",
        "hostname": platform.node(),
        "platform": f"{platform.system()} {platform.release()} ({platform.machine()})",
        "approved_scripts_sha256": approved_sha256,
        "run_started_epoch": started_epoch,
        "recorded_at": now_iso(),
        "python_hash_seed": "42",
        "software_versions": sw_versions,
        "pixi_locks": pixi_locks,
        "inputs": inp_records,
        "results_count": len(tsv_lines),
        "stale_results_older_than_run_start": stale_files,
    }
    prov_txt = json.dumps(prov, ensure_ascii=False, indent=2) + "\n"
    tsv_txt = ("\n".join(tsv_lines) + "\n") if tsv_lines else ""

    for dst_dir in (logs_dir, state_dir):
        write_text_utf8_lf(dst_dir / "provenance.json", prov_txt)
        write_text_utf8_lf(dst_dir / "results_sha256.tsv", tsv_txt)


def build_remote_provenance_sh(approved_sha256: str, entry_sh_text: str) -> str:
    """生成嵌入远端 ._daemon_entry.sh (run_rc==0 分支) 的零外部依赖溯源账本与结果哈希采集脚本块。"""
    bins_map, inputs_map = _extract_top_declared_vars(entry_sh_text)
    bin_probes: list[str] = []
    for k, bpath in sorted(bins_map.items()):
        qb = shlex.quote(bpath)
        qk = shlex.quote(f"{k}:{bpath}")
        bin_probes.append(
            f'_ver=""; if [ -x {qb} ]; then '
            f'_ver=$(timeout 2s {qb} --version 2>&1 | head -n 1 || {qb} -V 2>&1 | head -n 1 || true); '
            f'fi; printf "%s\\t%s\\n" {qk} "${{_ver:-unknown}}" >> "$TASK_ROOT/logs/._prov_sw.tmp"'
        )
    inp_probes: list[str] = []
    for k, ipath in sorted(inputs_map.items()):
        qi = shlex.quote(ipath)
        qk = shlex.quote(k)
        inp_probes.append(
            f'if [ -f {qi} ]; then '
            f'_isz=$(wc -c < {qi} 2>/dev/null | tr -d " "); '
            f'if [ "${{_isz:-0}}" -le {_FAST_HASH_THRESHOLD_BYTES} ] && command -v sha256sum >/dev/null 2>&1; then '
            f'_isha="sha256:$(sha256sum {qi} | cut -d" " -f1)"; '
            f'elif command -v sha256sum >/dev/null 2>&1; then '
            f'_isha="fast_ht4m_sha256:$({{ printf "size=%s\\n" "$_isz"; head -c {_CHUNK_4MB} {qi}; tail -c {_CHUNK_4MB} {qi}; }} | sha256sum | cut -d" " -f1)"; '
            f'else _isha="unhashed"; fi; '
            f'printf "%s\\t%s\\t%s\\t%s\\n" {qk} {qi} "${{_isz:-0}}" "$_isha" >> "$TASK_ROOT/logs/._prov_in.tmp"; '
            f'fi'
        )
    sw_block = "\n    ".join(bin_probes) if bin_probes else ":"
    in_block = "\n    ".join(inp_probes) if inp_probes else ":"
    q_sha = shlex.quote(approved_sha256)
    return f"""
    # 5. 生成不可篡改溯源账本 logs/provenance.json 与结果哈希清单 logs/results_sha256.tsv
    : > "$TASK_ROOT/logs/results_sha256.tsv"
    : > "$TASK_ROOT/logs/._prov_sw.tmp"
    : > "$TASK_ROOT/logs/._prov_in.tmp"
    {sw_block}
    {in_block}
    if [ -d "$TASK_ROOT/results" ] && command -v sha256sum >/dev/null 2>&1; then
        find "$TASK_ROOT/results" -maxdepth 4 -type f -not -path '*/.*' -not -path '*/figures/*' -not -path '*/tmp/*' -not -path '*/temp/*' -not -path '*/checkpoints/*' -not -path '*/cache/*' -not -path "$TASK_ROOT/smoke_test*" 2>/dev/null | sort > "$TASK_ROOT/logs/._res_hash_list.tmp"
        while IFS= read -r _rf; do
            [ -z "$_rf" ] && continue
            _rsz=$(wc -c < "$_rf" 2>/dev/null | tr -d ' ')
            _rmt=$(stat -c '%Y' "$_rf" 2>/dev/null || echo 0)
            _rrel="${{_rf#$TASK_ROOT/}}"
            if [ "${{_rsz:-0}}" -le {_RESULT_FULL_HASH_MAX_BYTES} ]; then
                _rfp="sha256:$(sha256sum "$_rf" | cut -d' ' -f1)"
            else
                _rfp="fast_ht4m_sha256:$({{ printf 'size=%s\\n' "$_rsz"; head -c {_CHUNK_4MB} "$_rf"; tail -c {_CHUNK_4MB} "$_rf"; }} | sha256sum | cut -d' ' -f1)"
            fi
            printf '%s\\t%s\\t%s\\t%s\\n' "$_rfp" "${{_rsz:-0}}" "$_rmt" "$_rrel" >> "$TASK_ROOT/logs/results_sha256.tsv"
        done < "$TASK_ROOT/logs/._res_hash_list.tmp"
        rm -f "$TASK_ROOT/logs/._res_hash_list.tmp"
    fi
    if command -v python3 >/dev/null 2>&1; then
        python3 - "$TASK_ROOT" {q_sha} "${{_run_started_iso:-}}" <<'PYPROV'
import json, os, platform, sys, datetime
root, app_sha, started_iso = sys.argv[1], sys.argv[2], sys.argv[3]
sw = {{}}
sw_p = os.path.join(root, "logs", "._prov_sw.tmp")
if os.path.isfile(sw_p):
    for ln in open(sw_p, encoding="utf-8", errors="replace"):
        if "\\t" in ln:
            k, v = ln.rstrip("\\n").split("\\t", 1)
            sw[k] = v.strip()
inp = {{}}
in_p = os.path.join(root, "logs", "._prov_in.tmp")
if os.path.isfile(in_p):
    for ln in open(in_p, encoding="utf-8", errors="replace"):
        parts = ln.rstrip("\\n").split("\\t")
        if len(parts) >= 4:
            inp[parts[0]] = {{"path": parts[1], "size_bytes": int(parts[2] or 0), "fingerprint": parts[3]}}
res_tsv = os.path.join(root, "logs", "results_sha256.tsv")
rcnt = sum(1 for ln in open(res_tsv, encoding="utf-8", errors="replace") if ln.strip()) if os.path.isfile(res_tsv) else 0
doc = {{
    "backend": "lrw",
    "hostname": platform.node(),
    "platform": f"{{platform.system()}} {{platform.release()}} ({{platform.machine()}})",
    "approved_scripts_sha256": app_sha,
    "run_started_at": started_iso,
    "recorded_at": datetime.datetime.now(datetime.timezone.utc).astimezone().isoformat(timespec="seconds"),
    "python_hash_seed": os.environ.get("PYTHONHASHSEED", "42"),
    "software_versions": sw,
    "inputs": inp,
    "results_count": rcnt,
}}
with open(os.path.join(root, "logs", "provenance.json"), "w", encoding="utf-8", newline="\\n") as fh:
    json.dump(doc, fh, ensure_ascii=False, indent=2)
    fh.write("\\n")
PYPROV
    fi
    rm -f "$TASK_ROOT/logs/._prov_sw.tmp" "$TASK_ROOT/logs/._prov_in.tmp"
"""


def build_array_guard_sh(per_file_sha256: dict[str, str]) -> str:
    """为 LRW_ROUTE: array 子任务生成轻量远端脚本 SHA256 锁校验器 ._array_guard.sh。"""
    checks: list[str] = []
    for rel, digest in sorted(per_file_sha256.items()):
        q_rel = shlex.quote(f"scripts/{rel}")
        checks.append("\n".join([
            f'actual_sha=$(sha256sum "$TASK_ROOT/"{q_rel} | cut -d" " -f1)',
            f'if [ "$actual_sha" != "{digest}" ]; then',
            f'    echo "SECURITY_ABORT: 远端阵列 scripts/{rel} SHA256 ($actual_sha) 与签发锁 ({digest}) 不一致" >&2',
            '    exit 77',
            'fi',
        ]))
    sha_block = "\n".join(checks) if checks else ":"
    return (
        "#!/usr/bin/env bash\n"
        "set -uo pipefail\n"
        'TASK_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"\n'
        "if command -v sha256sum >/dev/null 2>&1; then\n"
        f"{sha_block}\n"
        "fi\n"
    )


def wrap_array_commands_with_guard(cmd_lines: list[str]) -> list[str]:
    """为每条阵列命令前置确定性环境变量与 ._array_guard.sh SHA256 校验，不改变原命令语义。"""
    prefix = "export PYTHONUTF8=1 PYTHONIOENCODING=utf-8 PYTHONHASHSEED=42; bash ./._array_guard.sh && "
    wrapped: list[str] = []
    for raw in cmd_lines:
        clean = raw.strip().rstrip(";").strip()
        if not clean:
            continue
        wrapped.append(f"{prefix}{{ {clean}; }}")
    return wrapped


def fetch_remote_provenance_files(bridge: LrwMcpBridge, receipt: dict[str, Any], state_dir: Path) -> None:
    """尝试从远端拉回 logs/provenance.json 与 logs/results_sha256.tsv 至本地 state/（阵列缺失时静默跳过）。"""
    ws_id = str(receipt.get("workspace_id") or "")
    rel_dir = str(receipt.get("rel_work_dir") or "").strip("/")
    if not ws_id or not rel_dir:
        return
    state_dir.mkdir(parents=True, exist_ok=True)
    for fname in ("provenance.json", "results_sha256.tsv"):
        try:
            res = bridge.call_tool(
                "workspace_read_file",
                {
                    "workspace_id": ws_id,
                    "root": "work",
                    "relative_path": f"{rel_dir}/logs/{fname}",
                    "timeout_sec": 60,
                },
            )
            content = str(res.get("content") or "")
            if content.strip():
                write_text_utf8_lf(state_dir / fname, content if content.endswith("\n") else content + "\n")
        except Exception:
            continue


def parse_results_sha256_tsv(tsv_path: Path) -> dict[str, tuple[str, int]]:
    """解析 results_sha256.tsv -> {rel_path: (fingerprint, size_bytes)}。"""
    out: dict[str, tuple[str, int]] = {}
    if not tsv_path.is_file():
        return out
    for ln in read_text_utf8(tsv_path, lossy=True).splitlines():
        parts = ln.strip().split("\t")
        if len(parts) >= 4:
            fp, sz_s, _, rel = parts[0], parts[1], parts[2], parts[3]
            out[rel] = (fp, int(sz_s) if sz_s.isdigit() else -1)
    return out


def verify_results_immutability_after_viz(
    *,
    task_dir: Path,
    target: dict[str, Any],
    state_dir: Path,
    bridge: LrwMcpBridge | None = None,
    ws_info: dict[str, Any] | None = None,
) -> list[str]:
    """在美工 viz 脚本运行后复核正式结果表哈希，严防画图脚本意外覆写或篡改已通过验收的 results/* 数据。"""
    manifest = parse_results_sha256_tsv(state_dir / "results_sha256.tsv")
    if not manifest:
        return []
    violations: list[str] = []
    if target.get("backend") == "local":
        work_dir = (task_dir / target["work_subdir"]).resolve()
        for rel, (exp_fp, exp_sz) in sorted(manifest.items()):
            fp_path = work_dir / rel
            if not fp_path.is_file():
                violations.append(f"MISSING:{rel}")
                continue
            cur_sz = fp_path.stat().st_size
            cur_fp = compute_fast_file_fingerprint(fp_path, full_max_bytes=_RESULT_FULL_HASH_MAX_BYTES)
            if cur_sz != exp_sz or cur_fp != exp_fp:
                violations.append(f"MUTATED:{rel} (expected {exp_fp}/{exp_sz}B, got {cur_fp}/{cur_sz}B)")
    elif bridge is not None and ws_info:
        ws_id = str(ws_info.get("workspace_id") or "")
        rel_dir = str(target.get("work_subdir") or "").strip("/")
        r_root = str(ws_info.get("remote_work_dir") or "").rstrip("/")
        abs_rdir = f"{r_root}/{rel_dir}" if r_root else rel_dir
        node_mode = str(ws_info.get("node_execution_mode") or "submit_only")
        if ws_id and rel_dir and node_mode in ("direct_compute", "single_server"):
            chk_cmd = (
                f"cd {shlex.quote(abs_rdir)} && "
                "while IFS=$'\\t' read -r exp_fp exp_sz _mt rel; do "
                "[ -z \"$rel\" ] && continue; "
                "if [ ! -f \"$rel\" ]; then echo \"MISSING:$rel\"; continue; fi; "
                "csz=$(wc -c < \"$rel\" | tr -d ' '); "
                "if [ \"$csz\" != \"$exp_sz\" ]; then echo \"SIZE_MUTATED:$rel ($exp_sz->$csz)\"; continue; fi; "
                f"if [ \"$csz\" -le {_RESULT_FULL_HASH_MAX_BYTES} ]; then cfp=\"sha256:$(sha256sum \"$rel\" | cut -d' ' -f1)\"; "
                f"else cfp=\"fast_ht4m_sha256:$({{ printf 'size=%s\\n' \"$csz\"; head -c {_CHUNK_4MB} \"$rel\"; tail -c {_CHUNK_4MB} \"$rel\"; }} | sha256sum | cut -d' ' -f1)\"; fi; "
                "[ \"$cfp\" = \"$exp_fp\" ] || echo \"HASH_MUTATED:$rel ($exp_fp->$cfp)\"; "
                "done < logs/results_sha256.tsv"
            )
            try:
                res = bridge.call_tool("workspace_run", {"workspace_id": ws_id, "command": chk_cmd, "force": "direct", "background": False, "timeout_sec": 60})
                out_s = str((res.get("result") or {}).get("stdout") or "").strip()
                if out_s:
                    violations.extend(ln.strip() for ln in out_s.splitlines() if ln.strip())
            except Exception:
                pass
    if violations:
        alert_p = state_dir / "viz_tamper_alert.txt"
        write_text_utf8_lf(alert_p, "\n".join(violations) + "\n")
        raise RuntimeError(
            f"[SECURITY_ALERT: VIZ_MUTATED_RESULTS] 检测到绘图脚本修改或删除了已通过验收的正式结果文件: {violations}"
        )
    return []


def _extract_ground_truth_floats(corpus: str) -> list[float]:
    vals: list[float] = []
    for m in re.finditer(r"(?<![A-Za-z0-9_.-])([+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)(?![A-Za-z0-9_])", corpus):
        try:
            v = float(m.group(1))
            if v == v and abs(v) != float("inf"):
                vals.append(abs(v))
        except Exception:
            continue
    return vals


def verify_archive_numbers_grounding(archive_notes: str, ground_truth_texts: list[str]) -> dict[str, Any]:
    """
    校验结果审核员在 ARCHIVE_NOTES 中引用的高精度小数（>=2位小数）与科学计数法数值是否能在探针/规格书/脚本中溯源：
    - 支持原样字符串命中、近似四舍五入命中及小数↔百分比（×100）换算命中；
    - 返回 grounded / ungrounded 列表，拦截无中生有的幻觉统计量。
    """
    corpus = "\n".join(t for t in ground_truth_texts if t)
    corpus_nocomma = re.sub(r"(?<=\d),(?=\d{3}\b)", "", corpus)
    corpus_low = corpus_nocomma.lower()
    gt_floats = _extract_ground_truth_floats(corpus_nocomma)

    notes_clean = re.sub(r"(?<=\d),(?=\d{3}\b)", "", archive_notes or "")
    candidates: list[str] = []
    seen: set[str] = set()
    # 排除版本号 (v1.2.3)、日期时间与行号引用，仅提取科学计数法或至少 2 位小数的高精度统计数值
    for m in re.finditer(r"(?<![A-Za-z0-9_./vV-])(\d+(?:\.\d+)?[eE][+-]?\d+|\d+\.\d{2,})(%?)(?![A-Za-z0-9_.\-])", notes_clean):
        tok = m.group(1)
        is_pct = bool(m.group(2) == "%")
        key = f"{tok}{'%' if is_pct else ''}"
        if key not in seen:
            seen.add(key)
            candidates.append(key)

    grounded: list[str] = []
    ungrounded: list[str] = []
    for item in candidates:
        is_pct = item.endswith("%")
        raw_num = item[:-1] if is_pct else item
        if raw_num.lower() in corpus_low:
            grounded.append(item)
            continue
        try:
            target_v = abs(float(raw_num))
        except Exception:
            continue
        # 计算该小数文本对应的四舍五入容差（如 0.84 -> ±0.0051；1.42e-5 -> 相对 1%）
        if "e" in raw_num.lower():
            tol = max(abs(target_v) * 0.015, 1e-300)
        else:
            dec_places = len(raw_num.split(".", 1)[1]) if "." in raw_num else 2
            tol = 0.55 * (10 ** (-dec_places))
        matched = False
        for gv in gt_floats:
            if abs(gv - target_v) <= tol:
                matched = True
                break
            # 支持 0.8431 -> 84.31% 百分比换算溯源
            if is_pct and abs(gv * 100.0 - target_v) <= tol:
                matched = True
                break
            if not is_pct and abs(gv / 100.0 - target_v) <= tol:
                matched = True
                break
        if matched:
            grounded.append(item)
        else:
            ungrounded.append(item)

    return {
        "checked_count": len(grounded) + len(ungrounded),
        "grounded": grounded,
        "ungrounded": ungrounded,
    }


def format_provenance_readme_section(state_dir: Path, grounding: dict[str, Any]) -> str:
    """将 provenance.json、results_sha256.tsv 与数字溯源核验摘要格式化为归档 README 第四节。"""
    lines: list[str] = ["## 四、可重复性溯源账本与数字核验（Python 自动采集）", ""]
    prov_file = state_dir / "provenance.json"
    hash_file = state_dir / "results_sha256.tsv"
    if prov_file.is_file():
        try:
            p = json.loads(read_text_utf8(prov_file, lossy=True))
            lines.append(
                f"- **运行节点与系统**：`{p.get('hostname') or '-'}` | `{p.get('platform') or '-'}` | "
                f"`PYTHONHASHSEED={p.get('python_hash_seed', '42')}`"
            )
            sw = p.get("software_versions") or {}
            if sw:
                sw_items = "; ".join(f"`{k}` = `{v}`" for k, v in list(sw.items())[:10])
                lines.append(f"- **实测软件版本**：{sw_items}")
            stale = p.get("stale_results_older_than_run_start") or []
            if stale:
                lines.append(f"- **陈旧文件告警**：检测到早于本轮启动时间的历史产出 `{stale}`（请确认是否为断点续跑复用）")
        except Exception:
            pass
    manifest = parse_results_sha256_tsv(hash_file)
    if manifest:
        lines.append(f"- **结果哈希清单**：已锁定 `{len(manifest)}` 个正式产出文件指纹（详见 `state/results_sha256.tsv` 与 `state/provenance.json`）")
    ungrounded = grounding.get("ungrounded") or []
    checked = int(grounding.get("checked_count") or 0)
    if ungrounded:
        lines.append(
            f"- **归档数字溯源提示**：共核验 `{checked}` 个高精度数值，以下数值未在探针抽样文本中直接检出（可能来自完整表换算，请以原始表为准）：`{', '.join(ungrounded)}`"
        )
    else:
        lines.append(f"- **归档数字溯源核验**：通过（共核验 `{checked}` 个高精度统计数值，全部可在实地探针/脚本参数中溯源）")
    return "\n".join(lines)
