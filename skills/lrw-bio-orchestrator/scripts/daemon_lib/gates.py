"""零额度前置硬规则闸门、smoke_test 静态校验与本地/远端入口及探针脚本生成。"""

from __future__ import annotations

import ast
import collections
import gzip
import io
import re
import shlex
import shutil
import statistics
import subprocess
import tokenize
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .agy_client import read_first_status_line
from .core import decode_bytes_safe, find_real_bash, read_text_utf8, write_text_utf8_lf
from .state import _normalize_commands_relpath, list_clean_script_files


def find_local_entry_script(scripts_dir: Path) -> tuple[str, Path] | None:
    for kind, fname in [("python", "run.py"), ("powershell", "run.ps1"), ("bash", "run.sh")]:
        p = scripts_dir / fname
        if p.is_file():
            return kind, p
    return None


_MSYS_SANDBOX_ERR_MARKERS = (
    "ntcreatedirectoryobject",
    "0xc0000022",
    "status_access_denied",
    "cygwin's heap",
    "msys-2.0.dll",
)


def _check_bash_syntax_local(real_bash: str, lf_bytes: bytes) -> tuple[bool, str | None]:
    """仅用于 backend=local：在当前本地 Bash 环境严格执行 bash -n 校验（绝不静默跳过）。"""
    try:
        res = subprocess.run([real_bash, "-n"], input=lf_bytes, capture_output=True, text=False, timeout=15)
    except Exception as exc:
        return False, f"本地 bash -n 执行异常 ({exc})；本地模式请确保 bash 可运行或改用 scripts/run.py / run.ps1"
    if res.returncode == 0:
        return True, None
    err_txt = decode_bytes_safe(res.stderr).strip()
    low = err_txt.lower()
    if any(m in low for m in _MSYS_SANDBOX_ERR_MARKERS):
        first_line = err_txt.splitlines()[0] if err_txt else f"exit={res.returncode}"
        return (
            False,
            f"当前本地环境无法启动 MSYS bash ({first_line})，无法在本地校验/运行 Shell 脚本；"
            "本地模式请改用 scripts/run.py 或 scripts/run.ps1，或在可用的本地 Bash 环境中运行",
        )
    return False, f"存在 Bash 语法错误:\n{err_txt}"


def _check_ps1_syntax_local(ps1_path: Path) -> tuple[bool, str | None]:
    """仅用于 backend=local：在本地 PowerShell 环境中通过语言解析器校验 .ps1 语法。"""
    ps_bin = shutil.which("pwsh") or shutil.which("powershell")
    if not ps_bin:
        return False, "当前本地环境未找到 powershell / pwsh，无法校验并执行 .ps1 脚本；请改用 scripts/run.py"
    script = (
        "$e = $null; "
        "[void][System.Management.Automation.Language.Parser]::ParseFile($args[0], [ref]$null, [ref]$e); "
        "if ($e -and $e.Count -gt 0) { $e | ForEach-Object { [Console]::Error.WriteLine($_.ToString()) }; exit 1 }"
    )
    try:
        res = subprocess.run(
            [ps_bin, "-NoProfile", "-Command", script, str(ps1_path.resolve())],
            capture_output=True,
            text=False,
            timeout=15,
        )
    except Exception as exc:
        return False, f"本地 PowerShell 语法检查调用失败 ({exc})"
    if res.returncode == 0:
        return True, None
    err_txt = decode_bytes_safe(res.stderr).strip() or decode_bytes_safe(res.stdout).strip()
    return False, f"存在 PowerShell 语法错误:\n{err_txt}"


def _collect_python_docstring_spans(tree: ast.AST) -> list[tuple[tuple[int, int], tuple[int, int]]]:
    spans: list[tuple[tuple[int, int], tuple[int, int]]] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
                val = first.value
                if val.end_lineno is not None and val.end_col_offset is not None:
                    spans.append(((val.lineno, val.col_offset), (val.end_lineno, val.end_col_offset)))
    return spans


def _has_empty_except_handler(tree: ast.AST) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.ExceptHandler) and node.body:
            if all(
                isinstance(st, ast.Pass)
                or (isinstance(st, ast.Expr) and isinstance(st.value, ast.Constant) and st.value.value is Ellipsis)
                for st in node.body
            ):
                return True
    return False


