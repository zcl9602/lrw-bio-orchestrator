"""深度提取生信核心软件代表性命令（目的/输入/输出/参数）与自写脚本结构化语义说明（目的/输入/输出/过滤与统计方法）。"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

from .core import read_text_utf8
from .panel_code_semantic import (
    clean_sample_placeholder,
    has_chinese,
    summarize_artifact_list,
    summarize_artifact_token,
    synthesize_python_script_semantics,
)
from .panel_disk_cache import get_disk_code_view_cache, put_disk_code_view_cache
from .state import calc_scripts_sha256, list_clean_script_files
from .walkthrough import WALKTHROUGH_FILENAME, WALKTHROUGH_WAIT_NOTICE

CODE_VIEW_SCHEMA_VER = "v3"

_SHELL_GLUE_PREFIXES = (
    "set ", "export ", "mkdir ", "cd ", "echo ", "printf ", "date", "sleep ",
    "trap ", "rm ", "mv ", "cp ", "touch ", "chmod ", "ln ", "wait", "shift",
    "return", "exit", "local ", "readonly ", "unset ", "umask ", "ulimit ",
    "then", "else", "elif ", "fi", "for ", "while ", "do", "done",
    "case ", "esac", "}", "{", "[[", "[ ", "test ", ":", "true", "false",
    "cat ", "tail ", "head ", "ls ", "pwd", "EOF", "flock ", "stat ", "readlink ",
    "declare ", "typeset ", "read ", "eval ", "source ", "pushd ", "popd ", "let ",
)

_INTERPRETERS = {"python", "python3", "rscript", "perl", "bash", "sh", "awk", "sed"}
_NON_BIO_OS_TOOLS = {
    "igzip", "pigz", "gzip", "bgzip", "zcat", "gunzip", "tar", "xz", "zip", "unzip",
    "df", "du", "xargs", "tee", "time", "timeout", "stdbuf", "nice", "ionice",
    "taskset", "numactl", "env", "seq", "tr", "paste", "join", "comm", "uniq",
    "split", "basename", "dirname", "realpath", "md5sum", "sha256sum", "hostname",
    "uname", "id", "whoami", "ps", "kill", "pkill", "sync", "mktemp",
}

_WRAPPER_RUN_RE = re.compile(r"^(?:/usr/bin/|/bin/)?(?:env\s+)?(?:bash|sh)\s+(?:\./)?scripts/run\.sh\b")
_VAR_ASSIGN_RE = re.compile(r"^(?:local\s+|export\s+|readonly\s+)?([A-Za-z_][A-Za-z0-9_]{1,45})=(.+)$")
_SHELL_FN_DEF_RE = re.compile(r"^(?:function\s+)?([A-Za-z_][A-Za-z0-9_-]*)\s*\(\)\s*\{?")
_LONG_BIN_PATH_RE = re.compile(r"(?:/[A-Za-z0-9_.-]+){2,}/(?:bin|envs/[^/\s]+/bin)/([A-Za-z0-9_.-]+)")
_VERKKO_MICRO_RUN_RE = re.compile(r"\s+--(?:sto|mbg|utg|spl|ali|pop|utp|lay|sub|par|cns)-run(?:\s+\S+){3}")

_TOOL_PURPOSE_KB: dict[str, str] = {
    "verkko": "融合高精度 HiFi 读段与超长 ONT UL 读段进行 T2T 端粒到端粒基因组组装",
    "hifiasm": "基于 PacBio HiFi（及可选超长 UL / Hi-C）读段进行高连续性单倍型/主组装从头拼接",
    "seqtk": "按碱基长度或质量阈值对高通量测序读段执行高速流式筛选与格式转换",
    "meryl": "构建 k-mer 频数数据库或执行集合运算以评估基因组组装碱基一致性 QV 与完整性",
    "yak": "基于短读长/HiFi k-mer 哈希索引独立核算基因组组装质量值（QV）与错误率",
    "blastn": "进行核酸序列同源比对以定位目标基因、载体质粒或特征序列在组装序列上的精确落点",
    "blastp": "进行蛋白序列同源比对以鉴定跨物种直系/旁系同源候选基因",
    "tblastn": "将蛋白查询序列比对至六框翻译基因组序列以检索未注释同源基因座",
    "makeblastdb": "为目标组装序列或参考序列构建 BLAST 本地核酸/蛋白检索数据库",
    "minimap2": "执行长读长测序数据或基因组间高速全长序列比对",
    "samtools": "对 BAM/CRAM 比对结果进行排序、建索引、过滤与覆盖度统计",
    "iqtree": "基于最大似然法（ML）与演化替换模型推断系统发育树或重构边缘祖先序列",
    "iqtree2": "基于最大似然法（ML）与演化替换模型推断系统发育树或重构边缘祖先序列",
    "iqtree3": "基于最大似然法（ML）与演化替换模型推断系统发育树或重构边缘祖先序列",
    "codeml": "基于密码子演化模型（PAML）估计支系/位点 dN/dS（ω）选择压力或重构边缘祖先序列",
    "hyphy": "运行系统发育密码子演化模型检测支系/位点选择压力（aBSREL/BUSTED/RELAX）或重组断点（GARD）",
    "macse": "执行保持密码子阅读框的核酸与蛋白同步多序列比对并识别移码/终止突变",
    "geneconv": "扫描同源多序列比对中的片段统计聚集性以检测基因转换（Gene Conversion）事件",
    "mafft": "对同源蛋白或核酸序列执行高精度多序列比对（MSA）",
    "star": "执行高灵敏度跨剪接位点转录组 RNA-seq 读段基因组比对",
    "isoquant": "基于长读长转录组（ONT/Iso-Seq）数据进行转录本重构、异构体鉴定与定量",
    "salmon": "基于准比对模型对转录本异构体表达丰度进行快速无偏定量",
    "featurecounts": "按基因/外显子注释统计比对读段计数矩阵",
    "bedtools": "执行基因组区间交集、侧翼窗口提取与覆盖度运算",
    "bcftools": "对变异位点（VCF/BCF）进行检出、锚点过滤与基因型统计",
    "orthofinder": "鉴定跨物种直系同源基因群（Orthogroups）并推断基因家族演化事件",
    "compleasm": "基于保守单拷贝直系同源基因库评估基因组组装基因区完整性",
}

_CODE_VIEW_CACHE: dict[tuple[str, ...], dict[str, Any]] = {}


def _split_top_level_semicolons(line: str) -> list[str]:
    parts: list[str] = []
    cur: list[str] = []
    in_sq = False
    in_dq = False
    for ch in line:
        if ch == "'" and not in_dq:
            in_sq = not in_sq
        elif ch == '"' and not in_sq:
            in_dq = not in_dq
        elif ch == ";" and not in_sq and not in_dq:
            seg = "".join(cur).strip()
            if seg:
                parts.append(seg)
            cur = []
            continue
        cur.append(ch)
    tail = "".join(cur).strip()
    if tail:
        parts.append(tail)
    return parts


def _collect_shell_env_info(lines: list[str]) -> tuple[dict[str, str], dict[str, str], dict[str, str], set[str]]:
    """
    从 shell 脚本收集：
    - bin_aliases: HIFIASM_BIN -> hifiasm
    - scalar_consts: MIN_UL_LEN -> 10000（支持同行分号分隔定义，排除动态或分支覆盖变量如 HOM_COV/THREADS）
    - path_vars: 支持多跳变量传递（如 HIFI_NOMEF_FQ="$DEFAULT_HIFI"、BLAST_EGFP_TMP="${BLAST_EGFP_RAW}.tmp"）
    - local_fns: 脚本内自定义 shell 函数名集合（避免把辅助函数误判为外部生信工具）
    """
    bin_aliases: dict[str, str] = {}
    raw_vars: dict[str, list[str]] = {}
    local_fns: set[str] = set()

    for raw in lines:
        s = raw.strip()
        if not s or s.startswith("#"):
            continue
        m_fn = _SHELL_FN_DEF_RE.match(s)
        if m_fn:
            local_fns.add(m_fn.group(1))
            continue
        for seg in _split_top_level_semicolons(s):
            m = _VAR_ASSIGN_RE.match(seg)
            if not m:
                continue
            k, v = m.group(1), m.group(2).strip()
            if v.startswith("(") or "$(" in v or "`" in v:
                continue
            v_unq = v.strip("\"'")
            m_def = re.match(r"^\$\{[A-Za-z0-9_]+:-([^}]+)\}$", v_unq)
            if m_def:
                v_unq = m_def.group(1).strip("\"'")
            if not v_unq:
                continue
            raw_vars.setdefault(k, []).append(v_unq)

    # 先挑出单值定义用于变量展开
    latest_val: dict[str, str] = {k: vals[0] for k, vals in raw_vars.items() if vals}

    def _expand_var(val: str) -> str:
        cur = val
        for _ in range(4):
            nxt = re.sub(
                r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)\b",
                lambda m_ref: (
                    "<样本>"
                    if (m_ref.group(1) or m_ref.group(2)) in ("SP", "SPECIES", "SAMPLE", "SID")
                    else latest_val.get(m_ref.group(1) or m_ref.group(2) or "", m_ref.group(0))
                ),
                cur,
            )
            if nxt == cur:
                break
            cur = nxt
        return cur

    scalar_consts: dict[str, str] = {}
    path_vars: dict[str, str] = {}

    for k, vals in raw_vars.items():
        ku = k.upper()
        v0 = vals[0]
        if re.match(r"^\$\{?\d+\}?$", v0) and ku.endswith(("_BIN", "_EXEC", "_EXE", "_TOOL")):
            inferred = ku.rsplit("_", 1)[0].lower()
            if inferred and inferred not in ("python", "bash", "sh"):
                bin_aliases[k] = inferred
            continue

        expanded = _expand_var(v0)
        first_tok = expanded.split()[0] if expanded.split() else ""

        if ku.endswith(("_BIN", "_EXEC", "_EXE", "_CMD", "_TOOL")) or "/bin/" in first_tok:
            base = Path(first_tok).name
            if base and re.match(r"^[A-Za-z0-9_.-]+$", base):
                bin_aliases[k] = base
        elif first_tok.endswith((".py", ".R", ".pl", ".sh", ".awk")):
            base_s = Path(first_tok).name
            if base_s:
                bin_aliases[k] = f"scripts/{base_s}"
        elif (
            len(set(vals)) == 1
            and re.match(r"^[A-Za-z0-9_.-]{1,24}$", expanded)
            and ku not in ("SP", "DRY_RUN", "SMOKE_MODE")
        ):
            scalar_consts[k] = expanded
        elif "/" in expanded or "." in expanded or "<样本>" in expanded:
            cleaned = clean_sample_placeholder(expanded)
            leaf = Path(cleaned.replace("\\", "/")).name
            if leaf and len(leaf) <= 72:
                path_vars[k] = leaf

    return bin_aliases, scalar_consts, path_vars, local_fns


def _extract_shell_statements_with_arrays(lines: list[str]) -> list[tuple[str, str]]:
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

        m_arr_exec = re.match(r'^"?\$\{([A-Z][A-Z0-9_]{1,40})\[@\]\}"?(.*)$', full)
        if m_arr_exec and m_arr_exec.group(1) in array_defs:
            expanded = " ".join(array_defs[m_arr_exec.group(1)]) + (" " + m_arr_exec.group(2).strip() if m_arr_exec.group(2).strip() else "")
            stmts.append((expanded.strip(), last_step_comment))
        else:
            stmts.append((full, last_step_comment))

    if cont_buf:
        stmts.append((cont_buf.strip(), last_step_comment))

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
    for ck, cv in sorted(scalar_consts.items(), key=lambda kv: len(kv[0]), reverse=True):
        out = re.sub(rf'"?\$\{{{re.escape(ck)}\}}"?|"?\${re.escape(ck)}\b"?', cv, out)
    if _VERKKO_MICRO_RUN_RE.search(out):
        out = _VERKKO_MICRO_RUN_RE.sub("", out)
    # 仅剥离指向 log/err 或 /dev/null 的日志重定向，保留真正的数据输出重定向 `> "$BLAST_EGFP_TMP"`
    out = re.sub(r"\s+(?:2>|&>)+\s*\"?[^\s\"]+\"?(?:\s+2>&1)?", "", out)
    out = re.sub(r"\s+1?>\s*\"?\$?[A-Za-z0-9_{}/.-]*(?:log|err|/dev/null)[A-Za-z0-9_{}/.-]*\"?(?:\s+2>&1)?", "", out, flags=re.I)
    out = re.sub(r"\s{2,}", " ", out).strip()
    return out


def _resolve_var_token(raw: str, path_vars: dict[str, str]) -> str:
    s = raw.strip().strip("\"'")
    m = re.match(r"^\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?(\.[A-Za-z0-9_.-]+)?$", s)
    if m and m.group(1) in path_vars:
        return clean_sample_placeholder(path_vars[m.group(1)])
    for vk, vv in sorted(path_vars.items(), key=lambda kv: len(kv[0]), reverse=True):
        s = re.sub(rf"\$\{{{re.escape(vk)}\}}|\${re.escape(vk)}\b", vv, s)
    return clean_sample_placeholder(s)


def _describe_core_tool_command(
    pretty_cmd: str,
    step_comment: str,
    path_vars: dict[str, str],
    spec_text: str,
    *,
    upstream_pipe_inputs: list[str] | None = None,
    downstream_pipe_outputs: list[str] | None = None,
) -> dict[str, Any]:
    # 先抽离 `<(...)` 进程替换输入与 `> target` 标准输出重定向
    proc_sub_ins: list[str] = list(upstream_pipe_inputs or [])
    redir_outs: list[str] = list(downstream_pipe_outputs or [])

    for m_ps in re.finditer(r"<\(([^)]+)\)", pretty_cmd):
        for pt in m_ps.group(1).split():
            if pt.startswith("-") or pt.lower() in ("igzip", "gzip", "pigz", "zcat", "cat"):
                continue
            proc_sub_ins.append(_resolve_var_token(pt, path_vars))

    cmd_no_ps = re.sub(r"<\([^)]+\)", "", pretty_cmd)
    cmd_no_ps = re.sub(r"<<<\s*(?:\"[^\"]*\"|'[^']*'|\S+)", "", cmd_no_ps)
    raw_tokens = cmd_no_ps.split()
    tokens: list[str] = []
    idx_r = 0
    while idx_r < len(raw_tokens):
        tk = raw_tokens[idx_r]
        if tk in (">", "1>", ">>") and idx_r + 1 < len(raw_tokens):
            redir_outs.append(_resolve_var_token(raw_tokens[idx_r + 1], path_vars))
            idx_r += 2
            continue
        if tk.startswith(">") and len(tk) > 1:
            redir_outs.append(_resolve_var_token(tk.lstrip(">"), path_vars))
            idx_r += 1
            continue
        if tk == "<" and idx_r + 1 < len(raw_tokens):
            proc_sub_ins.append(_resolve_var_token(raw_tokens[idx_r + 1], path_vars))
            idx_r += 2
            continue
        tokens.append(tk)
        idx_r += 1

    tool = Path(tokens[0].strip("\"'")).name if tokens else "tool"
    tool_low = tool.lower()

    raw_ins: list[str] = list(proc_sub_ins)
    raw_outs: list[str] = list(redir_outs)
    explicit_ins: list[str] = []
    explicit_outs: list[str] = []
    params: list[str] = []

    i = 1
    while i < len(tokens):
        t = tokens[i]
        nxt = tokens[i + 1] if i + 1 < len(tokens) else ""
        res_t = _resolve_var_token(t, path_vars)
        res_nxt = _resolve_var_token(nxt, path_vars) if nxt else ""

        if tool_low == "verkko":
            if t == "--hifi" and nxt:
                explicit_ins.append(f"高精度 HiFi 读段 ({res_nxt})")
                i += 2
                continue
            if t == "--nano" and nxt:
                explicit_ins.append(f">=10 kb 超长 ONT UL 读段 ({res_nxt})")
                i += 2
                continue
            if t in ("--hic1", "--hic2") and nxt:
                explicit_ins.append(f"Hi-C 互作测序读段 ({res_nxt})")
                i += 2
                continue
            if t == "-d" and nxt:
                explicit_outs.append(f"T2T 组装结果目录 {res_nxt}（产出最终序列 assembly.fasta、组装图 .gfa 与 scfmap）")
                i += 2
                continue
        elif tool_low == "hifiasm":
            if t == "-o" and nxt:
                stem = res_nxt.replace(".hifiasm", "")
                explicit_outs.append(f"单倍型主组装图与序列（{res_nxt}.bp.p_ctg.gfa，转换产出 {stem}.bp.p_ctg.fa）")
                i += 2
                continue
            if t == "--ul" and nxt:
                raw_ins.append(res_nxt)
                i += 2
                continue
            if t in ("--h1", "--h2") and nxt:
                explicit_ins.append(f"Hi-C 双端读段 ({res_nxt})")
                i += 2
                continue
            if not t.startswith("-"):
                raw_ins.append(res_t)
                i += 1
                continue
        elif tool_low in ("blastn", "blastp", "blastx", "tblastn"):
            if t == "-query" and nxt:
                cat, desc = summarize_artifact_token(res_nxt, role="input")
                explicit_ins.append(desc if cat else f"查询序列 ({res_nxt})")
                i += 2
                continue
            if t in ("-subject", "-db") and nxt:
                cat, desc = summarize_artifact_token(res_nxt, role="input")
                explicit_ins.append(f"待检目标组装序列 ({res_nxt})" if "ctg" in res_nxt or "asm" in res_nxt.lower() else (desc if cat else f"目标比对序列库 ({res_nxt})"))
                i += 2
                continue
            if t == "-out" and nxt:
                raw_outs.append(res_nxt)
                i += 2
                continue
            if t == "-outfmt" and nxt:
                params.append("-outfmt 6 (标准 10 列制表符)" if ("6" in res_nxt or "OUTFMT" in nxt.upper()) else f"-outfmt {res_nxt}")
                i += 2
                continue
        elif tool_low == "meryl":
            if t in ("count", "difference", "union-sum", "intersect", "statistics", "histogram"):
                if f"子命令 {t}" not in params:
                    params.append(f"子命令 {t}")
                if t == "statistics" and not redir_outs:
                    explicit_outs.append("k-mer 总频数、唯一数与基因组频数分布统计")
                elif t == "histogram" and not redir_outs:
                    explicit_outs.append("k-mer 频数直方图统计表")
                i += 1
                continue
            if t == "output" and nxt:
                if "diff" in res_nxt.lower() or "err" in res_nxt.lower():
                    explicit_outs.append(f"组装独有错误 k-mer 差集数据库 ({res_nxt})")
                else:
                    explicit_outs.append(f"meryl k-mer 频数数据库 ({res_nxt})")
                i += 2
                continue
            if t.startswith(("k=", "threads=", "memory=")):
                params.append(t)
                i += 1
                continue
            if not t.startswith("-"):
                raw_ins.append(res_t)
                i += 1
                continue
        elif tool_low == "yak":
            if t in ("count", "qv", "trioeval"):
                params.append(f"子命令 {t}")
                if t == "qv" and not redir_outs:
                    explicit_outs.append("短读长 k-mer 独立组装质量值（QV）评估表")
                i += 1
                continue
            if t == "-o" and nxt:
                explicit_outs.append(f"yak 短读长 k-mer 哈希索引库 ({res_nxt})")
                i += 2
                continue
            if not t.startswith("-") and i > 1 and tokens[i - 1] not in ("-b", "-t", "-K", "-l"):
                raw_ins.append(res_t)
                i += 1
                continue
        elif tool_low == "seqtk":
            if t == "seq":
                params.append("子命令 seq")
                i += 1
                continue
            if t == "-L" and nxt:
                params.append(f"-L {res_nxt} (保留长度 >= {res_nxt} bp)")
                i += 2
                continue
            if not t.startswith("-") and t != "-":
                raw_ins.append(res_t)
                i += 1
                continue
        elif tool_low == "hyphy":
            t_unq = t.strip("\"'")
            if t_unq.upper().startswith(("CPU=", "ENV=")):
                i += 1
                continue
            if not t.startswith("-") and not any(p.startswith("模型 ") for p in params) and re.match(r"^[a-zA-Z][a-zA-Z0-9_-]*$", t_unq):
                params.append(f"模型 {t_unq}")
                i += 1
                continue
            if t == "--alignment" and nxt:
                raw_ins.append(res_nxt)
                i += 2
                continue
            if t == "--tree" and nxt:
                raw_ins.append(res_nxt)
                i += 2
                continue
            if t == "--output" and nxt:
                explicit_outs.append(f"HyPhy 选择压力/重组模型拟合 JSON 结果 ({res_nxt})")
                i += 2
                continue
        elif tool_low in ("iqtree", "iqtree2", "iqtree3"):
            if t == "-s" and nxt:
                raw_ins.append(res_nxt)
                i += 2
                continue
            if t in ("-te", "-t", "-g") and nxt:
                raw_ins.append(res_nxt)
                params.append(f"{t} (约束/固定拓扑树)")
                i += 2
                continue
            if t in ("-pre", "--prefix") and nxt:
                has_asr = "--ancestral" in tokens or "-asr" in tokens
                pfx_disp = "<输出前缀>" if res_nxt.startswith("$") else res_nxt
                explicit_outs.append(
                    f"边缘祖先状态后验概率表与演化树 ({pfx_disp}.state / .treefile)"
                    if has_asr
                    else f"最大似然系统发育树与模型参数文件 ({pfx_disp}.treefile / .iqtree)"
                )
                i += 2
                continue
        elif tool_low == "codeml":
            if not t.startswith("-"):
                explicit_ins.append(f"PAML 控制配置（{res_t}，绑定密码子比对 MSA 与系统发育树）")
                explicit_outs.append("密码子模型似然值（lnL）、支系/位点 ω（dN/dS）参数与边缘祖先重构结果（mlc / rst）")
                i += 1
                continue
        elif tool_low == "macse":
            if t == "-prog" and nxt:
                params.append(f"-prog {res_nxt}")
                i += 2
                continue
            if t in ("-seq", "-seq_lr") and nxt:
                raw_ins.append(res_nxt)
                i += 2
                continue
            if t in ("-out_NT", "-out_AA") and nxt:
                lbl = "密码子对齐核酸序列" if t == "-out_NT" else "翻译氨基酸对齐序列"
                explicit_outs.append(f"{lbl} ({res_nxt})")
                i += 2
                continue

        # 通用标志位识别
        if t in ("-o", "--out", "--output", "-out", "--outdir", "-O", "--prefix", "-pre") and nxt:
            raw_outs.append(res_nxt)
            i += 2
            continue
        if t in ("-i", "--in", "--input", "-query", "-subject", "-db", "-b", "--bam", "-s", "-1", "-2", "-r", "-a") and nxt:
            raw_ins.append(res_nxt)
            i += 2
            continue
        if t.startswith("-"):
            if nxt and not nxt.startswith("-"):
                params.append(f"{t} {res_nxt}")
                i += 2
            else:
                params.append(t)
                i += 1
            continue
        if any(ext in res_t.lower() for ext in (".fa", ".fq", ".fastq", ".bam", ".vcf", ".tsv", ".meryl", ".yak", ".nwk", ".tree", ".aln", ".phy")):
            raw_ins.append(res_t)
        i += 1

    # 汇总输入与输出为清晰人话描述
    in_parts = list(dict.fromkeys(explicit_ins))
    sum_in = summarize_artifact_list(raw_ins, role="input", max_items=4)
    if sum_in:
        for seg in sum_in.split("；"):
            if seg and seg not in in_parts:
                in_parts.append(seg)

    out_parts = list(dict.fromkeys(explicit_outs))
    # 针对特殊工具重定向输出的精确语义强化
    if tool_low in ("blastn", "blastp", "blastx", "tblastn") and redir_outs and not out_parts:
        r0 = Path(redir_outs[0]).name
        out_parts.append(f"BLAST 同源比对命中明细表（{r0}，记录命中序列、起止区间、长度、一致性与 E 值）")
    elif tool_low == "meryl" and redir_outs and not out_parts:
        r0 = Path(redir_outs[0]).name
        sub_m = "直方图分布表" if "histogram" in tokens else "k-mer 总量与唯一数统计表"
        out_parts.append(f"{sub_m} ({r0})")
    elif tool_low == "yak" and redir_outs and not out_parts:
        r0 = Path(redir_outs[0]).name
        out_parts.append(f"短读长 k-mer 独立组装质量值（QV）与错误率结果 ({r0})")
    else:
        sum_out = summarize_artifact_list(raw_outs, role="output", max_items=4)
        if sum_out:
            for seg in sum_out.split("；"):
                if seg and seg not in out_parts:
                    out_parts.append(seg)

    if not in_parts:
        in_parts.append(f"{tool} 指定的上游序列/比对数据" if tool_low != "geneconv" else "同源密码子/核酸多序列比对文件")
    if not out_parts:
        out_parts.append(
            "同源片段基因转换显著区间与置换检验结果文件"
            if tool_low == "geneconv"
            else f"{tool} 生成的比对/模型统计结果文件"
        )

    base_purpose = _TOOL_PURPOSE_KB.get(tool_low) or ""
    if tool_low == "meryl":
        if "difference" in tokens:
            base_purpose = "计算待评组装与高准度读段 k-mer 库的差集，提取组装独有错误 k-mer 用于核算 Merqury QV"
        elif "count" in tokens:
            base_purpose = "统计测序读段或组装序列的 k=31 频数分布并构建 meryl 基准数据库"
        elif "statistics" in tokens or "histogram" in tokens:
            base_purpose = "提取 meryl 数据库的 k-mer 总频数、唯一数及拷贝数分布用于校验建库完整性与计算 QV"
    elif tool_low == "yak":
        if "count" in tokens:
            base_purpose = "基于短读长 NGS 测序读段构建 yak k-mer 哈希索引库"
        elif "qv" in tokens:
            base_purpose = "利用独立 NGS 短读长 yak 索引评估基因组组装碱基质量值（QV）"
    if not base_purpose and step_comment and has_chinese(step_comment):
        base_purpose = re.sub(r"^Step\s*\d+\s*[:：-]?\s*", "", step_comment, flags=re.I)
    if not base_purpose:
        for ln in spec_text.splitlines():
            if tool_low in ln.lower() and has_chinese(ln) and len(ln.strip()) >= 12:
                base_purpose = re.sub(r"^[-*#\d.)\s]+", "", ln.strip()).replace("**", "")[:90]
                break
    if not base_purpose:
        base_purpose = f"调用 {tool} 执行核心生信序列分析"

    return {
        "tool": tool,
        "purpose": base_purpose,
        "inputs": "；".join(in_parts),
        "outputs": "；".join(out_parts),
        "key_params": params[:10],
        "command": pretty_cmd,
    }


def extract_core_tool_commands(
    scripts_dir: Path,
    spec_text: str = "",
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """
    提取真正的核心外部生信软件命令（排除套壳、OS 杂项命令与脚本内自定义 shell 函数），
    同时累积每个自写脚本在 `run.sh` 中的全部调用实参供自写脚本语义归纳使用。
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
    all_local_fns: set[str] = set()

    for sh_p in ordered_sh:
        raw_lines = read_text_utf8(sh_p, lossy=True).splitlines()
        b_alias, scalars, p_vars, local_fns = _collect_shell_env_info(raw_lines)
        all_bin_aliases.update(b_alias)
        all_scalars.update(scalars)
        all_path_vars.update(p_vars)
        all_local_fns.update(fn.lower() for fn in local_fns)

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
            if not s or s.startswith(("#", "((")) or s.endswith("() {") or _SHELL_FN_DEF_RE.match(s):
                continue
            if any(s.startswith(pfx) for pfx in _SHELL_GLUE_PREFIXES):
                continue
            if s.startswith(("command -v ", "which ", "grep ", "awk ", "sed ", "cut ", "sort ", "find ", "wc ", "nproc", "free ")):
                continue
            if _WRAPPER_RUN_RE.match(s) or re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", s):
                continue

            pretty_full = _clean_command_tokens(s, b_alias, scalars)
            pretty_full = re.sub(r"\s*&\s*$", "", pretty_full).strip()
            if not pretty_full or any(pretty_full.startswith(pfx) for pfx in _SHELL_GLUE_PREFIXES):
                continue

            # 若包含管道（如 igzip -dc UL | seqtk seq -L 10000 - | pigz > OUT），提取其中的核心生信组件及其上下游文件
            pipe_segments = [seg.strip() for seg in pretty_full.split("|") if seg.strip()] if "|" in pretty_full else [pretty_full]
            pipe_up_ins: list[str] = []
            pipe_down_outs: list[str] = []
            if len(pipe_segments) > 1:
                for pseg in pipe_segments:
                    ptoks = pseg.split()
                    if not ptoks:
                        continue
                    phead = Path(ptoks[0].strip("\"'")).name.lower()
                    if phead in ("igzip", "gzip", "zcat", "cat"):
                        for ptk in ptoks[1:]:
                            if not ptk.startswith("-"):
                                pipe_up_ins.append(_resolve_var_token(ptk, all_path_vars))
                    if ">" in pseg:
                        for idx_p, ptk in enumerate(ptoks):
                            if ptk in (">", "1>") and idx_p + 1 < len(ptoks):
                                pipe_down_outs.append(_resolve_var_token(ptoks[idx_p + 1], all_path_vars))

            for seg_cmd in pipe_segments:
                toks = seg_cmd.split()
                if len(toks) < 2:
                    continue
                head = Path(toks[0].strip("\"'")).name.lower()
                if not re.match(r"^[a-z][a-z0-9_.-]{1,32}$", head):
                    continue
                if head in all_local_fns:
                    continue
                if head in ("python", "python3") and len(toks) >= 2 and toks[1] == "-c":
                    continue
                if len(toks) == 2 and toks[1] in ("--version", "-v", "-V", "--help", "-h", "version"):
                    continue

                # 累积自写脚本的每一次调用上下文（不再用最后一次 merge_all 覆盖前面的关键步骤）
                matched_custom = next((cn for cn in custom_names if cn in seg_cmd), None)
                if matched_custom and (head in _INTERPRETERS or f"scripts/{matched_custom}" in seg_cmd or matched_custom in toks[0]):
                    call_args: list[str] = []
                    after_script = False
                    for tk in toks:
                        if tk in (">", "1>", "2>", "&>"):
                            break
                        if matched_custom in tk:
                            after_script = True
                            continue
                        if after_script:
                            call_args.append(tk.strip("\"'"))
                    entry = script_call_ctx.setdefault(
                        matched_custom,
                        {
                            "all_calls": [],
                            "step_comments": [],
                            "path_vars": {},
                            "scalars": {},
                        },
                    )
                    entry["all_calls"].append(call_args)
                    if step_comment and step_comment not in entry["step_comments"]:
                        entry["step_comments"].append(step_comment)
                    entry["path_vars"].update(all_path_vars)
                    entry["scalars"].update(all_scalars)
                    continue

                if head in _NON_BIO_OS_TOOLS or head in _INTERPRETERS:
                    continue

                sub_sig = toks[1] if len(toks) > 1 and not toks[1].startswith(("-", "$", "\"", "/")) else ""
                dedup_sig = f"{head}::{sub_sig}"
                same_tool_cnt = sum(1 for x in core_items if x.get("_sig") == dedup_sig)
                disp_cmd = pretty_full if len(pipe_segments) > 1 and len(pretty_full) <= 220 else seg_cmd
                if disp_cmd not in seen_cmd_str and same_tool_cnt < 1:
                    seen_cmd_str.add(disp_cmd)
                    desc = _describe_core_tool_command(
                        seg_cmd,
                        step_comment,
                        all_path_vars,
                        spec_text,
                        upstream_pipe_inputs=pipe_up_ins if len(pipe_segments) > 1 else None,
                        downstream_pipe_outputs=pipe_down_outs if len(pipe_segments) > 1 else None,
                    )
                    desc["command"] = disp_cmd
                    desc["_sig"] = dedup_sig
                    core_items.append(desc)

    cmd_f = scripts_dir / "commands.txt"
    if not core_items and cmd_f.is_file():
        for raw in read_text_utf8(cmd_f, lossy=True).splitlines():
            s = raw.strip()
            if not s or s.startswith("#") or _WRAPPER_RUN_RE.match(s):
                continue
            if any(cn in s for cn in custom_names):
                continue
            pretty = _clean_command_tokens(s, all_bin_aliases, all_scalars)
            if pretty and pretty not in seen_cmd_str:
                seen_cmd_str.add(pretty)
                core_items.append(_describe_core_tool_command(pretty, "", all_path_vars, spec_text))

    for it in core_items:
        it.pop("_sig", None)
    return core_items[:8], script_call_ctx


