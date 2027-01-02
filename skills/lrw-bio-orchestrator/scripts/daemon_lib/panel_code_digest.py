"""深度提取生信核心软件代表性命令（目的/输入/输出/参数）与自写脚本结构化语义说明（目的/输入/输出/过滤与统计方法）。"""

from __future__ import annotations

import ast
import os
import re
from pathlib import Path
from typing import Any

from .core import read_text_utf8
from .panel_disk_cache import get_disk_code_view_cache, put_disk_code_view_cache
from .state import calc_scripts_sha256, list_clean_script_files
from .walkthrough import WALKTHROUGH_FILENAME, WALKTHROUGH_WAIT_NOTICE

_SHELL_GLUE_PREFIXES = (
    "set ", "export ", "mkdir ", "cd ", "echo ", "printf ", "date", "sleep ",
    "trap ", "rm ", "mv ", "cp ", "touch ", "chmod ", "ln ", "wait", "shift",
    "return", "exit", "local ", "readonly ", "unset ", "umask ", "ulimit ",
    "then", "else", "elif ", "fi", "for ", "while ", "do", "done",
    "case ", "esac", "}", "{", "[[", "[ ", "test ", ":", "true", "false",
    "cat ", "tail ", "head ", "ls ", "pwd", "EOF", "flock ", "stat ", "readlink ",
)

_INTERPRETERS = {"python", "python3", "rscript", "perl", "bash", "sh", "awk", "sed"}
_COMPRESS_ONLY_TOOLS = {"igzip", "pigz", "gzip", "bgzip", "zcat", "gunzip", "tar", "xz"}
_WRAPPER_RUN_RE = re.compile(r"^(?:/usr/bin/|/bin/)?(?:env\s+)?(?:bash|sh)\s+(?:\./)?scripts/run\.sh\b")
_VAR_ASSIGN_RE = re.compile(r"^([A-Z][A-Z0-9_]{1,40})=(.+)$")
_LONG_BIN_PATH_RE = re.compile(r"(?:/[A-Za-z0-9_.-]+){2,}/(?:bin|envs/[^/\s]+/bin)/([A-Za-z0-9_.-]+)")
_VERKKO_MICRO_RUN_RE = re.compile(r"\s+--(?:sto|mbg|utg|spl|ali|pop|utp|lay|sub|par|cns)-run(?:\s+\S+){3}")
_USAGE_RE = re.compile(r"Usage:\s*([A-Za-z0-9_.-]+)\s+([^\n\"'\\]+)", re.I)

_TOOL_PURPOSE_KB: dict[str, str] = {
    "verkko": "融合高精度 HiFi 读段与超长 ONT UL 读段进行 T2T 端粒到端粒基因组组装",
    "hifiasm": "基于 PacBio HiFi（及可选超长 UL / Hi-C）读段进行高连续性单倍型/主组装从头拼接",
    "meryl": "构建 k-mer 频数数据库或执行集合运算以评估基因组组装碱基一致性 QV 与完整性",
    "yak": "基于短读长/HiFi k-mer 索引独立核算基因组组装质量值（QV）与错误率",
    "blastn": "进行核酸序列同源比对以定位目标基因、载体质粒或特征序列在组装序列上的精确落点",
    "makeblastdb": "为目标组装序列或参考序列构建 BLAST 本地核酸/蛋白检索数据库",
    "minimap2": "执行长读长测序数据或基因组间高速全长序列比对",
    "samtools": "对 BAM/CRAM 比对结果进行排序、建索引、过滤与覆盖度统计",
    "iqtree": "基于最大似然法（ML）与演化替换模型推断系统发育树并评估节点支持率",
    "iqtree2": "基于最大似然法（ML）与演化替换模型推断系统发育树并评估节点支持率",
    "codeml": "基于密码子演化模型（PAML）估计支系/位点 dN/dS（ω）选择压力或重构祖先序列",
    "hyphy": "运行系统发育密码子模型检测支系或位点水平的正选择/松弛选择信号",
    "mafft": "对同源蛋白或核酸序列执行高精度多序列比对（MSA）",
    "star": "执行高灵敏度跨剪接位点转录组 RNA-seq 读段基因组比对",
    "isoquant": "基于长读长转录组（ONT/Iso-Seq）数据进行转录本重构、异构体鉴定与定量",
    "salmon": "基于准比对模型对转录本异构体表达丰度进行快速无偏定量",
    "featurecounts": "按基因/外显子注释统计比对读段计数矩阵",
    "bedtools": "执行基因组区间交集、侧翼窗口提取与覆盖度运算",
    "bcftools": "对变异位点（VCF/BCF）进行检出、过滤与基因型统计",
    "orthofinder": "鉴定跨物种直系同源基因群（Orthogroups）并推断基因家族演化事件",
}

_CODE_VIEW_CACHE: dict[tuple[str, str, float, float, str, str], dict[str, Any]] = {}


