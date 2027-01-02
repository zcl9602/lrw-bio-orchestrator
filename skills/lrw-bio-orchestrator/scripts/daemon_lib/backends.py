"""本地独立进程组与远程 lrworkspace-mcp（直跑/调度/作业阵列）执行后端。"""

from __future__ import annotations

import json
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .array_diag import collect_array_failure_diagnostics
from .core import (
    IS_WINDOWS,
    find_real_bash,
    now_iso,
    read_text_utf8,
    write_text_utf8_lf,
)
from .provenance import (
    build_array_guard_sh,
    build_remote_provenance_sh,
    fetch_remote_provenance_files,
    wrap_array_commands_with_guard,
)
from .state import (
    _filter_batch_options,
    _normalize_commands_relpath,
    denoise_log_text,
    derive_default_jobname,
    is_local_pid_alive,
    list_clean_script_files,
    load_watch_state,
    save_watch_state,
)

if TYPE_CHECKING:
    from .mcp_bridge import LrwMcpBridge


def find_local_entry_script(scripts_dir: Path) -> tuple[str, Path] | None:
    for kind, fname in [("python", "run.py"), ("powershell", "run.ps1"), ("bash", "run.sh")]:
        p = scripts_dir / fname
        if p.is_file():
            return kind, p
    return None