def _synthesize_r_or_other_semantics(fp: Path, txt: str, spec_text: str) -> dict[str, str]:
    lines = txt.splitlines()
    comments_cn: list[str] = []
    for ln in lines[:45]:
        s = ln.strip()
        if s.startswith("#") and not s.startswith("#!"):
            c = s.lstrip("#- ").strip()
            if len(c) >= 6 and has_chinese(c):
                comments_cn.append(c)
    files = list(dict.fromkeys(re.findall(r"['\"]([A-Za-z0-9_{}./-]+\.(?:tsv|csv|rds|json|pdf|png|bed|vcf|md))['\"]", txt)))
    ins = [f for f in files if any(k in f.lower() for k in ("in", "raw", "count", "meta", "matrix", "manifest"))]
    outs = [f for f in files if f not in ins]
    pkgs = list(dict.fromkeys(re.findall(r"(?:library|require)\(\s*['\"]?([A-Za-z0-9_.]+)['\"]?\s*\)", txt)))
    purpose = comments_cn[0][:160] if comments_cn else ""
    if not purpose and spec_text:
        for ln in spec_text.splitlines():
            if fp.stem.lower() in ln.lower() and has_chinese(ln):
                purpose = re.sub(r"^[-*#\d.)\s`]+", "", ln.strip()).replace("**", "")[:140]
                break
    if not purpose:
        purpose = f"运行 {fp.name} 执行统计建模、效应量估计与多重检验校正"
    method = "；".join(comments_cn[1:4]) if len(comments_cn) > 1 else (
        f"调用 R 包 {', '.join(pkgs[:6])} 执行统计检验、效应量估计与多重检验校正" if pkgs else "执行数据过滤、分组统计与确定性排序输出"
    )
    return {
        "purpose": purpose,
        "inputs": summarize_artifact_list(ins, role="input") or "上游基因/转录本表达计数矩阵与样本分组元数据表",
        "outputs": summarize_artifact_list(outs, role="output") or "差异统计检验、效应量与 FDR 校正结果表（*.tsv）",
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
            synthesize_python_script_semantics(fp, txt, script_call_ctx.get(fp.name) or {}, spec_text)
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
    """构建带内存缓存与跨进程持久化缓存的「代码查看」结构化摘要（毫秒级命中，文件或摘要算法升级自动刷新）。"""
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

    cache_key = (CODE_VIEW_SCHEMA_VER, str(td), cur_sha, f"{wt_mtime:.3f}", f"{spec_mtime:.3f}", approved_sha, f"{confirmed_sha}:{phase}")
    cached = _CODE_VIEW_CACHE.get(cache_key)
    if cached is not None:
        return cached

    disk_key = f"{CODE_VIEW_SCHEMA_VER}:{td}:{cur_sha}:{wt_mtime:.3f}:{spec_mtime:.3f}:{approved_sha}:{confirmed_sha}:{phase}"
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