def _collect_shell_env_info(lines: list[str]) -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
    """
    从 run.sh 扫描：
    - bin_aliases: HIFIASM_BIN -> hifiasm, VERKKO_BIN -> verkko
    - scalar_consts: HIFI_COV -> 25, MIN_UL_LEN -> 10000, TELO_MOTIF -> CCCTAA
    - path_vars: UL_FILTERED -> *.ul_ge10k.fastq.gz, HIFI_LINK -> *.hifi-corrected.fasta.gz
    """
    bin_aliases: dict[str, str] = {}
    scalar_consts: dict[str, str] = {}
    path_vars: dict[str, str] = {}

    for raw in lines:
        s = raw.strip()
        m = _VAR_ASSIGN_RE.match(s)
        if not m:
            continue
        k, v = m.group(1), m.group(2).strip()
        if v.startswith("(") or "$(" in v or "`" in v:
            continue
        v_unq = v.strip("\"'")
        # 若形如 CODEML_BIN="$1"，根据变量名推断工具名（如 codeml / hyphy / iqtree）
        if re.match(r"^\$\{?\d+\}?$", v_unq) and k.endswith(("_BIN", "_EXEC", "_EXE", "_TOOL")):
            inferred = k.rsplit("_", 1)[0].lower()
            if inferred and inferred not in ("python", "bash", "sh"):
                bin_aliases[k] = inferred
            continue
        # 处理 ${VAR:-default/path/foo.fq.gz}
        m_def = re.match(r"^\$\{[A-Za-z0-9_]+:-([^}]+)\}$", v_unq)
        if m_def:
            v_unq = m_def.group(1).strip("\"'")
        first_tok = v_unq.split()[0] if v_unq.split() else ""
        if k.endswith(("_BIN", "_EXEC", "_EXE", "_CMD", "_TOOL")) or "/bin/" in first_tok:
            base = Path(first_tok).name
            if base and re.match(r"^[A-Za-z0-9_.-]+$", base):
                bin_aliases[k] = base
        elif first_tok.endswith((".py", ".R", ".pl", ".sh", ".awk")):
            base_s = Path(first_tok).name
            if base_s:
                bin_aliases[k] = f"scripts/{base_s}"
        elif re.match(r"^[A-Za-z0-9_.-]{1,24}$", v_unq) and k not in ("SP", "DRY_RUN"):
            scalar_consts[k] = v_unq
        elif "/" in v_unq or "." in v_unq:
            leaf = Path(v_unq.replace("${SP}", "<样本>").replace("$SP", "<样本>")).name
            if leaf and len(leaf) <= 64:
                path_vars[k] = leaf

    return bin_aliases, scalar_consts, path_vars


def _extract_shell_statements_with_arrays(lines: list[str]) -> list[tuple[str, str]]:
    """
    同时支持：
    1. Bash 数组命令定义 `VERKKO_CMD=( "$VERKKO_BIN" -d ... )` + `"${VERKKO_CMD[@]}"` 还原为完整单条命令；
    2. 反斜杠续行与 `if ! cmd ...; then` 解包；
    3. 携带紧邻的 `# Step ...` 注释上下文用于推断目的。
    """
    stmts: list[tuple[str, str]] = []
    array_defs: dict[str, list[str]] = {}
    in_arr_name = ""
    arr_buf: list[str] = []
    in_heredoc = False
    heredoc_delim = ""
    cont_buf = ""
    last_step_comment = ""

    for raw in lines:
        s = raw.strip()
        if in_heredoc:
            if s == heredoc_delim:
                in_heredoc = False
            continue
        if in_arr_name:
            if s.startswith("#") or not s:
                continue
            if s == ")" or s.endswith(")"):
                tail = s[:-1].strip()
                if tail:
                    arr_buf.append(tail)
                array_defs[in_arr_name] = list(arr_buf)
                in_arr_name = ""
                arr_buf = []
            else:
                arr_buf.append(s.rstrip("\\").strip())
            continue

        if s.startswith("#"):
            c_txt = s.lstrip("#- ").strip()
            if len(c_txt) >= 6 and not set(c_txt) <= {"-", "="}:
                if any(w in c_txt.lower() for w in ("step", "步骤", "阶段", "assembly", "filter", "qc", "align", "count", "summary", "组装", "过滤", "质控", "统计", "合并")):
                    last_step_comment = c_txt
            continue

        m_hd = re.search(r"<<-?\s*['\"]?([A-Za-z0-9_]+)['\"]?", s)
        if m_hd:
            in_heredoc = True
            heredoc_delim = m_hd.group(1)
            cont_buf = ""
            continue

        m_arr_start = re.match(r"^([A-Z][A-Z0-9_]{1,40})=\(\s*(.*)$", s)
        if m_arr_start:
            rest = m_arr_start.group(2).strip()
            if rest.endswith(")"):
                inner = rest[:-1].strip()
                if inner:
                    array_defs[m_arr_start.group(1)] = [inner]
            else:
                in_arr_name = m_arr_start.group(1)
                arr_buf = [rest] if rest else []
            continue

        if not s:
            if cont_buf:
                stmts.append((cont_buf.strip(), last_step_comment))
                cont_buf = ""
            continue

        if s.endswith("\\"):
            cont_buf = f"{cont_buf} {s[:-1].strip()}".strip()
            continue

        full = f"{cont_buf} {s}".strip() if cont_buf else s
        cont_buf = ""

        # 展开数组执行 "${VERKKO_CMD[@]}"
        m_arr_exec = re.match(r'^"?\$\{([A-Z][A-Z0-9_]{1,40})\[@\]\}"?(.*)$', full)
        if m_arr_exec and m_arr_exec.group(1) in array_defs:
            expanded = " ".join(array_defs[m_arr_exec.group(1)]) + (" " + m_arr_exec.group(2).strip() if m_arr_exec.group(2).strip() else "")
            stmts.append((expanded.strip(), last_step_comment))
        else:
            stmts.append((full, last_step_comment))

    if cont_buf:
        stmts.append((cont_buf.strip(), last_step_comment))

    # 若数组定义了但通过别的方式触发，兜底补充生信命令数组
    used_joined = "\n".join(x[0] for x in stmts)
    for arr_k, arr_tokens in array_defs.items():
        joined_arr = " ".join(arr_tokens).strip()
        if joined_arr and joined_arr not in used_joined and "CMD" in arr_k:
            stmts.append((joined_arr, last_step_comment))

    return stmts