def build_remote_daemon_entry_sh(
    per_file_sha256: dict[str, str],
    entry_sh_text: str,
    approved_sha256: str = "",
) -> str:
    """
    构建上传到远端 <work_subdir>/._daemon_entry.sh 的零依赖包装器（无 /dev/fd 进程替换依赖，兼容受限 HPC 节点与容器）：
    1. 远端计算节点二次核验 scripts/* 的 SHA256；
    2. 在实际计算节点核验前 25 行声明的 _BIN 可执行路径与输入非空路径；
    3. 归一化 CRLF 后运行 bash scripts/run.sh；
    4. 若退出码为 0，当场在同一计算节点生成多样本折叠体检摘要 logs/probe_summary.txt，
       供本机直接通过 workspace_read_file 拉回（避免在 submit_only 登录节点跑 find/gzip 违规或额外排队）。
    """
    sha_checks: list[str] = []
    for rel, digest in sorted(per_file_sha256.items()):
        q_rel = shlex.quote(f"scripts/{rel}")
        sha_checks.append("\n".join([
            f'actual_sha=$(sha256sum "$TASK_ROOT/"{q_rel} | cut -d" " -f1)',
            f'if [ "$actual_sha" != "{digest}" ]; then',
            f'    echo "SECURITY_ABORT: 远端 scripts/{rel} SHA256 ($actual_sha) 与本地签发锁 ({digest}) 不一致" >&2',
            '    exit 77',
            'fi',
        ]))
    sha_block = "\n".join(sha_checks) if sha_checks else ":"

    top_25 = "\n".join(entry_sh_text.splitlines()[:25])
    path_checks: list[str] = []
    for m in re.finditer(r"^\s*([A-Z][A-Z0-9_]*)\s*=\s*[\"'](/[^\"'$\n]+)[\"']", top_25, re.M):
        var_name, abs_path = m.group(1), m.group(2)
        q = shlex.quote(abs_path)
        if var_name.endswith(("_BIN", "_EXEC")):
            path_checks.append(f"[ -x {q} ] || {{ echo 'PRECHECK_MISSING_EXEC:{var_name}={abs_path}' >&2; exit 78; }}")
        elif var_name.endswith(("_IN", "_REF", "_FA", "_FASTA", "_GFF", "_GTF", "_BAM", "_VCF", "_FQ")):
            path_checks.append(f"[ -s {q} ] || {{ echo 'PRECHECK_MISSING_INPUT:{var_name}={abs_path}' >&2; exit 78; }}")

    checks_block = "\n".join(path_checks) if path_checks else ":"
    tpl = r"""#!/usr/bin/env bash
set -uo pipefail
TASK_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$TASK_ROOT" || exit 76
mkdir -p "$TASK_ROOT/logs" "$TASK_ROOT/results"

# 0. 跨平台字符编码保护与确定性哈希种子：仅在目标节点已安装对应 locale 时启用 UTF-8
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

# 1. 远端 SHA256 完整性二次锁校验
if command -v sha256sum >/dev/null 2>&1; then
__SHA_BLOCK__
fi

# 2. 计算节点实地语法与路径预检（写入 scripts/._run_lf.sh 以保持 BASH_SOURCE[0] 仍指向 scripts/，结束后清理）
trap 'rm -f "$TASK_ROOT/scripts/._run_lf.sh"' EXIT
LC_ALL=C awk 'NR==1{sub(/^\357\273\277/,"")} {sub(/\r$/,""); print}' "$TASK_ROOT/scripts/run.sh" > "$TASK_ROOT/scripts/._run_lf.sh"
bash -n "$TASK_ROOT/scripts/._run_lf.sh" || { rm -f "$TASK_ROOT/scripts/._run_lf.sh"; exit 78; }
__CHECKS_BLOCK__

# 3. 记录启动时间戳基线（拦截历史旧文件冒充新产出）并同步重定向执行主脚本
_run_started_iso="$(date -Iseconds 2>/dev/null || date)"
printf '%s\n' "$_run_started_iso" > "$TASK_ROOT/logs/._run_start_marker"
sleep 1
bash "$TASK_ROOT/scripts/._run_lf.sh" >"$TASK_ROOT/logs/run.out" 2>"$TASK_ROOT/logs/run.err"
run_rc=$?
rm -f "$TASK_ROOT/scripts/._run_lf.sh"
printf '%s\n' "$run_rc" > "$TASK_ROOT/logs/exit_code.txt"
if [ -s "$TASK_ROOT/logs/run.out" ]; then tail -n 120 "$TASK_ROOT/logs/run.out"; fi
if [ -s "$TASK_ROOT/logs/run.err" ]; then tail -n 120 "$TASK_ROOT/logs/run.err" >&2; fi

# 4. 零退出码时原地生成折叠体检探针摘要
if [ "$run_rc" -eq 0 ]; then
{
    echo "=== 1. 目录文件清单与大小 ==="
    if [ -d "$TASK_ROOT/results" ]; then
        echo "[顶层正式交付文件 results/ (maxdepth 1)]"
        top_list="$TASK_ROOT/logs/._top_results.tmp"
        find "$TASK_ROOT/results" -maxdepth 1 -type f -not -path '*/.*' -not -path "$TASK_ROOT/smoke_test*" 2>/dev/null | sort | head -n 200 > "$top_list"
        if [ ! -s "$top_list" ]; then
            echo "(无顶层文件)"
        else
            while IFS= read -r tf; do
                [ -z "$tf" ] && continue
                _stale_tag=""
                if [ -f "$TASK_ROOT/logs/._run_start_marker" ] && [ ! "$tf" -newer "$TASK_ROOT/logs/._run_start_marker" ]; then
                    _stale_tag=" [STALE_OLDER_THAN_RUN_START]"
                fi
                echo "$(ls -lh "$tf" 2>/dev/null)${_stale_tag}"
            done < "$top_list"
        fi
        rm -f "$top_list"

        echo "[非临时子目录交付文件 (maxdepth 2..4)]"
        sub_list="$TASK_ROOT/logs/._sub_results.tmp"
        find "$TASK_ROOT/results" -mindepth 2 -maxdepth 4 -type f -not -path '*/.*' -not -path '*/tmp' -not -path '*/tmp/*' -not -path '*/temp' -not -path '*/temp/*' -not -path '*/checkpoints' -not -path '*/checkpoints/*' -not -path '*/cache' -not -path '*/cache/*' -not -path "$TASK_ROOT/smoke_test*" 2>/dev/null | sort | head -n 120 > "$sub_list"
        if [ ! -s "$sub_list" ]; then
            echo "(无非临时子目录文件)"
        else
            while IFS= read -r sf; do
                [ -z "$sf" ] && continue
                _stale_tag=""
                if [ -f "$TASK_ROOT/logs/._run_start_marker" ] && [ ! "$sf" -newer "$TASK_ROOT/logs/._run_start_marker" ]; then
                    _stale_tag=" [STALE_OLDER_THAN_RUN_START]"
                fi
                echo "$(ls -lh "$sf" 2>/dev/null)${_stale_tag}"
            done < "$sub_list"
        fi
        rm -f "$sub_list"

        tmp_dirs="$TASK_ROOT/logs/._tmp_dirs.tmp"
        find "$TASK_ROOT/results" -maxdepth 2 -type d -not -path "$TASK_ROOT/smoke_test*" \( -name tmp -o -name temp -o -name checkpoints -o -name cache \) 2>/dev/null | sort > "$tmp_dirs"
        if [ -s "$tmp_dirs" ]; then
            echo "[临时/中间目录磁盘占用汇总 (不逐文件展开)]"
            while IFS= read -r td; do
                [ -z "$td" ] && continue
                du_sz=$(du -sh "$td" 2>/dev/null | cut -f1)
                fcnt=$(find "$td" -type f 2>/dev/null | wc -l | tr -d ' ')
                echo "  ${du_sz:-?} | files=${fcnt:-0} | $td"
            done < "$tmp_dirs"
        fi
        rm -f "$tmp_dirs"
    fi
    find "$TASK_ROOT" -maxdepth 2 -type f -not -path '*/.*' -not -path '*/tmp' -not -path '*/tmp/*' -not -path '*/temp' -not -path '*/temp/*' -not -path '*/checkpoints' -not -path '*/checkpoints/*' -not -path '*/cache' -not -path '*/cache/*' -not -path "$TASK_ROOT/logs*" -not -path "$TASK_ROOT/scripts*" -not -path "$TASK_ROOT/results*" -not -path "$TASK_ROOT/smoke_test*" -exec ls -lh {} + 2>/dev/null | head -n 40

    echo ""
    echo "=== 2. 压缩文件完整性校验 (.gz) ==="
    gz_file_list="$TASK_ROOT/logs/._gz_list.tmp"
    find "$TASK_ROOT" -maxdepth 4 -type f -name "*.gz" -not -path '*/.*' -not -path '*/tmp' -not -path '*/tmp/*' -not -path '*/temp' -not -path '*/temp/*' -not -path '*/checkpoints' -not -path '*/checkpoints/*' -not -path '*/cache' -not -path '*/cache/*' -not -path "$TASK_ROOT/smoke_test*" 2>/dev/null | sort > "$gz_file_list"
    if [ ! -s "$gz_file_list" ]; then
        echo "(无 .gz 文件)"
    else
        while IFS= read -r gz; do
            [ -z "$gz" ] && continue
            if [ ! -s "$gz" ]; then
                echo "[CORRUPTED:0_BYTES] $gz"
            elif gzip -t "$gz" 2>/dev/null; then
                echo "[OK] $gz"
            else
                echo "[CORRUPTED] $gz"
            fi
        done < "$gz_file_list"
    fi
    rm -f "$gz_file_list"

    echo ""
    echo "=== 3. 结果表行数分布与抽样 ==="
    previewed_tables="|"
    if [ -d "$TASK_ROOT/results" ]; then
        top_tab_list="$TASK_ROOT/logs/._top_tables.tmp"
        find "$TASK_ROOT/results" -maxdepth 1 -type f -not -path '*/.*' -not -path "$TASK_ROOT/smoke_test*" \( -name '*.tsv' -o -name '*.csv' -o -name '*.txt' -o -name '*.bed' -o -name '*.vcf' -o -name '*.gff' -o -name '*.gff3' -o -name '*.gtf' \) 2>/dev/null | sort | head -n 25 > "$top_tab_list"
        if [ -s "$top_tab_list" ]; then
            echo "[顶层正式表格逐表预览 results/* (maxdepth 1, 最多 25 张)]"
            while IFS= read -r tf; do
                [ -z "$tf" ] && continue
                previewed_tables="${previewed_tables}${tf}|"
                tsz=$(wc -c < "$tf" 2>/dev/null | tr -d ' ')
                tlc=$(wc -l < "$tf" 2>/dev/null | tr -d ' ')
                echo "--- TOP-LEVEL TABLE: $tf (lines=${tlc:-0}, bytes=${tsz:-0}) ---"
                if [ "${tlc:-0}" -le 40 ] && [ "${tsz:-0}" -le 12288 ]; then
                    echo "[FULL TABLE]:"
                    cut -c 1-240 "$tf"
                else
                    echo "[HEAD 8]:"
                    head -n 8 "$tf" | cut -c 1-240
                    echo "[TAIL 2]:"
                    tail -n 2 "$tf" | cut -c 1-240
                fi
            done < "$top_tab_list"
        fi
        rm -f "$top_tab_list"
    fi

    for ext in tsv csv txt bed vcf gff gff3 gtf; do
        flist="$TASK_ROOT/logs/._files_${ext}.tmp"
        find "$TASK_ROOT" -maxdepth 4 -type f -name "*.$ext" -not -path '*/.*' -not -path '*/tmp' -not -path '*/tmp/*' -not -path '*/temp' -not -path '*/temp/*' -not -path '*/checkpoints' -not -path '*/checkpoints/*' -not -path '*/cache' -not -path '*/cache/*' -not -path "$TASK_ROOT/logs*" -not -path "$TASK_ROOT/scripts*" -not -path "$TASK_ROOT/smoke_test*" 2>/dev/null | sort > "$flist"
        total=$(wc -l < "$flist" | tr -d ' ')
        if [ "${total:-0}" -eq 0 ]; then
            rm -f "$flist"
            continue
        fi
        empty_cnt=0
        tmp_counts="$TASK_ROOT/logs/._counts_${ext}.tmp"
        : > "$tmp_counts"
        while IFS= read -r f; do
            [ -z "$f" ] && continue
            [ ! -s "$f" ] && empty_cnt=$((empty_cnt + 1))
            lc=$(wc -l < "$f" 2>/dev/null | tr -d ' ')
            printf '%s\t%s\n' "${lc:-0}" "$f" >> "$tmp_counts"
        done < "$flist"
        sort -n -k1,1 "$tmp_counts" > "${tmp_counts}.sorted"
        min_line=$(head -n 1 "${tmp_counts}.sorted")
        max_line=$(tail -n 1 "${tmp_counts}.sorted")
        mid_idx=$(( (total + 1) / 2 ))
        mid_line=$(sed -n "${mid_idx}p" "${tmp_counts}.sorted")
        echo "[后缀分组 .$ext] 文件总数=$total | 0字节空文件=$empty_cnt | min=$(printf '%s' "$min_line" | cut -f1) | median=$(printf '%s' "$mid_line" | cut -f1) | max=$(printf '%s' "$max_line" | cut -f1)"
        seen_samples="|"
        for picked in "$min_line" "$mid_line" "$max_line"; do
            pf=$(printf '%s' "$picked" | cut -f2-)
            plc=$(printf '%s' "$picked" | cut -f1)
            case "$seen_samples" in
                *"|$pf|"*) continue ;;
            esac
            seen_samples="${seen_samples}${pf}|"
            case "$previewed_tables" in
                *"|$pf|"*)
                    echo "--- SAMPLE FILE: $pf (lines=$plc) [已在顶层预览，略去重复内容] ---"
                    continue
                    ;;
            esac
            echo "--- SAMPLE FILE: $pf (lines=$plc) ---"
            echo "[HEAD 3]:"
            head -n 3 "$pf" | cut -c 1-240
            echo "[TAIL 2]:"
            tail -n 2 "$pf" | cut -c 1-240
        done
        rm -f "$flist" "$tmp_counts" "${tmp_counts}.sorted"
    done

    echo ""
    echo "=== 4. 关键非表格交付文件抽检 (.json/.md/.pdf/.png/.svg/.fa/.fasta/.nwk/.rds/.bam) ==="
    nt_list="$TASK_ROOT/logs/._nontab_files.tmp"
    {
        if [ -d "$TASK_ROOT/results" ]; then
            find "$TASK_ROOT/results" -maxdepth 1 -type f -not -path '*/.*' -not -path "$TASK_ROOT/smoke_test*" \( -name '*.json' -o -name '*.md' -o -name '*.pdf' -o -name '*.png' -o -name '*.svg' -o -name '*.fa' -o -name '*.fasta' -o -name '*.nwk' -o -name '*.rds' -o -name '*.bam' \) 2>/dev/null | sort
            find "$TASK_ROOT/results" -mindepth 2 -maxdepth 4 -type f -not -path '*/.*' -not -path '*/tmp' -not -path '*/tmp/*' -not -path '*/temp' -not -path '*/temp/*' -not -path '*/checkpoints' -not -path '*/checkpoints/*' -not -path '*/cache' -not -path '*/cache/*' -not -path "$TASK_ROOT/smoke_test*" \( -name '*.json' -o -name '*.md' -o -name '*.pdf' -o -name '*.png' -o -name '*.svg' -o -name '*.fa' -o -name '*.fasta' -o -name '*.nwk' -o -name '*.rds' -o -name '*.bam' \) 2>/dev/null | sort
        fi
    } | head -n 60 > "$nt_list"
    if [ ! -s "$nt_list" ]; then
        echo "(无此类交付文件)"
    else
        nt_preview_cnt=0
        while IFS= read -r nf; do
            [ -z "$nf" ] && continue
            sz=$(wc -c < "$nf" 2>/dev/null | tr -d ' ')
            echo "[DELIVERABLE] $nf (${sz:-0} bytes)"
            case "$nf" in
                *.json|*.md)
                    if [ "${sz:-0}" -gt 0 ] && [ "$nt_preview_cnt" -lt 12 ]; then
                        nt_preview_cnt=$((nt_preview_cnt + 1))
                        nlc=$(wc -l < "$nf" 2>/dev/null | tr -d ' ')
                        head -n 50 "$nf" | cut -c 1-240
                        if [ "${nlc:-0}" -gt 50 ]; then
                            echo "... [truncated: total ${nlc} lines, ${sz} bytes]"
                        fi
                    fi
                    ;;
            esac
        done < "$nt_list"
    fi
    rm -f "$nt_list"
} > "$TASK_ROOT/logs/probe_summary.txt" 2>&1
__PROVENANCE_BLOCK__
fi

exit "$run_rc"
"""
    prov_block = build_remote_provenance_sh(approved_sha256, entry_sh_text)
    return (
        tpl.replace("__SHA_BLOCK__", sha_block)
        .replace("__CHECKS_BLOCK__", checks_block)
        .replace("__PROVENANCE_BLOCK__", prov_block)
    )