def _strip_comments_for_scan(suffix: str, text: str) -> str:
    """扫描禁用模式前剥离注释行（Python 仅剥离注释与 docstring，保留普通字符串以防嵌套违禁命令）。"""
    if suffix == ".py":
        doc_spans: list[tuple[tuple[int, int], tuple[int, int]]] = []
        try:
            doc_spans = _collect_python_docstring_spans(ast.parse(text))
        except SyntaxError:
            doc_spans = []
        try:
            out: list[str] = []
            for tok in tokenize.generate_tokens(io.StringIO(text).readline):
                if tok.type == tokenize.COMMENT:
                    continue
                if tok.type == tokenize.STRING and any(s <= tok.start and tok.end <= e for s, e in doc_spans):
                    continue
                out.append(tok.string)
                if tok.type in (tokenize.NEWLINE, tokenize.NL):
                    out.append("\n")
                else:
                    out.append(" ")
            return "".join(out)
        except (tokenize.TokenError, IndentationError):
            pass
    kept: list[str] = []
    for ln in text.splitlines():
        s = ln.lstrip()
        if s.startswith("#") and not s.startswith(("#SBATCH", "#PBS")):
            continue
        kept.append(ln)
    return "\n".join(kept)


def zero_token_pre_gate(
    scripts_dir: Path,
    server_doc: Path,
    target: dict[str, Any],
) -> list[str]:
    """唤醒代码审核员之前执行的零 Token 静态硬规则闸门（不写 __pycache__、不触发远程作业排队）"""
    errors: list[str] = []
    backend = target["backend"]
    files = list_clean_script_files(scripts_dir)
    if not files:
        return ["scripts/ 目录为空，未生成任何脚本文件"]

    if backend == "lrw":
        if target.get("lrw_route") == "array":
            cmd_rel = _normalize_commands_relpath(target.get("commands_file"))
            cmd_path = (scripts_dir / cmd_rel).resolve()
            if scripts_dir.resolve() not in cmd_path.parents or not cmd_path.is_file():
                return [f"远程 lrw array 模式下必须提供 scripts/{cmd_rel} 命令清单文件"]
            raw_cmds = cmd_path.read_text(encoding="utf-8-sig")
            valid_cmds = [ln.strip() for ln in raw_cmds.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
            if not valid_cmds:
                return [f"scripts/{cmd_rel} 过滤空行与注释后没有任何可执行命令"]
            entry_kind, entry_path = "array_cmds", cmd_path
        else:
            entry_sh = scripts_dir / "run.sh"
            if not entry_sh.is_file():
                return ["远程 lrw 模式下必须提供主入口脚本 scripts/run.sh"]
            entry_kind, entry_path = "bash", entry_sh
    real_bash = find_real_bash() if backend == "local" else None
    if backend != "lrw":
        found = find_local_entry_script(scripts_dir)
        if not found:
            return ["本地 local 模式下必须提供 scripts/run.py、scripts/run.ps1 或 scripts/run.sh 之一作为主入口"]
        entry_kind, entry_path = found
        if entry_kind == "bash" and not real_bash:
            errors.append("本地模式使用了 scripts/run.sh，但当前机器未找到真实可用的 bash（已跳过 WSL 占位符或当前沙箱无法启动 MSYS bash）；请改写为 scripts/run.py 或 scripts/run.ps1")

    # 1. 内存级 Python 语法树检查（不产生 .pyc 污染 scripts/ 哈希）、UTF-8 BOM/CRLF 检查；仅 local 模式在本机对应环境中校验 .sh / .ps1（lrw 交由远端 Linux 首步 bash -n）
    for f in files:
        raw_bytes = f.read_bytes()
        if raw_bytes.startswith(b"\xef\xbb\xbf") and (f.suffix in (".sh", ".py", ".pl") or f.resolve() == entry_path.resolve()):
            errors.append(f"{f.name} 包含 UTF-8 BOM (EF BB BF)，在 Linux 下会破坏 shebang 或解释器解析，请改为无 BOM UTF-8")
        if backend == "lrw" and f.suffix == ".sh" and b"\r\n" in raw_bytes:
            errors.append(f"{f.name} 包含 Windows CRLF (\\r\\n) 行尾，远程辅助 Shell 脚本须统一为 LF")
        try:
            content = raw_bytes.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            errors.append(f"{f.name} 不是有效的 UTF-8 编码文件 ({exc})，请统一保存为 UTF-8 无 BOM + LF")
            continue
        if f.suffix == ".py":
            try:
                ast.parse(content, filename=f.name)
            except SyntaxError as exc:
                errors.append(f"{f.name} 存在 Python 语法错误 (行 {exc.lineno}): {exc.msg}")
        elif backend == "local" and f.suffix == ".sh":
            if not real_bash:
                if f.resolve() != entry_path.resolve():
                    errors.append(f"{f.name}: 本地环境未找到真实可用的 bash（已跳过 WSL 占位符或沙箱无法启动 MSYS bash），无法在本地校验/运行 Shell 脚本；请改用 .py 或 .ps1")
            else:
                lf_bytes = content.replace("\r\n", "\n").replace("\r", "\n").encode("utf-8")
                ok_sh, err_sh = _check_bash_syntax_local(real_bash, lf_bytes)
                if not ok_sh:
                    errors.append(f"{f.name} {err_sh or 'Bash 检查失败'}")
        elif backend == "local" and f.suffix == ".ps1":
            ok_ps, err_ps = _check_ps1_syntax_local(f)
            if not ok_ps:
                errors.append(f"{f.name} {err_ps or 'PowerShell 检查失败'}")

    # 2. 主入口严苛头部检查
    entry_lines = entry_path.read_text(encoding="utf-8-sig").splitlines()
    header_30 = "\n".join(entry_lines[:30])
    if entry_kind == "bash" and "set -euo pipefail" not in header_30:
        errors.append(f"{entry_path.name} 前 30 行内缺少 'set -euo pipefail'")
    if entry_kind == "powershell" and "$ErrorActionPreference" not in header_30:
        errors.append(f"{entry_path.name} 前 30 行内缺少 '$ErrorActionPreference = \"Stop\"'")

    # 3. 防偷懒、防吞错、防嵌套调度红线扫描
    banned_patterns: list[tuple[str, str]] = [
        (r"\bconda\s+activate\b", "严禁使用 conda activate，请直接引用环境档案中的软件二进制绝对路径"),
        (r"\|\|\s*true\b", "检测到 '|| true' 强行吞报错"),
        (r"2>\s*/dev/null", "检测到 '2>/dev/null' 屏蔽错误流"),
        (r"\b(argparse|optparse)\b", "分析脚本严禁使用 argparse/optparse 包装，请将参数大写变量平铺在开头前 25 行"),
    ]
    if backend == "lrw":
        banned_patterns.extend([
            (r"^#(?:SBATCH|PBS)\b", "lrworkspace 统一接管调度资源，脚本内禁止写 #SBATCH / #PBS 头"),
            (r"\b(?:sbatch|qsub)\s+", "lrworkspace 禁止在脚本内嵌套调用 sbatch / qsub"),
        ])

    for f in files:
        raw_text = f.read_text(encoding="utf-8-sig")
        if re.search(r"\bTODO\b", raw_text):
            errors.append(f"{f.name}: 代码中仍留有未完成的 TODO 占位符")
        py_parsed = False
        if f.suffix.lower() == ".py":
            try:
                py_tree = ast.parse(raw_text, filename=f.name)
                py_parsed = True
                if _has_empty_except_handler(py_tree):
                    errors.append(f"{f.name}: 检测到空 except 块（仅含 pass 或 ...）吞掉异常")
            except SyntaxError:
                py_parsed = False
        scan_text = _strip_comments_for_scan(f.suffix.lower(), raw_text)
        for pat, msg in banned_patterns:
            if re.search(pat, scan_text, flags=re.M):
                errors.append(f"{f.name}: {msg}")
        if not py_parsed and re.search(r"except\s*(?:Exception|BaseException)?\s*:\s*pass\b", scan_text, flags=re.M):
            errors.append(f"{f.name}: 检测到 'except: pass' 吞掉异常")

    # 4. 顶部前 25 行大写路径变量白名单与本地真实存在性校验（命令清单 array_cmds 跳过）
    verified_paths: set[str] = set()
    if server_doc.is_file():
        for raw_ln in server_doc.read_text(encoding="utf-8-sig").splitlines():
            s = raw_ln.strip()
            if not s or s.startswith("#") or "[PROBED_NOT_FOUND" in s:
                continue
            body = s.lstrip("-*").strip()
            if body.startswith("/") or re.match(r"^[A-Za-z]:[/\\]", body):
                verified_paths.add(body)
            elif ":" in body:
                _, val = body.split(":", 1)
                val = val.strip().strip("`")
                if val.startswith("/") or re.match(r"^[A-Za-z]:[/\\]", val):
                    verified_paths.add(val)

    top_25 = "\n".join(entry_lines[:25]) if entry_kind != "array_cmds" else ""
    var_pattern = re.compile(r"^\s*\$?([A-Z][A-Z0-9_]*)\s*=\s*[\"']([^\"'$\n]+)[\"']", re.M)
    for m in var_pattern.finditer(top_25):
        var_name, raw_path = m.group(1), m.group(2).strip()
        is_bin = var_name.endswith(("_BIN", "_EXEC"))
        is_input = var_name.endswith(("_IN", "_REF", "_FA", "_FASTA", "_GFF", "_GTF", "_BAM", "_VCF", "_FQ", "_TSV", "_CSV"))
        is_self_managed_env = ("/.pixi/" in raw_path or "/.venv/" in raw_path or "pixi-envs/" in raw_path)
        if is_bin:
            if backend == "lrw" and not raw_path.startswith("/"):
                errors.append(
                    f"远程 lrw 模式下软件路径 {var_name}='{raw_path}' 必须是以 '/' 开头的绝对路径"
                )
            elif server_doc.is_file() and (raw_path not in verified_paths) and not is_self_managed_env:
                errors.append(
                    f"软件路径 {var_name}='{raw_path}' 未在环境档案 {server_doc.name} 中登记；"
                    "严禁猜测路径，若需独立安装请使用已登记的 pixi 在工作区内创建 .pixi 环境"
                )
        if backend == "local" and (is_bin or is_input):
            p = Path(raw_path)
            if is_bin and not p.is_file() and not shutil.which(raw_path):
                errors.append(f"本地软件路径不存在: {var_name}='{raw_path}'")
            elif is_input and (not p.is_file() or p.stat().st_size == 0):
                errors.append(f"本地输入文件缺失或为空 (0 bytes): {var_name}='{raw_path}'")

    return errors


def check_engineer_smoke_test(smoke_file: Path, scripts_dir: Path) -> tuple[str, str | None]:
    """核验本地 backend=local 工程师在实际本机环境完成的极小数据 smoke_test 记录（零审核 Token）。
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


def zero_token_smoke_script_gate(smoke_dir: Path, target: dict[str, Any]) -> list[str]:
    """远端 lrw 执行 smoke_test 前的零额度静态检查，确保 state/smoke_test/run_smoke.sh 干净安全。"""
    smoke_sh = smoke_dir / "run_smoke.sh"
    if not smoke_sh.is_file():
        return [
            "BACKEND=lrw 下 smoke_test 必须在远端实际运行环境执行，请在 state/smoke_test/run_smoke.sh 中编写极小数据冒烟测试脚本"
            "（使用 ./scripts/...、./smoke_test/inputs/...、./smoke_test/outputs/... 与 servers/*.md 中的真实工具绝对路径；严禁放进 scripts/ 或正式 results/）。"
        ]
    errors: list[str] = []
    raw_bytes = smoke_sh.read_bytes()
    if raw_bytes.startswith(b"\xef\xbb\xbf"):
        errors.append("state/smoke_test/run_smoke.sh 包含 UTF-8 BOM，请改为无 BOM UTF-8 + LF")
    try:
        content = raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        return [f"state/smoke_test/run_smoke.sh 不是有效 UTF-8 文件 ({exc})"]

    header_30 = "\n".join(content.splitlines()[:30])
    if "set -euo pipefail" not in header_30:
        errors.append("state/smoke_test/run_smoke.sh 前 30 行内缺少 'set -euo pipefail'")

    # 远程 lrw 环境下不在本机执行 bash -n，统一由远端 Linux ._smoke_entry.sh 首步校验 run_smoke.sh 与 scripts/*.sh
    scan_txt = _strip_comments_for_scan(".sh", content)
    for pat, msg in [
        (r"\bconda\s+activate\b", "严禁使用 conda activate，请直接引用环境档案中的软件二进制绝对路径"),
        (r"\|\|\s*true\b", "检测到 '|| true' 强行吞报错"),
        (r"2>\s*/dev/null", "检测到 '2>/dev/null' 屏蔽错误流"),
        (r"^#(?:SBATCH|PBS)\b", "lrworkspace 统一接管调度资源，run_smoke.sh 内禁止写 #SBATCH / #PBS 头"),
        (r"\b(?:sbatch|qsub)\s+", "lrworkspace 禁止在 run_smoke.sh 内嵌套调用 sbatch / qsub"),
    ]:
        if re.search(pat, scan_txt, flags=re.M):
            errors.append(f"state/smoke_test/run_smoke.sh: {msg}")
    return errors


def build_remote_smoke_entry_sh() -> str:
    """生成远端极小数据 smoke_test 包装脚本（不触碰正式 results/，仅覆盖 smoke_test/outputs/）。"""
    return r"""#!/usr/bin/env bash
set -uo pipefail
TASK_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$TASK_ROOT" || exit 76
mkdir -p "$TASK_ROOT/smoke_test/outputs"

export PYTHONUTF8=1
export PYTHONIOENCODING=utf-8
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
for _sf in "$TASK_ROOT"/scripts/*.sh; do
    [ -f "$_sf" ] || continue
    bash -n "$_sf" || exit 78
done
LC_ALL=C awk 'NR==1{sub(/^\357\273\277/,"")} {sub(/\r$/,""); print}' "$TASK_ROOT/smoke_test/run_smoke.sh" > "$TASK_ROOT/smoke_test/._run_smoke_lf.sh"
bash -n "$TASK_ROOT/smoke_test/._run_smoke_lf.sh" || exit 78
bash "$TASK_ROOT/smoke_test/._run_smoke_lf.sh"
rc=$?
exit "$rc"
"""


def collect_local_probe(work_dir: Path, probe_out: Path) -> None:
    """纯 Python 本地结果体检探针（跨 Windows / Linux / macOS，不依赖 GNU find/wc/gzip 命令）"""
    lines: list[str] = ["=== 1. 目录文件清单与大小 ==="]
    all_files: list[Path] = []
    if work_dir.is_dir():
        for p in sorted(work_dir.rglob("*")):
            rel = p.relative_to(work_dir)
            if len(rel.parts) > 4 or any(part.startswith(".") for part in rel.parts):
                continue
            if p.is_file():
                all_files.append(p)
                sz = p.stat().st_size
                lines.append(f"{sz:>12} bytes | {rel.as_posix()}")

    lines.append("\n=== 2. 压缩文件完整性校验 (.gz) ===")
    gz_files = [p for p in all_files if p.suffix == ".gz"]
    if not gz_files:
        lines.append("(无 .gz 文件)")
    for gz in gz_files:
        rel = gz.relative_to(work_dir).as_posix()
        if gz.stat().st_size == 0:
            lines.append(f"[CORRUPTED:0_BYTES] {rel}")
            continue
        try:
            with gzip.open(gz, "rb") as fh:
                while fh.read(1024 * 1024):
                    pass
            lines.append(f"[OK] {rel}")
        except Exception as exc:
            lines.append(f"[CORRUPTED] {rel} ({exc})")

    lines.append("\n=== 3. 结果表行数分布与抽样 (.tsv/.csv/.txt/.bed/.vcf/.gff/.gtf) ===")
    tabular_exts = {".tsv", ".csv", ".txt", ".bed", ".vcf", ".gff", ".gff3", ".gtf"}
    by_ext: dict[str, list[tuple[int, Path]]] = collections.defaultdict(list)
    for f in all_files:
        if f.suffix.lower() in tabular_exts and "logs" not in f.relative_to(work_dir).parts:
            with f.open("rb") as fh:
                lcount = sum(buf.count(b"\n") for buf in iter(lambda: fh.read(1024 * 1024), b""))
            by_ext[f.suffix.lower()].append((lcount, f))

    for ext, items in sorted(by_ext.items()):
        items.sort(key=lambda x: x[0])
        counts = [c for c, _ in items]
        empty_cnt = sum(1 for _, p in items if p.stat().st_size == 0)
        lines.append(
            f"[后缀分组 {ext}] 文件总数={len(items)} | 0字节空文件={empty_cnt} | "
            f"行数 min={counts[0]}, median={int(statistics.median(counts))}, max={counts[-1]}"
        )
        # 多样本折叠：仅抽样最小、中位、最大最多 3 个代表文件
        sample_indices = sorted({0, len(items) // 2, len(items) - 1})
        for idx in sample_indices:
            cnt, fp = items[idx]
            rel = fp.relative_to(work_dir).as_posix()
            raw_lines = read_text_utf8(fp, lossy=True).splitlines()
            head3 = [ln[:240] for ln in raw_lines[:3]]
            tail2 = [ln[:240] for ln in raw_lines[-2:]] if len(raw_lines) > 3 else []
            lines.append(f"--- SAMPLE FILE: {rel} (lines={cnt}, bytes={fp.stat().st_size}) ---")
            lines.append("[HEAD 3]:\n" + "\n".join(head3))
            if tail2:
                lines.append("[TAIL 2]:\n" + "\n".join(tail2))

    write_text_utf8_lf(probe_out, "\n".join(lines) + "\n")


def build_remote_daemon_entry_sh(per_file_sha256: dict[str, str], entry_sh_text: str) -> str:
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

# 0. 跨平台字符编码保护：仅在目标节点已安装对应 locale 时启用 UTF-8，避免 LC_ALL=C 下 cut/sort/python 中文异常
export PYTHONUTF8=1
export PYTHONIOENCODING=utf-8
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

# 3. 同步重定向执行主脚本（零 /dev/fd 进程替换依赖，避免 HPC 容器或受限节点报错与 tee 竞态）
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
    find "$TASK_ROOT" -maxdepth 3 -not -path '*/.*' -not -path "$TASK_ROOT/logs*" -not -path "$TASK_ROOT/smoke_test*" -exec ls -lh {} + 2>/dev/null | head -n 120

    echo ""
    echo "=== 2. 压缩文件完整性校验 (.gz) ==="
    gz_file_list="$TASK_ROOT/logs/._gz_list.tmp"
    find "$TASK_ROOT" -maxdepth 3 -type f -name "*.gz" -not -path '*/.*' -not -path "$TASK_ROOT/smoke_test*" 2>/dev/null | sort > "$gz_file_list"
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
    echo "=== 3. 结果表行数分布与离群抽样 ==="
    for ext in tsv csv txt bed vcf gff gff3 gtf; do
        flist="$TASK_ROOT/logs/._files_${ext}.tmp"
        find "$TASK_ROOT" -maxdepth 3 -type f -name "*.$ext" -not -path '*/.*' -not -path "$TASK_ROOT/logs*" -not -path "$TASK_ROOT/scripts*" -not -path "$TASK_ROOT/smoke_test*" 2>/dev/null | sort > "$flist"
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
            echo "--- SAMPLE FILE: $pf (lines=$plc) ---"
            echo "[HEAD 3]:"
            head -n 3 "$pf" | cut -c 1-240
            echo "[TAIL 2]:"
            tail -n 2 "$pf" | cut -c 1-240
        done
        rm -f "$flist" "$tmp_counts" "${tmp_counts}.sorted"
    done
} > "$TASK_ROOT/logs/probe_summary.txt" 2>&1
fi

exit "$run_rc"
"""
    return tpl.replace("__SHA_BLOCK__", sha_block).replace("__CHECKS_BLOCK__", checks_block)


def zero_token_physical_probe_gate(probe_text: str) -> list[str]:
    """唤醒结果审核员之前的零额度物理断言闸门"""
    issues: list[str] = []
    for ln in probe_text.splitlines():
        if "[CORRUPTED" in ln:
            issues.append(f"压缩文件损坏或为空: {ln.strip()}")
        m = re.search(r"\[后缀分组\s+(\.\w+)\].*0字节空文件=(\d+)", ln)
        if m and int(m.group(2)) > 0:
            issues.append(f"结果组 {m.group(1)} 中存在 {m.group(2)} 个 0 字节空文件")
    return issues