def _clean_command_tokens(
    cmd: str,
    bin_aliases: dict[str, str],
    scalar_consts: dict[str, str],
) -> str:
    out = cmd.strip()
    out = re.sub(r"^(?:flock\s+[^\s]+\s+|/usr/bin/time\s+-[a-zA-Z]+\s+|nohup\s+)+", "", out).strip()
    for var_name, tool_base in sorted(bin_aliases.items(), key=lambda kv: len(kv[0]), reverse=True):
        out = re.sub(rf'"?\$\{{{re.escape(var_name)}\}}"?|"?\${re.escape(var_name)}\b"?', tool_base, out)
    out = _LONG_BIN_PATH_RE.sub(r"\1", out)
    # 替换已知标量常量（按变量名长度降序 + 词边界，防止 $THREADS 误伤 $THREADS_PER_JOB）
    for ck, cv in sorted(scalar_consts.items(), key=lambda kv: len(kv[0]), reverse=True):
        out = re.sub(rf'"?\$\{{{re.escape(ck)}\}}"?|"?\${re.escape(ck)}\b"?', cv, out)
    # 折叠 verkko 11 组细粒度 Snakemake 子规则资源分配参数，突出真正影响组装科学结果的核心参数
    if _VERKKO_MICRO_RUN_RE.search(out):
        out = _VERKKO_MICRO_RUN_RE.sub("", out)
    out = re.sub(r"\s+(?:1?>|2>|&>)+\s*\"?\$?[A-Za-z0-9_{}/.-]*(?:log|err)[A-Za-z0-9_{}/.-]*\"?(?:\s+2>&1)?", "", out, flags=re.I)
    out = re.sub(r"\s{2,}", " ", out).strip()
    return out


def _describe_core_tool_command(
    pretty_cmd: str,
    step_comment: str,
    path_vars: dict[str, str],
    spec_text: str,
) -> dict[str, Any]:
    tokens = pretty_cmd.split()
    tool = Path(tokens[0].strip("\"'")).name
    tool_low = tool.lower()

    def _human_var(v: str) -> str:
        raw = v.strip("\"'")
        m = re.match(r"^\$\{?([A-Z][A-Z0-9_]+)\}?$", raw)
        if m and m.group(1) in path_vars:
            return f"{path_vars[m.group(1)]}"
        return raw.replace("${SP}", "<样本>").replace("$SP", "<样本>")

    inputs: list[str] = []
    outputs: list[str] = []
    params: list[str] = []

    i = 1
    while i < len(tokens):
        t = tokens[i]
        nxt = tokens[i + 1] if i + 1 < len(tokens) else ""
        if tool_low == "verkko":
            if t == "--hifi" and nxt:
                inputs.append(f"HiFi 读段 ({_human_var(nxt)})")
                i += 2
                continue
            if t == "--nano" and nxt:
                inputs.append(f"超长 ONT UL 读段 ({_human_var(nxt)})")
                i += 2
                continue
            if t == "-d" and nxt:
                outputs.append(f"组装目录 {_human_var(nxt)} (assembly.fasta / assembly.homopolymer-compressed.gfa / assembly.scfmap)")
                i += 2
                continue
        elif tool_low == "hifiasm":
            if t == "-o" and nxt:
                outputs.append(f"组装前缀 {_human_var(nxt)} (*.p_ctg.gfa / *.bp.p_ctg.gfa)")
                i += 2
                continue
            if t == "--ul" and nxt:
                inputs.append(f"超长 ONT UL 读段 ({_human_var(nxt)})")
                i += 2
                continue
            if not t.startswith("-") and (any(ext in t.lower() for ext in (".fq", ".fastq", ".fa", ".fasta", "hifi")) or "$" in t):
                inputs.append(f"HiFi 读段 ({_human_var(t)})")
                i += 1
                continue
        elif tool_low == "meryl":
            if t in ("count", "difference", "union-sum", "intersect") and t not in params:
                params.append(f"子命令 {t}")
                i += 1
                continue
            if t == "output" and nxt:
                outputs.append(f"k-mer 数据库 ({_human_var(nxt)})")
                i += 2
                continue
            if t.startswith(("k=", "threads=", "memory=")):
                params.append(t)
                i += 1
                continue
            if not t.startswith("-") and ("$" in t or any(ext in t.lower() for ext in (".fq", ".fastq", ".fa", ".meryl"))):
                inputs.append(_human_var(t))
                i += 1
                continue

        if t in ("-o", "--out", "--output", "-out", "--outdir", "-O") and nxt:
            outputs.append(_human_var(nxt))
            i += 2
            continue
        if t in ("-i", "--in", "--input", "-query", "-db", "-b", "--bam") and nxt:
            inputs.append(_human_var(nxt))
            i += 2
            continue
        if t.startswith("-"):
            if nxt and not nxt.startswith("-"):
                params.append(f"{t} {_human_var(nxt)}")
                i += 2
            else:
                params.append(t)
                i += 1
            continue
        i += 1

    base_purpose = _TOOL_PURPOSE_KB.get(tool_low) or ""
    if not base_purpose and step_comment:
        base_purpose = re.sub(r"^Step\s*\d+\s*[:：-]?\s*", "", step_comment, flags=re.I)
    if not base_purpose:
        for ln in spec_text.splitlines():
            if tool_low in ln.lower() and len(ln.strip()) >= 12 and not ln.strip().startswith(("BACKEND", "WORKSPACE")):
                base_purpose = re.sub(r"^[-*#\d.)\s]+", "", ln.strip()).replace("**", "")[:90]
                break
    if not base_purpose:
        base_purpose = f"调用 {tool} 执行核心生信计算"

    return {
        "tool": tool,
        "purpose": base_purpose,
        "inputs": "、".join(dict.fromkeys(inputs)) or "见命令参数中的输入序列/比对文件",
        "outputs": "、".join(dict.fromkeys(outputs)) or "写入任务结果目录对应产出文件",
        "key_params": params[:10],
        "command": pretty_cmd,
    }