def upload_scripts_tree(bridge: LrwMcpBridge, ws_id: str, rel_dir: str, scripts_dir: Path) -> None:
    """逐文件上传 scripts/* 至远端对应目录（共享助手，消除重复循环）。"""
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


def launch_local_job(task_dir: Path, target: dict[str, Any]) -> dict[str, Any]:
    scripts_dir = task_dir / "scripts"
    found = find_local_entry_script(scripts_dir)
    if not found:
        raise RuntimeError("未找到本地入口脚本 (run.py / run.ps1 / run.sh)")
    entry_kind, entry_path = found

    work_dir = (task_dir / target["work_subdir"]).resolve()
    logs_dir = work_dir / "logs"
    results_dir = work_dir / "results"
    logs_dir.mkdir(parents=True, exist_ok=True)
    results_dir.mkdir(parents=True, exist_ok=True)

    exit_file = logs_dir / "exit_code.txt"
    if exit_file.exists():
        exit_file.unlink()
    out_log = logs_dir / "run.out"
    err_log = logs_dir / "run.err"

    # 使用小型本地 Python 包装器确保无论子进程正常退出还是异常崩溃都能原子写入 exit_code.txt
    runner_py = logs_dir / "_local_runner.py"
    if entry_kind == "python":
        inner_cmd = [sys.executable, str(entry_path.resolve())]
    elif entry_kind == "powershell":
        pwsh = shutil.which("pwsh") or shutil.which("powershell") or "powershell"
        inner_cmd = [pwsh, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(entry_path.resolve())]
    else:
        bash_bin = find_real_bash()
        if not bash_bin:
            raise RuntimeError("本地未找到真实可用的 bash（已跳过 WSL 占位符），无法执行 scripts/run.sh")
        inner_cmd = [bash_bin, str(entry_path.resolve())]

    runner_code = (
        "import os, subprocess, sys, time, pathlib\n"
        f"cmd = {inner_cmd!r}\n"
        f"cwd = {str(work_dir)!r}\n"
        f"out_p = pathlib.Path({str(out_log)!r})\n"
        f"err_p = pathlib.Path({str(err_log)!r})\n"
        f"rc_p = pathlib.Path({str(exit_file)!r})\n"
        f"marker_p = pathlib.Path({str(logs_dir / '._run_start_marker')!r})\n"
        "marker_p.write_text(f'{time.time():.6f}\\n', encoding='utf-8')\n"
        "env = dict(os.environ)\n"
        "env['PYTHONUTF8'] = '1'\n"
        "env['PYTHONIOENCODING'] = 'utf-8'\n"
        "env.setdefault('PYTHONHASHSEED', '42')\n"
        "with out_p.open('wb') as fo, err_p.open('wb') as fe:\n"
        "    rc = subprocess.call(cmd, cwd=cwd, env=env, stdout=fo, stderr=fe)\n"
        "tmp = rc_p.with_suffix('.tmp')\n"
        "with tmp.open('w', encoding='utf-8', newline='\\n') as fh:\n"
        "    fh.write(str(rc))\n"
        "tmp.replace(rc_p)\n"
        "sys.exit(rc)\n"
    )
    write_text_utf8_lf(runner_py, runner_code)

    popen_kwargs: dict[str, Any] = {
        "cwd": str(work_dir),
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if IS_WINDOWS:
        CREATE_NEW_PROCESS_GROUP = 0x00000200
        DETACHED_PROCESS = 0x00000008
        popen_kwargs["creationflags"] = CREATE_NEW_PROCESS_GROUP | DETACHED_PROCESS
    else:
        popen_kwargs["start_new_session"] = True

    proc = subprocess.Popen([sys.executable, str(runner_py)], **popen_kwargs)
    return {
        "backend": "local",
        "handle_type": "local_pid",
        "pid": proc.pid,
        "entry_script": entry_path.name,
        "work_dir": str(work_dir),
        "stdout_path": str(out_log),
        "stderr_path": str(err_log),
        "exit_code_path": str(exit_file),
        "launched_at": now_iso(),
    }


def query_local_job_once(receipt: dict[str, Any], tail_lines: int = 40) -> dict[str, Any]:
    exit_file = Path(receipt["exit_code_path"])
    out_p = Path(receipt["stdout_path"])
    err_p = Path(receipt["stderr_path"])
    pid = int(receipt["pid"])

    out_txt = read_text_utf8(out_p, lossy=True) if out_p.is_file() else ""
    err_txt = read_text_utf8(err_p, lossy=True) if err_p.is_file() else ""

    if exit_file.is_file():
        raw = exit_file.read_text(encoding="utf-8-sig").strip()
        rc = int(raw) if raw.lstrip("-").isdigit() else 1
        return {
            "done": True,
            "status": "succeeded" if rc == 0 else "failed",
            "exit_code": rc,
            "stdout_tail": denoise_log_text(out_txt, max_lines=tail_lines),
            "stderr_tail": denoise_log_text(err_txt, max_lines=tail_lines),
        }

    alive = is_local_pid_alive(pid)
    if alive:
        return {
            "done": False,
            "status": "running",
            "exit_code": None,
            "stdout_tail": denoise_log_text(out_txt, max_lines=tail_lines),
            "stderr_tail": denoise_log_text(err_txt, max_lines=tail_lines),
        }
    return {
        "done": True,
        "status": "failed_unexpected_exit",
        "exit_code": 1,
        "stdout_tail": denoise_log_text(out_txt, max_lines=tail_lines),
        "stderr_tail": denoise_log_text(err_txt or "本地后台进程已消失且未留下 exit_code.txt", max_lines=tail_lines),
    }


def launch_lrw_job(
    bridge: LrwMcpBridge,
    ws_info: dict[str, Any],
    task_dir: Path,
    target: dict[str, Any],
    per_file_sha256: dict[str, str],
    watch: dict[str, Any] | None = None,
) -> dict[str, Any]:
    ws_id = str(ws_info["workspace_id"])
    rel_dir = target["work_subdir"].strip("/")
    scripts_dir = task_dir / "scripts"

    # 1. 逐文件原子上传 scripts/*
    upload_scripts_tree(bridge, ws_id, rel_dir, scripts_dir)

    # 2. 生成并上传带远端 SHA256 复核 + 实地路径预检 + 完成自动探针与溯源账本的包装入口 ._daemon_entry.sh
    run_sh_text = (scripts_dir / "run.sh").read_text(encoding="utf-8-sig")
    approved_sha = str((watch or {}).get("approved_sha256") or "")
    wrapper_sh = build_remote_daemon_entry_sh(per_file_sha256, run_sh_text, approved_sha256=approved_sha)
    bridge.call_tool(
        "workspace_write_file",
        {
            "workspace_id": ws_id,
            "relative_path": f"{rel_dir}/._daemon_entry.sh",
            "content": wrapper_sh,
            "transport": "auto",
            "timeout_sec": 120,
        },
    )

    # 3. 依据显式 --lrw-route 与 batch 资源构建 workspace_run 参数
    route = target["lrw_route"]
    batch = _filter_batch_options(target.get("batch"))
    remote_work_root = str(ws_info.get("remote_work_dir", "")).replace("\\", "/").rstrip("/")
    abs_remote_task_dir = f"{remote_work_root}/{rel_dir}" if remote_work_root else rel_dir
    # 显式 cd 到绝对任务目录，彻底免疫远程 /bin/bash -lc 登录脚本跳回 $HOME 或 PBS 默认从 $HOME 启动的问题
    safe_cmd = f"cd {shlex.quote(abs_remote_task_dir)} && bash {shlex.quote(abs_remote_task_dir + '/._daemon_entry.sh')}"
    run_args: dict[str, Any] = {
        "workspace_id": ws_id,
        "working_dir": rel_dir,
        "command": safe_cmd,
        "timeout_sec": 300,
    }
    if route == "direct":
        run_args["force"] = "direct"
        run_args["background"] = True
    else:
        run_args["force"] = "cluster"
        node_mode = str(ws_info.get("node_execution_mode") or "")
        if batch:
            if route == "ssh":
                raise RuntimeError("配置冲突: --lrw-route ssh 不能与调度器 batch 资源 (--cpu/--mem 等) 同时使用。")
            if node_mode == "submit_only" and route == "auto":
                run_args["execution_path"] = "submit"
            batch.setdefault("jobname", derive_default_jobname(task_dir, scheduler=ws_info.get("scheduler")))
            run_args["batch"] = batch
        elif route == "submit" or (node_mode == "submit_only" and route == "auto"):
            run_args["execution_path"] = "submit"
            run_args["batch"] = {"jobname": derive_default_jobname(task_dir, scheduler=ws_info.get("scheduler"))}
        elif route == "ssh":
            run_args["execution_path"] = "ssh"
            run_args["background"] = True
        if target.get("compute_node"):
            run_args["compute_node"] = str(target["compute_node"])

    res = bridge.call_tool("workspace_run", run_args)
    job_id = res.get("job_id") or (res.get("job") or {}).get("job_id")
    task_id = res.get("task_id")

    if job_id:
        return {
            "backend": "lrw",
            "handle_type": "scheduler_job",
            "workspace_id": ws_id,
            "workspace_name": ws_info.get("name"),
            "remote_host": ws_info.get("remote_host"),
            "rel_work_dir": rel_dir,
            "job_id": str(job_id),
            "execution_path": "submit",
            "batch": res.get("batch"),
            "launched_at": now_iso(),
        }
    if task_id:
        receipt = {
            "backend": "lrw",
            "handle_type": "ssh_task",
            "workspace_id": ws_id,
            "workspace_name": ws_info.get("name"),
            "remote_host": ws_info.get("remote_host"),
            "compute_node": res.get("compute_node"),
            "rel_work_dir": rel_dir,
            "task_id": str(task_id),
            "execution_path": res.get("execution_path", "ssh"),
            "launched_at": now_iso(),
        }
        if res.get("status") == "unknown":
            w = watch if watch is not None else load_watch_state(task_dir)
            w["receipt"] = receipt
            w["phase"] = "UNKNOWN_NEEDS_CHECK"
            save_watch_state(task_dir, w)
            raise RuntimeError(
                f"远端后台任务启动状态为 unknown (task_id={task_id})，为防止重复运行已停止自动重提。"
                f"请用 `python daemon_runner.py status {task_dir}` 检查: {res.get('start_error', '')}"
            )
        return receipt
    raise RuntimeError(f"workspace_run 返回了未识别的结构: {json.dumps(res, ensure_ascii=False)}")


def launch_lrw_array_job(
    bridge: LrwMcpBridge,
    ws_info: dict[str, Any],
    task_dir: Path,
    target: dict[str, Any],
    per_file_sha256: dict[str, str],
) -> dict[str, Any]:
    """上传 scripts/* 后通过 lrworkspace `workspace_submit` 提交 Slurm/PBS 并行命令阵列并纳入 daemon_runner 监控"""
    ws_id = str(ws_info["workspace_id"])
    rel_dir = target["work_subdir"].strip("/")
    scripts_dir = task_dir / "scripts"
    cmd_rel = _normalize_commands_relpath(target.get("commands_file"))
    cmd_path = (scripts_dir / cmd_rel).resolve()
    if scripts_dir.resolve() not in cmd_path.parents or not cmd_path.is_file():
        raise RuntimeError(f"未找到阵列命令清单文件: scripts/{cmd_rel}")

    raw_cmds = cmd_path.read_text(encoding="utf-8-sig")
    cmd_lines = [ln.strip() for ln in raw_cmds.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
    if not cmd_lines:
        raise RuntimeError(f"scripts/{cmd_rel} 过滤空行与注释后为空，拒绝提交空阵列。")

    # 1. 逐文件上传 scripts/* 并上传阵列子任务 SHA256 锁校验脚本 ._array_guard.sh
    upload_scripts_tree(bridge, ws_id, rel_dir, scripts_dir)
    guard_sh = build_array_guard_sh(per_file_sha256)
    bridge.call_tool(
        "workspace_write_file",
        {
            "workspace_id": ws_id,
            "relative_path": f"{rel_dir}/._array_guard.sh",
            "content": guard_sh,
            "transport": "auto",
            "timeout_sec": 120,
        },
    )
    guarded_cmds = wrap_array_commands_with_guard(cmd_lines)

    # 2. 构建符合 workspace_submit schema 的 batch 参数（默认固定 shuffle_seed=42 保证子任务编号可复现）并正式提交
    batch = _filter_batch_options(target.get("batch"))
    batch.setdefault("jobname", derive_default_jobname(task_dir, scheduler=ws_info.get("scheduler")))
    batch.setdefault("shuffle_seed", 42)

    submit_args: dict[str, Any] = {
        "workspace_id": ws_id,
        "working_dir": rel_dir,
        "commands_text": "\n".join(guarded_cmds) + "\n",
        "batch": batch,
        "submit": True,
        "timeout_sec": 300,
    }
    res = bridge.call_tool("workspace_submit", submit_args)
    job_info = res.get("job") or {}
    job_id = res.get("job_id") or job_info.get("job_id")
    if not job_id:
        raise RuntimeError(f"workspace_submit 返回了未识别的结构（缺少 job_id）: {json.dumps(res, ensure_ascii=False)}")

    batch_info = res.get("batch") or {}
    return {
        "backend": "lrw",
        "handle_type": "scheduler_array",
        "workspace_id": ws_id,
        "workspace_name": ws_info.get("name"),
        "remote_host": ws_info.get("remote_host"),
        "rel_work_dir": rel_dir,
        "job_id": str(job_id),
        "execution_path": "submit_array",
        "commands_file": f"scripts/{cmd_rel}",
        "command_count": batch_info.get("command_count") or len(cmd_lines),
        "array_tasks": batch_info.get("array_tasks"),
        "array_parallel": batch_info.get("array_parallel"),
        "cpu_per_task": batch_info.get("cpu_per_task"),
        "scheduler": batch_info.get("scheduler"),
        "run_id": batch_info.get("run_id"),
        "run_relative": batch_info.get("run_relative"),
        "run_directory": batch_info.get("run_directory"),
        "manifest_path": batch_info.get("manifest_path"),
        "stdout_directory": batch_info.get("stdout_directory"),
        "stderr_directory": batch_info.get("stderr_directory"),
        "batch": batch_info or batch,
        "per_file_sha256_count": len(per_file_sha256),
        "launched_at": now_iso(),
    }


TERMINAL_SCHEDULER_FAIL_STATES = {
    "failed",
    "cancelled",
    "canceled",
    "timeout",
    "nodefail",
    "node_fail",
    "outofmemory",
    "out_of_memory",
    "bootfail",
    "deadline",
    "preempted",
}


def query_lrw_job_once(bridge: LrwMcpBridge, receipt: dict[str, Any], tail_lines: int = 50) -> dict[str, Any]:
    ws_id = str(receipt["workspace_id"])
    htype = receipt["handle_type"]

    if htype in ("scheduler_job", "scheduler_array"):
        job_id = str(receipt["job_id"])
        diag = bridge.call_tool("workspace_diagnose_job", {"workspace_id": ws_id, "job_id": job_id})
        state_val = diag.get("state")
        if isinstance(state_val, dict) and "Unknown" in state_val:
            state_str = f"Unknown({state_val['Unknown']})"
            done = False
            unknown = True
            norm_state = state_str.lower()
        elif state_val is None:
            state_str = "Unknown(None)"
            done = False
            unknown = True
            norm_state = state_str.lower()
        else:
            state_str = str(state_val)
            norm_state = state_str.lower()
            unknown = norm_state.startswith("unknown")
            done = norm_state == "completed" or norm_state in TERMINAL_SCHEDULER_FAIL_STATES

        diag_rc = diag.get("exit_code")
        if norm_state == "completed":
            if isinstance(diag_rc, int) and not isinstance(diag_rc, bool) and diag_rc != 0:
                rc: int | None = diag_rc
            else:
                rc = 0
        elif done:
            rc = diag_rc if (isinstance(diag_rc, int) and not isinstance(diag_rc, bool) and diag_rc != 0) else 1
        else:
            rc = None

        stdout_raw = str(diag.get("stdout_tail") or "")
        stderr_raw = str(diag.get("stderr_tail") or "")
        if htype == "scheduler_array" and done and rc is not None and rc != 0:
            arr_err, arr_out = collect_array_failure_diagnostics(bridge, receipt)
            if arr_err:
                stderr_raw = f"{arr_err}\n\n{stderr_raw}".strip() if stderr_raw.strip() else arr_err
            if arr_out:
                stdout_raw = f"{arr_out}\n\n{stdout_raw}".strip() if stdout_raw.strip() else arr_out

        # 运行中或完结阵列/调度作业若 diagnose 未返回日志尾部，主动补拉 slurm_status / slurm_logs 与 array.0001 子任务实时日志
        if not stdout_raw.strip() and not stderr_raw.strip():
            try:
                logs_res = bridge.call_tool("workspace_slurm_logs", {"workspace_id": ws_id, "job_id": job_id})
                if isinstance(logs_res, dict):
                    stdout_raw = str(logs_res.get("stdout") or logs_res.get("stdout_tail") or "")
                    stderr_raw = str(logs_res.get("stderr") or logs_res.get("stderr_tail") or "")
                elif isinstance(logs_res, str):
                    stdout_raw = logs_res
            except Exception:
                pass

        run_rel = str(receipt.get("run_relative") or "").replace("\\", "/").strip("/")
        if htype == "scheduler_array" and run_rel and (not stdout_raw.strip() and not stderr_raw.strip()):
            for stream_sub, target_kind in (("out", "out"), ("err", "err")):
                try:
                    sf = bridge.call_tool(
                        "workspace_search_files",
                        {
                            "workspace_id": ws_id,
                            "root": "work",
                            "relative_path": f"{run_rel}/array.0001/{stream_sub}",
                            "max_results": 8,
                            "timeout_sec": 30,
                        },
                    )
                    entries = sf.get("files") or sf.get("entries") or sf.get("matches") or []
                    chunks: list[str] = []
                    for it in entries[:4]:
                        rel_f = (it.get("relative_path") or it.get("path") or it.get("name") or "") if isinstance(it, dict) else str(it)
                        rel_f = str(rel_f).strip("/")
                        if not rel_f:
                            continue
                        if not rel_f.startswith(run_rel):
                            rel_f = f"{run_rel}/array.0001/{stream_sub}/{Path(rel_f).name}"
                        rf = bridge.call_tool(
                            "workspace_read_file",
                            {"workspace_id": ws_id, "root": "work", "relative_path": rel_f, "timeout_sec": 30},
                        )
                        c_txt = str(rf.get("content") or "").strip()
                        if c_txt:
                            tail_c = "\n".join(c_txt.splitlines()[-18:])
                            chunks.append(f"[{Path(rel_f).name}]\n{tail_c}")
                    if chunks:
                        if target_kind == "out":
                            stdout_raw = "\n\n".join(chunks)
                        else:
                            stderr_raw = "\n\n".join(chunks)
                except Exception:
                    pass

        return {
            "done": done,
            "unknown": unknown,
            "status": state_str,
            "exit_code": rc,
            "signatures": diag.get("signatures", []),
            "stdout_tail": denoise_log_text(stdout_raw, max_lines=tail_lines),
            "stderr_tail": denoise_log_text(stderr_raw, max_lines=tail_lines),
        }

    task_id = str(receipt["task_id"])
    logs_obj = bridge.call_tool(
        "workspace_task_logs",
        {"workspace_id": ws_id, "task_id": task_id, "max_bytes": 32768, "timeout_sec": 120},
    )
    status_str = str(logs_obj.get("status", "unknown"))
    exit_code = logs_obj.get("exit_code")
    done = (status_str == "succeeded" and exit_code == 0) or (
        status_str == "failed" and isinstance(exit_code, int) and 1 <= exit_code <= 255
    )
    combined_log = f"{logs_obj.get('stdout', '')}\n{logs_obj.get('stderr', '')}"
    sigs: list[str] = []
    if done and exit_code != 0 and combined_log.strip():
        try:
            cls_res = bridge.call_tool("workspace_diagnose_classify", {"log_text": combined_log[-16000:]})
            sigs = cls_res.get("signatures", [])
        except Exception:
            pass

    return {
        "done": done,
        "unknown": status_str == "unknown",
        "status": status_str,
        "hostname": logs_obj.get("hostname") or receipt.get("compute_node"),
        "exit_code": int(exit_code) if (done and exit_code is not None) else None,
        "signatures": sigs,
        "stdout_tail": denoise_log_text(logs_obj.get("stdout", ""), max_lines=tail_lines),
        "stderr_tail": denoise_log_text(logs_obj.get("stderr", ""), max_lines=tail_lines),
    }


def fetch_remote_probe(bridge: LrwMcpBridge, receipt: dict[str, Any], probe_out: Path) -> None:
    """优先通过零负载 workspace_read_file 读取 logs/probe_summary.txt；阵列任务缺失时回退为只读诊断摘要"""
    ws_id = str(receipt["workspace_id"])
    rel_dir = str(receipt.get("rel_work_dir") or "").strip("/")
    try:
        if rel_dir:
            res = bridge.call_tool(
                "workspace_read_file",
                {
                    "workspace_id": ws_id,
                    "root": "work",
                    "relative_path": f"{rel_dir}/logs/probe_summary.txt",
                    "timeout_sec": 120,
                },
            )
            content = res.get("content", "")
            if content.strip():
                write_text_utf8_lf(probe_out, content)
                fetch_remote_provenance_files(bridge, receipt, probe_out.parent)
                return
    except Exception:
        if receipt.get("handle_type") != "scheduler_array":
            raise

    if receipt.get("handle_type") != "scheduler_array":
        raise RuntimeError(f"远端未生成 {rel_dir}/logs/probe_summary.txt")

    job_id = str(receipt.get("job_id") or "")
    snap = query_lrw_job_once(bridge, receipt, tail_lines=80)
    lines = [
        "[ARRAY_PROBE] 该任务为 workspace_submit 调度作业阵列，未运行单脚本 ._daemon_entry.sh，以下为只读汇总探针：",
        f"JobID={job_id} | FinalStatus={snap.get('status')} | ExitCode={snap.get('exit_code')} | Signatures={snap.get('signatures', [])}",
        f"Tasks={receipt.get('array_tasks') or '-'} | Parallel={receipt.get('array_parallel') or '-'} | RunDir={receipt.get('run_relative') or '-'}",
    ]
    run_rel = str(receipt.get("run_relative") or "").replace("\\", "/").strip("/")
    if run_rel:
        try:
            mf = bridge.call_tool(
                "workspace_read_file",
                {
                    "workspace_id": ws_id,
                    "root": "work",
                    "relative_path": f"{run_rel}/array.0001/manifest.tsv",
                    "timeout_sec": 120,
                },
            )
            mf_txt = str(mf.get("content") or "").strip()
            if mf_txt:
                lines.append("\n=== 阵列清单 (array.0001/manifest.tsv) ===\n" + "\n".join(mf_txt.splitlines()[:120]))
        except Exception as exc:
            lines.append(f"\n(提示: 未读取到 array.0001/manifest.tsv: {exc})")
    if rel_dir:
        try:
            sf = bridge.call_tool(
                "workspace_search_files",
                {
                    "workspace_id": ws_id,
                    "root": "work",
                    "relative_path": f"{rel_dir}/results",
                    "max_results": 120,
                    "timeout_sec": 60,
                },
            )
            entries = sf.get("files") or sf.get("entries") or sf.get("matches") or []
            if isinstance(entries, list) and entries:
                lines.append("\n=== 阵列产出文件清单 (results/) ===")
                for it in entries[:120]:
                    if isinstance(it, dict):
                        p = it.get("relative_path") or it.get("path") or it.get("name") or ""
                        sz = it.get("size_bytes") if it.get("size_bytes") is not None else it.get("size")
                        lines.append(f"- {p}" + (f" ({sz} bytes)" if sz is not None else ""))
                    elif isinstance(it, str):
                        lines.append(f"- {it}")
        except Exception:
            pass
    if snap.get("stderr_tail"):
        lines.append("\n=== STDERR TAIL ===\n" + str(snap["stderr_tail"]))
    if snap.get("stdout_tail"):
        lines.append("\n=== STDOUT TAIL ===\n" + str(snap["stdout_tail"]))
    write_text_utf8_lf(probe_out, "\n".join(lines) + "\n")