def extract_core_tool_commands(
    scripts_dir: Path,
    spec_text: str = "",
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """
    提取真正的核心外部生信软件命令（排除 `bash run.sh` 套壳、排除 `python3 -c` 行内算术、排除自写 `scripts/*.py` 调用），
    并同时收集每个自写脚本在 `run.sh` 中的调用实参上下文供下方自写脚本语义分析使用。
    """
    if not scripts_dir.is_dir():
        return [], {}

    custom_names = {
        fp.name
        for fp in list_clean_script_files(scripts_dir)
        if fp.name not in ("commands.txt", "run.sh")
    }
    sh_files = [p for p in [scripts_dir / "run.sh", *sorted(scripts_dir.glob("*.sh"))] if p.is_file()]
    seen_sh: set[Path] = set()
    ordered_sh: list[Path] = []
    for p in sh_files:
        rp = p.resolve()
        if rp not in seen_sh:
            seen_sh.add(rp)
            ordered_sh.append(rp)

    core_items: list[dict[str, Any]] = []
    seen_cmd_str: set[str] = set()
    script_call_ctx: dict[str, dict[str, Any]] = {}

    all_bin_aliases: dict[str, str] = {}
    all_scalars: dict[str, str] = {}
    all_path_vars: dict[str, str] = {}

    for sh_p in ordered_sh:
        raw_lines = read_text_utf8(sh_p, lossy=True).splitlines()
        b_alias, scalars, p_vars = _collect_shell_env_info(raw_lines)
        all_bin_aliases.update(b_alias)
        all_scalars.update(scalars)
        all_path_vars.update(p_vars)

        for raw_stmt, step_comment in _extract_shell_statements_with_arrays(raw_lines):
            raw_trim = raw_stmt.strip()
            if (
                not raw_trim
                or raw_trim.startswith(("#", "((", "[[", ";;"))
                or raw_trim in (";;", ";&", ";;&")
                or re.match(r"^[A-Za-z0-9_*|\"'${}.-]+\)\s*$", raw_trim)
            ):
                continue
            s = raw_trim
            if s.startswith("if "):
                s = re.sub(r"^if\s+!?\s*", "", s)
                s = re.sub(r";\s*then\b.*$", "", s).strip()
            if not s or s.startswith(("#", "((")) or s.endswith("() {"):
                continue
            if any(s.startswith(pfx) for pfx in _SHELL_GLUE_PREFIXES):
                continue
            if s.startswith(("command -v ", "which ", "grep ", "awk ", "sed ", "cut ", "sort ", "find ", "wc ", "nproc", "free ")):
                continue
            if _WRAPPER_RUN_RE.match(s) or re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", s):
                continue

            pretty = _clean_command_tokens(s, b_alias, scalars)
            pretty = re.sub(r"\s*&\s*$", "", pretty).strip()
            if not pretty or any(pretty.startswith(pfx) for pfx in _SHELL_GLUE_PREFIXES):
                continue
            toks = pretty.split()
            if len(toks) < 2:
                continue
            head = Path(toks[0].strip("\"'")).name.lower()
            if not re.match(r"^[a-z][a-z0-9_.-]{1,32}$", head):
                continue

            # 跳过 python3 -c '...' 行内算术或 --version 探活
            if head in ("python", "python3") and len(toks) >= 2 and toks[1] == "-c":
                continue
            if len(toks) == 2 and toks[1] in ("--version", "-v", "-V", "--help", "-h", "version"):
                continue

            # 若是调用项目内自写脚本（如 python3 "$SCRIPT_DIR/filter_ul_stats.py" ...），记录其实参上下文，不混入外部核心工具命令
            matched_custom = next((cn for cn in custom_names if cn in pretty), None)
            if matched_custom and (head in _INTERPRETERS or f"scripts/{matched_custom}" in pretty or matched_custom in toks[0]):
                call_args: list[str] = []
                after_script = False
                for tk in toks:
                    if matched_custom in tk:
                        after_script = True
                        continue
                    if after_script:
                        call_args.append(tk.strip("\"'"))
                script_call_ctx[matched_custom] = {
                    "step_comment": step_comment,
                    "call_args": call_args,
                    "path_vars": dict(all_path_vars),
                    "scalars": dict(all_scalars),
                }
                continue

            if head in _COMPRESS_ONLY_TOOLS or head in _INTERPRETERS:
                continue

            sub_sig = toks[1] if len(toks) > 1 and not toks[1].startswith(("-", "$", "\"", "/")) else ""
            dedup_sig = f"{head}::{sub_sig}"
            same_tool_cnt = sum(1 for x in core_items if x.get("_sig") == dedup_sig)
            if pretty not in seen_cmd_str and same_tool_cnt < 1:
                seen_cmd_str.add(pretty)
                desc = _describe_core_tool_command(pretty, step_comment, all_path_vars, spec_text)
                desc["_sig"] = dedup_sig
                core_items.append(desc)

    # 若任务脚本本身就是纯外部生信工具脚本（例如在 .py 内通过 subprocess 调 meryl/yak/blastn，而 run.sh 只调 .py），补充从 .py 中提取的核心生信软件命令或从 commands.txt 提取
    cmd_f = scripts_dir / "commands.txt"
    if not core_items and cmd_f.is_file():
        for raw in read_text_utf8(cmd_f, lossy=True).splitlines():
            s = raw.strip()
            if not s or s.startswith("#") or _WRAPPER_RUN_RE.match(s):
                continue
            matched_custom = next((cn for cn in custom_names if cn in s), None)
            if matched_custom:
                continue
            pretty = _clean_command_tokens(s, all_bin_aliases, all_scalars)
            if pretty and pretty not in seen_cmd_str:
                seen_cmd_str.add(pretty)
                core_items.append(_describe_core_tool_command(pretty, "", all_path_vars, spec_text))

    for it in core_items:
        it.pop("_sig", None)
    return core_items[:8], script_call_ctx


def _SynthesizePythonSemantics(
    fp: Path,
    txt: str,
    call_ctx: dict[str, Any],
    spec_text: str,
) -> dict[str, str]:
    """针对自写 Python 脚本提取真实可读的：目的 / 输入 / 输出 / 过滤与统计方法（绝不输出空洞套话或裸函数行数列表）。"""
    name_low = fp.name.lower()
    path_vars: dict[str, str] = call_ctx.get("path_vars") or {}
    scalars: dict[str, str] = call_ctx.get("scalars") or {}
    call_args: list[str] = call_ctx.get("call_args") or []
    step_comment: str = str(call_ctx.get("step_comment") or "")

    mod_doc = ""
    fn_names: set[str] = set()
    fn_docstrings: list[str] = []
    dict_keys: list[str] = []
    const_map: dict[str, str] = {}
    argv_names: dict[int, str] = {}

    try:
        tree = ast.parse(txt)
        mod_doc = (ast.get_docstring(tree) or "").strip()
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef):
                fn_names.add(node.name)
                fdoc = (ast.get_docstring(node) or "").strip()
                if fdoc and not node.name.startswith("_") and len(fn_docstrings) < 4:
                    fn_docstrings.append(fdoc.splitlines()[0].strip())
            elif isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                tname = node.targets[0].id
                if tname.isupper() or isinstance(node.value, (ast.Subscript, ast.Call)):
                    val_seg = ast.unparse(node.value).strip()
                    if tname.isupper() and len(val_seg) <= 80:
                        const_map[tname] = val_seg
                    m_arg = re.search(r"sys\.argv\[(\d+)\]", val_seg)
                    if m_arg:
                        argv_names[int(m_arg.group(1))] = tname
            elif isinstance(node, ast.Dict):
                for k_node in node.keys:
                    if isinstance(k_node, ast.Constant) and isinstance(k_node.value, str):
                        kv = k_node.value
                        if re.match(r"^[a-z][a-z0-9_]{1,28}$", kv) and kv not in dict_keys:
                            dict_keys.append(kv)
    except Exception:
        pass

    m_usage = _USAGE_RE.search(txt)
    usage_tokens = [x.strip("<>[]") for x in m_usage.group(2).split()] if m_usage else []

    def _resolve_call_arg(idx1: int) -> str:
        if idx1 - 1 < len(call_args):
            raw = call_args[idx1 - 1]
            m_v = re.match(r"^\$\{?([A-Z][A-Z0-9_]+)\}?$", raw)
            if m_v:
                vn = m_v.group(1)
                if vn in path_vars:
                    return path_vars[vn]
                if vn in scalars:
                    return scalars[vn]
                return vn
            return raw
        if idx1 - 1 < len(usage_tokens):
            return usage_tokens[idx1 - 1]
        return argv_names.get(idx1, "")

    # 识别输入与输出文件模式
    in_items: list[str] = []
    out_items: list[str] = []
    param_thresholds: list[str] = []

    max_idx = max([len(usage_tokens), len(call_args), *(argv_names.keys() or [0])])
    for idx in range(1, max_idx + 1):
        p_label = argv_names.get(idx) or (usage_tokens[idx - 1] if idx - 1 < len(usage_tokens) else "")
        p_low = p_label.lower()
        resolved = _resolve_call_arg(idx)
        if not p_low and not resolved:
            continue
        if any(w in p_low for w in ("bin", "threads", "wait_sec", "mem", "yak_b", "species")):
            continue
        if any(w in p_low for w in ("min_", "max_", "kmer", "len", "cov", "win", "thresh", "cutoff")):
            param_thresholds.append(f"{p_label}={resolved}" if resolved and resolved != p_label else p_label)
        elif p_low.startswith("out") or "out_" in p_low or "_out" in p_low:
            out_items.append(resolved or p_label)
        elif p_low.startswith("in") or any(w in p_low for w in ("fq", "fa", "asm", "ngs", "hifi", "ul", "plasmid", "egfp", "mrfp", "meryl", "shared", "bam", "vcf", "tsv")):
            in_items.append(resolved or p_label)

    # 扫描脚本内显式读写的代表性结果文件名
    file_literals = re.findall(r"['\"]([A-Za-z0-9_{}./-]+\.(?:tsv|csv|md|json|fa|fasta|fastq\.gz|fq\.gz))['\"]", txt)
    for fl in file_literals:
        fl_clean = fl.replace("{sp}", "<样本>").replace("{species}", "<样本>")
        if fl_clean.endswith(".tmp"):
            continue
        if any(k in fl_clean.lower() for k in ("report", "summary", "benchmark", "pass", "stats", "hits", "all.", "result", "qc")):
            if fl_clean not in out_items:
                out_items.append(fl_clean)

    # 检测脚本内部调用的外部工具与核心算法特征
    ext_tools_used: list[str] = []
    for tool_kw, label in (
        ("meryl", "meryl k-mer 集合运算与频数统计"),
        ("yak", "yak k-mer 独立 QV 质量值核算"),
        ("blastn", "blastn 序列同源比对定位"),
        ("igzip", "igzip 高速流式解压"),
        ("pigz", "pigz 多线程并行压缩"),
        ("minimap2", "minimap2 序列比对"),
        ("samtools", "samtools BAM 处理"),
        ("iqtree", "IQ-TREE 系统发育推断"),
        ("codeml", "PAML codeml 选择压力/祖先重构"),
        ("hyphy", "HyPhy 选择检验"),
    ):
        if tool_kw in txt.lower():
            ext_tools_used.append(label)

    has_subproc = "subprocess" in txt or "run_cmd" in fn_names
    method_parts: list[str] = []
    if has_subproc and "igzip" in txt.lower() and ("min_len" in txt.lower() or "len(seq)" in txt):
        min_v = next((x.split("=")[-1] for x in param_thresholds if "len" in x.lower()), scalars.get("MIN_UL_LEN", "阈值"))
        method_parts.append(f"使用 `igzip -dc` 流式读取原始 FASTQ，按读长 `>= {min_v} bp` 逐条过滤并用 `pigz` 多线程压缩原子写盘")
    if ("before_reads" in txt and "after_reads" in txt) or ("compute_n50" in fn_names):
        method_parts.append("同步统计过滤前后读段数、总碱基数（bp）、保留比例及读长 N50")
    if "TELO_FWD_RE" in const_map or "re.compile" in txt and ("TTAGGG" in txt or "CCCTAA" in txt):
        win_v = " ".join(const_map.get("END_WIN", "10000").split())
        method_parts.append(f"扫描 contig 两端 `{win_v} bp` 窗口内的端粒重复基序 `(TTAGGG)5+` / `(CCCTAA)5+`，统计总长、N50/L50、auN、N 碱基数、两端端粒数、T2T 完整 contig 数与内部 ITS 位点数")
    if "calc_merqury_qv" in fn_names or (has_subproc and "meryl" in txt.lower() and "difference" in txt.lower()):
        k_v = scalars.get("KMER_SIZE", "31")
        method_parts.append(f"利用 `meryl`（`k={k_v}`）统计组装独有错误 k-mer 占总 k-mer 比例，按 Merqury 对数误差公式计算 HiFi 与 NGS 一致性 QV（优先复用共享 k-mer 库，缺失时本地回退建库）")
    if has_subproc and ("compute_yak_qv" in fn_names or "yak_bin" in txt.lower()):
        method_parts.append("调用 `yak qv` 独立交叉核算短读长 k-mer 质量值")
    if has_subproc and ("blastn_bin" in txt.lower() or "run_single_blast" in fn_names):
        method_parts.append("调用 `blastn` 比对定位目标标记序列/质粒在组装 contig 上的插入坐标、比对长度与一致性")
    if "flock" in txt:
        method_parts.append("通过 `fcntl.flock` 文件排他锁等待多样本/多物种全部就绪后确定性合并汇总表")
    if "TOTAL_GB_RANGE" in const_map or "verification_pass.tsv" in txt:
        rng_v = " ".join(const_map.get("TOTAL_GB_RANGE", "").split())
        method_parts.append(f"对照验收区间{f' `{rng_v}`' if rng_v else ''}逐项核验关键指标达标状态并生成验收表")

    if not method_parts:
        if fn_docstrings:
            method_parts.extend(fn_docstrings)
        if ext_tools_used:
            method_parts.append("调用 " + "、".join(ext_tools_used) + " 执行批处理与统计解析")
        if param_thresholds:
            method_parts.append("核心参数/阈值：" + "，".join(param_thresholds))
        if dict_keys:
            method_parts.append("计算并输出指标：" + "、".join(f"`{k}`" for k in dict_keys[:10]))
        if ".tmp" in txt and "replace" in txt:
            method_parts.append("采用 `.tmp` 临时文件写入后原子替换落盘")

    # 推断主要目的（优先 docstring -> 针对脚本语义合成精准中文目的 -> run.sh 步骤注释 -> 01_spec.md 对应描述）
    purpose = ""
    if mod_doc:
        purpose = " ".join(x.strip() for x in mod_doc.splitlines()[:2] if x.strip())[:180]
    if not purpose:
        if "filter" in name_low and "ul" in name_low:
            min_v = scalars.get("MIN_UL_LEN", "10000")
            purpose = f"流式过滤超长 ONT UL 读段（保留 >= {min_v} bp）并统计过滤前后读段数、总碱基量与 N50"
        elif "qc" in name_low and ("verkko" in name_low or "hifiasm" in name_low or "asm" in name_low or "helper" in name_low):
            purpose = "评估基因组组装连续性、端粒/T2T 完整性、meryl/yak k-mer 一致性 QV 及外源标记基因 BLAST 落点"
        elif "summar" in name_low or "merge" in name_low:
            purpose = "在文件锁保护下汇总多样本质控指标、新旧组装对比差异、标记基因落点并执行自动验收断言"
        elif step_comment:
            purpose = re.sub(r"^Step\s*\d+\s*[:：-]?\s*", "", step_comment, flags=re.I)
    if not purpose and spec_text:
        stem = fp.stem.lower()
        for ln in spec_text.splitlines():
            if stem in ln.lower() or any(o.lower() in ln.lower() for o in out_items[:2] if len(o) > 6):
                cleaned = re.sub(r"^[-*#\d.)\s]+", "", ln.strip()).replace("**", "")
                if len(cleaned) >= 12:
                    purpose = cleaned[:140]
                    break
    if not purpose:
        if dict_keys:
            purpose = f"解析上游数据并计算 {', '.join(dict_keys[:5])} 等核心统计指标"
        else:
            purpose = f"执行 `{fp.name}` 数据清洗、统计转换与结果汇总"

    # 输出指标补充（例如 qc_verkko.py 输出哪些统计量）
    out_desc = "、".join(dict.fromkeys(out_items[:6]))
    if dict_keys and len(dict_keys) >= 3:
        metric_preview = "、".join(dict_keys[:8])
        out_desc = f"{out_desc}（含指标：{metric_preview}）" if out_desc else f"统计指标：{metric_preview}"

    return {
        "purpose": purpose,
        "inputs": "、".join(dict.fromkeys(in_items[:6])) or "读取主流程传入的上游序列或中间结果表",
        "outputs": out_desc or "输出统计结果表至任务结果目录",
        "method": "；".join(method_parts) if method_parts else "按规格书阈值进行流式解析、统计汇总与校验输出。",
    }


def _synthesize_r_or_other_semantics(fp: Path, txt: str, spec_text: str) -> dict[str, str]:
    lines = txt.splitlines()
    comments: list[str] = []
    for ln in lines[:40]:
        s = ln.strip()
        if s.startswith("#") and not s.startswith("#!"):
            c = s.lstrip("#- ").strip()
            if len(c) >= 6:
                comments.append(c)
    files = list(dict.fromkeys(re.findall(r"['\"]([A-Za-z0-9_{}./-]+\.(?:tsv|csv|rds|json|pdf|png|bed|vcf|md))['\"]", txt)))
    ins = [f for f in files if any(k in f.lower() for k in ("in", "raw", "count", "meta", "matrix"))][:5]
    outs = [f for f in files if f not in ins][:5]
    pkgs = list(dict.fromkeys(re.findall(r"(?:library|require)\(\s*['\"]?([A-Za-z0-9_.]+)['\"]?\s*\)", txt)))
    purpose = comments[0][:160] if comments else f"运行 `{fp.name}` 进行统计建模与结果表输出"
    if not comments and spec_text:
        for ln in spec_text.splitlines():
            if fp.stem.lower() in ln.lower():
                purpose = re.sub(r"^[-*#\d.)\s]+", "", ln.strip()).replace("**", "")[:140]
                break
    method = "；".join(comments[1:4]) if len(comments) > 1 else (
        f"调用 R 包 {', '.join(pkgs[:6])} 执行统计检验、效应量估计与多重检验校正" if pkgs else "执行数据过滤、分组统计与确定性排序输出"
    )
    return {
        "purpose": purpose,
        "inputs": "、".join(ins) or "上游定量/特征矩阵与样本分组表",
        "outputs": "、".join(outs) or "统计检验结果表",
        "method": method,
    }


def analyze_custom_scripts_semantic(
    scripts_dir: Path,
    per_file_sha: dict[str, str],
    script_call_ctx: dict[str, dict[str, Any]],
    spec_text: str = "",
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for fp in list_clean_script_files(scripts_dir):
        rel = fp.relative_to(scripts_dir).as_posix()
        if rel in ("commands.txt", "run.sh") or fp.suffix.lower() == ".sh":
            continue
        txt = read_text_utf8(fp, lossy=True)
        lines_cnt = len(txt.splitlines())
        ext = fp.suffix.lower()
        sem = (
            _SynthesizePythonSemantics(fp, txt, script_call_ctx.get(fp.name) or {}, spec_text)
            if ext == ".py"
            else _synthesize_r_or_other_semantics(fp, txt, spec_text)
        )
        out.append({
            "label": f"scripts/{rel}",
            "path": str(fp),
            "uri": fp.resolve().as_uri(),
            "lines": lines_cnt,
            "sha": (per_file_sha.get(rel) or "")[:10],
            "purpose": sem["purpose"],
            "inputs": sem["inputs"],
            "outputs": sem["outputs"],
            "method": sem["method"],
        })
    return out


def build_final_code_view_cached(td: Path, watch: dict[str, Any]) -> dict[str, Any]:
    """构建带内存缓存与跨进程持久化缓存的「代码查看」结构化摘要（毫秒级命中，文件变更自动失效更新）。"""
    td = Path(os.path.abspath(str(td)))
    scripts_dir = td / "scripts"
    cur_sha, per_file_sha = calc_scripts_sha256(scripts_dir)
    approved_sha = str(watch.get("approved_sha256") or "")
    confirmed_sha = str(watch.get("confirmed_combined_sha256") or "")
    phase = str(watch.get("phase") or "INIT").upper()

    wt_file = td / WALKTHROUGH_FILENAME
    spec_file = td / "01_spec.md"
    wt_mtime = wt_file.stat().st_mtime if wt_file.is_file() else 0.0
    spec_mtime = spec_file.stat().st_mtime if spec_file.is_file() else 0.0

    cache_key = (str(td), cur_sha, wt_mtime, spec_mtime, approved_sha, f"{confirmed_sha}:{phase}")
    cached = _CODE_VIEW_CACHE.get(cache_key)
    if cached is not None:
        return cached

    disk_key = f"{td}:{cur_sha}:{wt_mtime:.3f}:{spec_mtime:.3f}:{approved_sha}:{confirmed_sha}:{phase}"
    disk_hit = get_disk_code_view_cache(disk_key)
    if disk_hit is not None:
        _CODE_VIEW_CACHE[cache_key] = disk_hit
        return disk_hit

    hist = watch.get("code_confirm_history") if isinstance(watch.get("code_confirm_history"), list) else []
    last_conf = hist[-1] if hist and isinstance(hist[-1], dict) else {}
    conf_by = str(last_conf.get("by") or "")

    is_reviewer_verified = bool(approved_sha and (not cur_sha or cur_sha == approved_sha))
    if is_reviewer_verified:
        ver_badge = "代码审核员已验真锁定"
    elif confirmed_sha and cur_sha == confirmed_sha:
        ver_badge = "架构师已确认" if "architect" in conf_by else "用户已确认"
    elif phase == "WAITING_CODE_CONFIRM":
        ver_badge = "待确认方案"
    elif cur_sha:
        ver_badge = "编写/审核中"
    else:
        ver_badge = "未生成代码"

    wt_clean = ""
    if wt_file.is_file():
        raw_wt = read_text_utf8(wt_file, lossy=True).strip()
        wt_lines = [ln for ln in raw_wt.splitlines() if WALKTHROUGH_WAIT_NOTICE not in ln]
        wt_clean = "\n".join(wt_lines).strip()[:16000]

    spec_text = read_text_utf8(spec_file, lossy=True) if spec_file.is_file() else ""
    core_commands, call_ctx = extract_core_tool_commands(scripts_dir, spec_text=spec_text)
    custom_scripts = analyze_custom_scripts_semantic(scripts_dir, per_file_sha, call_ctx, spec_text=spec_text)
    all_script_pills = [
        {
            "label": f"scripts/{fp.relative_to(scripts_dir).as_posix()}",
            "path": str(fp),
            "uri": fp.resolve().as_uri(),
            "lines": len(read_text_utf8(fp, lossy=True).splitlines()),
        }
        for fp in list_clean_script_files(scripts_dir)
    ]

    result = {
        "task_name": td.name,
        "has_code": bool(all_script_pills or wt_clean),
        "reviewer_verified": is_reviewer_verified,
        "version_badge": ver_badge,
        "sha_short": (approved_sha or confirmed_sha or cur_sha)[:10],
        "core_commands": core_commands,
        "effective_commands": [c["command"] for c in core_commands],
        "custom_scripts": custom_scripts,
        "all_scripts": all_script_pills,
        "walkthrough_md": wt_clean,
    }
    if len(_CODE_VIEW_CACHE) > 96:
        _CODE_VIEW_CACHE.clear()
    _CODE_VIEW_CACHE[cache_key] = result
    put_disk_code_view_cache(disk_key, result)
    return result
