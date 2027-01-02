"""生信核心命令与自写脚本的「目的 / 输入 / 输出 / 方法」人类可读语义归纳器（杜绝套话与裸变量堆砌）。"""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Any

_CN_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")
_SAMPLE_PREFIX_RE = re.compile(r"\b(?:mPG|hPG|hAG|mAG)(?:-haESCs)?(?=[._-])")
_KNOWN_FILE_EXT_RE = re.compile(
    r"\.(?:tsv|csv|txt|md|json|fa|fasta|fna|faa|fq|fastq|gz|bam|cram|vcf|bcf|bed|gtf|gff|gff3|meryl|yak|gfa|paf|nwk|tree|treefile|iqtree|state|ctl|rds|pdf|png|html)$",
    re.I,
)
_SCRATCH_TMP_RE = re.compile(r"(?:pre_stats|post_stats|\.selftest|tmp_)", re.I)


def has_chinese(text: str) -> bool:
    return bool(_CN_CHAR_RE.search(text or ""))


def clean_sample_placeholder(raw: str) -> str:
    s = (raw or "").strip().strip("\"'`")
    s = re.sub(r"^\$\{([A-Za-z0-9_]+):-([^}]+)\}$", r"\2", s)
    s = re.sub(r"\$\{[A-Za-z0-9_]+(?:%%|##|%|#)[^}]*\}", "<目标>", s)
    if "${" not in s:
        s = s.rstrip("})];,")
    else:
        s = s.rstrip(")];,")
    s = s.replace("${SP}", "<样本>").replace("$SP", "<样本>")
    s = s.replace("${SPECIES}", "<样本>").replace("$SPECIES", "<样本>")
    s = s.replace("${SAMPLE}", "<样本>").replace("$SAMPLE", "<样本>")
    s = s.replace("{sp}", "<样本>").replace("{species}", "<样本>").replace("{sample}", "<样本>").replace("{sid}", "<样本>")
    s = _SAMPLE_PREFIX_RE.sub("<样本>", s)
    for tmp_suf in (".tmp", ".part", ".partial"):
        if s.endswith(tmp_suf) and len(s) > len(tmp_suf) + 2:
            s = s[: -len(tmp_suf)]
    return s


def summarize_artifact_token(raw: str, role: str = "input") -> tuple[str, str]:
    """
    将单个路径、变量名或文件模式归纳为 `(category_key, 人类可读描述)`。
    返回空 category_key 表示该 token 属于目录占位符/工具路径/临时碎片/锁文件等噪音，应跳过。
    """
    raw_str = (raw or "").strip().strip("\"'`")
    if not raw_str:
        return ("", "")
    if _SCRATCH_TMP_RE.search(raw_str):
        return ("", "")

    cleaned = clean_sample_placeholder(raw_str)
    if not cleaned or cleaned in ("-", "/dev/null", "/dev/stdin", "/dev/stdout", "<样本>"):
        return ("", "")

    up = cleaned.upper().strip("${}")
    if up in (
        "OUT_DIR", "OUTDIR", "OUT_ALIGN", "WORK_DIR", "WORKDIR", "TMP_DIR", "TMPDIR", "LOG_DIR",
        "SCRIPT_DIR", "ROOT", "QC_DIR", "QC_ROOT", "ASM_DIR", "UL_DIR", "ENV_DIR",
        "TMP_MERYL_DIR", "ENV_SCAN_ROOT", "DATA_ROOT",
    ):
        return ("", "")
    if any(up.endswith(suf) for suf in ("_BIN", "_EXE", "_EXEC", "_TOOL", "_THREADS", "_CPUS", "_MEM", "_SEC")):
        return ("", "")

    # 对常见语义变量名（当在子脚本中形如 $ABS_ALN / $TREE_FILE 未绑定具体文件名时）直接归纳为生物学含义
    if re.match(r"^\$?\{?[A-Z][A-Z0-9_]*\}?$", cleaned):
        if any(k in up for k in ("ALN", "MSA", "ALIGNMENT")):
            return ("msa_fa", "同源密码子/蛋白多序列比对文件 (MSA)")
        if "TREE" in up:
            return ("phylo_tree", "系统发育树文件")
        if any(k in up for k in ("REF_FA", "REF5_FA", "RCRS_FA", "SHIFTED_FA")):
            return ("ref_genome", "参考基因组序列（核基因组 / 线粒体 / 竞争比对参考库）")
        if "MANIFEST" in up:
            return ("manifest_tsv", "样本与测序文库元数据清单表 (manifest.tsv)")
        if "BAM" in up:
            return ("bam_align", "读段基因组比对文件 (BAM)")
        if "VCF" in up:
            return ("vcf_var", "变异位点检出文件 (VCF)")
        if "PLASMID" in up or "EGFP" in up or "MRFP" in up:
            return ("plasmid_fa", "外源转基因/载体质粒序列 (PB-eGFP / PB-mRFP)")
        if "HIFI" in up and "FQ" in up:
            return ("hifi_fq", "高精度 PacBio HiFi 测序读段")
        if "UL" in up and "FQ" in up:
            return ("ul_raw_fq", "超长 ONT UL 测序读段")

    leaf = Path(cleaned.replace("\\", "/")).name if ("/" in cleaned or "\\" in cleaned) else cleaned
    low = leaf.lower()
    full_low = cleaned.lower()

    if leaf.startswith(".") or low.endswith((".done", ".lock", ".log", ".err", ".pid", ".sh", ".py")) or low in ("done", "lock"):
        return ("", "")

    # 1. 测序读段 (UL / HiFi / NGS / ONT / RNA-seq)
    if "ul_ge10k" in low or ("ul" in low and ("ge10k" in low or "filter" in low) and ("fq" in low or "fastq" in low)):
        return ("ul_filtered_fq", f">=10 kb 超长 ONT UL 读段 ({leaf})")
    if ("ul" in low or "nano" in low) and any(x in low for x in ("fq", "fastq", "nomef")):
        tag = "去饲养层超长 ONT UL 读段" if "nomef" in low else "超长 ONT UL 读段"
        return ("ul_raw_fq", f"{tag} ({leaf})")
    if "hifi" in full_low and "corrected" in low:
        return ("hifi_corr", f"纠错后高精度 HiFi 读段 ({leaf})")
    if ("hifi" in full_low or "filt.nomef" in low) and any(x in low for x in ("fq", "fastq", "fa", "fasta")):
        tag = "去饲养层高精度 HiFi 读段" if "nomef" in low else "PacBio HiFi 高精度读段"
        return ("hifi_fq", f"{tag} ({leaf})")
    if any(x in low for x in ("_r1.", "_r2.", "_1.fq", "_2.fq", "ngs1_r1", "ngs1_r2")) or up in ("FQ1", "FQ2", "NGS1_R1", "NGS1_R2"):
        return ("ngs_pe_fq", "双端短读长 NGS 质控读段 (R1/R2 FASTQ)")
    if "subsample" in low and low.endswith(".tsv"):
        return ("subsample_stats", f"读段等步长抽样统计表 ({leaf})")
    if any(low.endswith(ext) for ext in (".fastq.gz", ".fq.gz", ".fastq", ".fq")):
        return ("generic_fq", f"测序读段 FASTQ ({leaf})")

    # 2. 基因组组装与参考序列
    if "old_hifiasm" in full_low or ("04.assembly" in full_low and "hifiasm" in full_low):
        return ("old_asm_compare", "历史版本组装序列（旧版 hifiasm / verkko 基线，用于回退直比）")
    if "old_verkko" in full_low or ("04.assembly" in full_low and "verkko" in full_low):
        return ("old_asm_compare", "历史版本组装序列（旧版 hifiasm / verkko 基线，用于回退直比）")
    if low.endswith(".bp.p_ctg.fa") or low.endswith(".p_ctg.fa") or low.endswith(".bp.p_ctg.gfa"):
        return ("hifiasm_ctg", f"hifiasm 主组装序列 ({leaf})")
    if low == "assembly.fasta" or "verkko" in full_low and low.endswith(".fasta"):
        return ("verkko_asm", "Verkko 基因组组装序列 (assembly.fasta)")
    if "chrm" in low and low.endswith((".fa", ".fasta")):
        return ("chrm_fa", f"线粒体 chrM 一致性/比对序列 ({leaf})")
    if any(k in low for k in ("pb-egfp", "pb_egfp", "pbmrfp", "pb-mrfp", "pb mrfp", "plasmid")):
        return ("plasmid_fa", "外源转基因/载体质粒序列 (PB-eGFP / PB-mRFP)")
    if any(k in up for k in ("REF_FA", "REF5_FA", "RCRS_FA", "SHIFTED_FA")) or any(k in low for k in ("grch38", "grcm39", "rcrs")):
        return ("ref_genome", "参考基因组序列（核基因组 / 线粒体 / 竞争比对参考库）")

    # 3. k-mer 数据库与比对/变异文件
    if ".meryl" in low or "meryl" in up:
        if "diff" in low or "err" in low:
            return ("meryl_diff_db", "组装独有错误 k-mer 差集库 (*.meryl)")
        return ("meryl_db", "meryl k=31 频数数据库（HiFi / NGS 基准库）")
    if low.endswith(".yak") or "yak_db" in low or up.endswith("YAK_DB"):
        return ("yak_db", "yak 短读长 k-mer 哈希索引库 (*.yak)")
    if up in ("BAM_DIR", "ANOM_BAM") or low.endswith((".bam", ".cram")):
        return ("bam_align", "读段基因组比对文件 (BAM)")
    if up in ("VCF_DIR", "VCF_CHUNK_DIR") or low.endswith((".vcf", ".vcf.gz", ".bcf")):
        return ("vcf_var", "变异位点检出文件 (VCF)")
    if "manifest" in low or up == "MANIFEST_TSV":
        return ("manifest_tsv", "样本与测序文库元数据清单表 (manifest.tsv)")

    # 4. 演化与转录组专用文件
    if any(k in low for k in ("macse", "mafft", "msa", "codon", "_nt.fa", "_aa.fa", ".pep.fa")):
        if "asr" in low:
            return ("asr_seq_fa", f"重构祖先节点蛋白/核酸序列 ({leaf})")
        return ("msa_fa", f"同源密码子/蛋白多序列比对 ({leaf})")
    if low.endswith((".treefile", ".nwk", ".newick", ".tree")) or "tree" in up:
        return ("phylo_tree", f"系统发育树文件 ({leaf})")
    if low.endswith(".ctl"):
        return ("codeml_ctl", f"PAML codeml 模型控制文件 ({leaf})")
    if low.endswith(".gtf") or low.endswith(".gff3") or low.endswith(".gff"):
        return ("gene_annot", f"基因结构注释文件 ({leaf})")

    # 5. 结构化统计产出表与报告（按语义合并单样本与汇总表，避免罗列重复文件名）
    if "env_and_dbs" in low:
        return ("env_scan_tsv", f"节点硬件资源与数据库路径探测表 ({leaf})")
    if "ul_filter_stats" in low:
        return ("ul_stats_tsv", f"UL 读长过滤前后读段数、碱基量与 N50 统计表 ({leaf})")
    if "qv_db_paths" in low:
        return ("qv_db_paths", "")  # 内部路径传递小表，不在顶层产出喧宾夺主
    if "blast_" in low and low.endswith(".tsv"):
        return ("blast_raw_tsv", f"BLAST 同源比对命中明细表 ({leaf})")
    if "transgene_hits" in low:
        rep = "transgene_hits_all.tsv" if "all" in low else leaf
        return ("transgene_tsv", f"外源标记基因插入坐标与覆盖度汇总表 ({rep})")
    if any(k in low for k in ("asm_benchmark", "basic_qc", "qv_metrics", "qv_benchmark", "baseline_qv")):
        rep = "asm_benchmark_all.tsv" if "asm_benchmark" in low else leaf
        return ("asm_bench_tsv", f"组装连续性（总长/N50/auN）、端粒/T2T 与多源 k-mer QV 评估表 ({rep})")
    if low == "verification_pass.tsv" or "verify" in low and low.endswith(".tsv"):
        return ("verify_pass_tsv", "关键质控指标自动达标核验表 (verification_pass.tsv)")
    if ("_jobs.tsv" in low or "job_plan.tsv" in low):
        return ("jobs_plan_tsv", f"并行模型子任务调度清单 ({leaf})")
    if low.endswith(".state"):
        return ("iqtree_asr_state", f"IQ-TREE 边缘祖先节点位点后验概率表 ({leaf})")
    if "selection" in low and low.endswith(".tsv"):
        return ("selection_tsv", f"支系/位点选择压力检验与多重校正汇总表 ({leaf})")
    if "asr" in low and low.endswith(".tsv"):
        return ("asr_tsv", f"祖先节点边缘重构后验概率与关键位点汇总表 ({leaf})")
    if "loci_summary" in low:
        return ("loci_tsv", f"跨物种同源基因座质量与完整性汇总表 ({leaf})")
    if "depth" in low and low.endswith(".tsv"):
        return ("depth_tsv", f"全基因组与染色体测序深度统计表 ({leaf})")
    if "het_ab" in low or "kinship" in low:
        return ("het_kin_tsv", f"杂合度、等位基因平衡（AB）与亲缘系数统计表 ({leaf})")
    if "mixture_mle" in low:
        return ("mixture_tsv", f"二项/Beta-二项混合比例极大似然估计表 ({leaf})")
    if "funnel" in low:
        return ("funnel_tsv", f"锚点变异位点逐级质控过滤漏斗表 ({leaf})")
    if "alignment_species" in low:
        return ("align_sp_tsv", f"跨物种竞争比对读段归属闭合审计表 ({leaf})")
    if "sex_chromosome" in low:
        return ("sex_chr_tsv", f"性染色体剂量比与特异基因覆盖度统计表 ({leaf})")
    if "plasmid_quant" in low:
        return ("plasmid_q_tsv", f"外源质粒拷贝数与覆盖度定量表 ({leaf})")
    if low.endswith(".md") and any(k in low for k in ("report", "summary", "diagnostic", "forensic")):
        return ("stage_report_md", f"阶段综合定量评估报告 ({leaf})")
    if low.endswith(".json"):
        return ("json_res", f"模型拟合/检验结构化结果 ({leaf})")
    if low.endswith((".tsv", ".csv", ".txt")):
        # 若只是全大写变量名（如 OUT_TSV / STATS_TSV），转为人话
        if re.match(r"^[A-Z0-9_]+$", leaf):
            return (f"var_{low}", "统计结果表 (*.tsv)" if role == "output" else "上游统计汇总表 (*.tsv)")
        return (f"tbl_{low}", f"数据统计表 ({leaf})")
    if low.endswith((".fa", ".fasta", ".fna")):
        return (f"fa_{low}", f"核酸/蛋白序列 ({leaf})")

    # 跳过无法提供语义价值的裸大写变量、目录名（如 13.stage1A_hAG_forensics）或纯数字参数
    if re.match(r"^[A-Z0-9_]+$", leaf) or re.match(r"^\d+(\.\d+)?$", leaf):
        return ("", "")
    if _KNOWN_FILE_EXT_RE.search(leaf):
        return (f"misc_{low}", leaf)
    return ("", "")


def summarize_artifact_list(raw_items: list[str], *, role: str, max_items: int = 6) -> str:
    """去重并合并同类别单样本/汇总文件，优先保留覆盖面最广的汇总描述。"""
    by_cat: dict[str, str] = {}
    order: list[str] = []
    for raw in raw_items:
        cat, desc = summarize_artifact_token(raw, role=role)
        if not cat or not desc:
            continue
        if cat not in by_cat:
            by_cat[cat] = desc
            order.append(cat)
        elif ("_all." in desc or "汇总" in desc) and "_all." not in by_cat[cat]:
            by_cat[cat] = desc
    chosen = [by_cat[c] for c in order[:max_items]]
    return "；".join(chosen)


def synthesize_python_script_semantics(
    fp: Path,
    txt: str,
    call_ctx: dict[str, Any],
    spec_text: str,
) -> dict[str, str]:
    """针对自写 Python 脚本提取准确的中文「目的 / 输入 / 输出 / 过滤与统计方法」。"""
    name_low = fp.name.lower()
    stem_low = fp.stem.lower()
    path_vars: dict[str, str] = call_ctx.get("path_vars") or {}
    scalars: dict[str, str] = call_ctx.get("scalars") or {}
    all_calls: list[list[str]] = call_ctx.get("all_calls") or []
    if not all_calls and call_ctx.get("call_args"):
        all_calls = [call_ctx["call_args"]]
    step_comments: list[str] = call_ctx.get("step_comments") or (
        [call_ctx["step_comment"]] if call_ctx.get("step_comment") else []
    )

    mod_doc = ""
    fn_names: set[str] = set()
    fn_docs_cn: list[str] = []
    const_map: dict[str, str] = {}
    var_leaves: dict[str, list[str]] = {}
    all_file_literals: list[str] = []
    ast_reads: list[str] = []
    ast_writes: list[str] = []
    argparse_ins: list[str] = []
    argparse_outs: list[str] = []

    def _extract_str_leaves(node: ast.AST) -> list[str]:
        found: list[str] = []
        for sub in ast.walk(node):
            if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                v = sub.value.strip()
                if re.search(r"\.(?:tsv|csv|md|json|fa|fasta|fastq\.gz|fq\.gz|bam|vcf|vcf\.gz|meryl|yak|treefile|nwk|ctl)$", v, re.I):
                    found.append(v)
            elif isinstance(sub, ast.JoinedStr):
                parts = []
                for p in sub.values:
                    if isinstance(p, ast.Constant) and isinstance(p.value, str):
                        parts.append(p.value)
                    else:
                        parts.append("<样本>")
                joined = "".join(parts).strip()
                if re.search(r"\.(?:tsv|csv|md|json|fa|fasta|fastq\.gz|fq\.gz|bam|vcf|vcf\.gz|meryl|yak)$", joined, re.I):
                    found.append(joined)
        return found

    def _resolve_arg_leaves(arg_node: ast.AST) -> list[str]:
        direct = _extract_str_leaves(arg_node)
        if direct:
            return direct
        if isinstance(arg_node, ast.Name) and arg_node.id in var_leaves:
            return list(var_leaves[arg_node.id])
        return []

    try:
        tree = ast.parse(txt)
        mod_doc = (ast.get_docstring(tree) or "").strip()
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                sv = node.value.strip()
                if _KNOWN_FILE_EXT_RE.search(sv) and not sv.startswith("."):
                    all_file_literals.append(sv)
            elif isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                tname = node.targets[0].id
                if tname.isupper():
                    val_seg = ast.unparse(node.value).strip()
                    if len(val_seg) <= 90:
                        const_map[tname] = val_seg
                leaves = _extract_str_leaves(node.value)
                if leaves:
                    var_leaves.setdefault(tname, []).extend(leaves)
                    all_file_literals.extend(leaves)

        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef):
                fn_names.add(node.name)
                fdoc = (ast.get_docstring(node) or "").strip()
                if fdoc and has_chinese(fdoc) and not node.name.startswith("_") and len(fn_docs_cn) < 4:
                    fn_docs_cn.append(fdoc.splitlines()[0].strip())
            elif isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                tname = node.targets[0].id
                tlow = tname.lower()
                leaves = var_leaves.get(tname) or []
                if leaves:
                    if any(k in tlow for k in ("out", "report", "verify", "v_path", "bench", "tg_", "summary", "dest", "dst")):
                        ast_writes.extend(leaves)
                    elif any(k in tlow for k in ("in_", "_in", "raw", "ref", "fq", "fa", "bam", "vcf", "manifest", "src")):
                        ast_reads.extend(leaves)
            elif isinstance(node, ast.Call):
                func_s = ast.unparse(node.func).lower()
                if func_s.endswith("add_argument") and node.args:
                    flags = [a.value for a in node.args if isinstance(a, ast.Constant) and isinstance(a.value, str) and a.value.startswith("-")]
                    help_kw = next((kw.value.value for kw in node.keywords if kw.arg == "help" and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str)), "")
                    for fl in flags:
                        fl_low = fl.lstrip("-").lower()
                        label = help_kw.strip() if has_chinese(help_kw) else fl_low
                        if any(k in fl_low for k in ("out", "report", "prefix")):
                            argparse_outs.append(label)
                        elif any(k in fl_low for k in ("in", "fq", "fa", "bam", "vcf", "tsv", "manifest", "ref", "tree", "msa", "aln")):
                            argparse_ins.append(label)
                elif any(w in func_s for w in ("atomic_write", "write_tsv", "write_atomic", "write_text", "to_csv", "dump_tsv")):
                    if node.args:
                        ast_writes.extend(_resolve_arg_leaves(node.args[0]))
                    if func_s.endswith(".write_text") and isinstance(node.func, ast.Attribute):
                        ast_writes.extend(_resolve_arg_leaves(node.func.value))
                elif any(r in func_s for r in ("read_tsv", "read_csv", "gzip.open", "parse_fasta", "read_fasta")):
                    if node.args:
                        ast_reads.extend(_resolve_arg_leaves(node.args[0]))
                elif func_s == "open" and node.args:
                    mode = "r"
                    if len(node.args) >= 2 and isinstance(node.args[1], ast.Constant) and isinstance(node.args[1].value, str):
                        mode = node.args[1].value
                    for kw in node.keywords:
                        if kw.arg == "mode" and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
                            mode = kw.value.value
                    if "w" in mode or "a" in mode:
                        ast_writes.extend(_resolve_arg_leaves(node.args[0]))
                    else:
                        ast_reads.extend(_resolve_arg_leaves(node.args[0]))
    except Exception:
        pass

    # 从 run.sh 所有调用实参提取真实输入与输出（支持多子命令如 qc_helpers.py 及 key=value 参数）
    call_ins: list[str] = []
    call_outs: list[str] = []

    def _resolve_shell_tok(tok: str) -> str:
        t = tok.strip("\"'")
        if "=" in t and not t.startswith("-"):
            _, rhs = t.split("=", 1)
            t = rhs.strip("\"'")
        m_v = re.match(r"^\$\{?([A-Z][A-Z0-9_]+)\}?$", t)
        if m_v:
            vn = m_v.group(1)
            return path_vars.get(vn) or scalars.get(vn) or vn
        for vk, vv in sorted(path_vars.items(), key=lambda kv: len(kv[0]), reverse=True):
            t = re.sub(rf"\$\{{{re.escape(vk)}\}}|\${re.escape(vk)}\b", vv, t)
        return t

    for c_args in all_calls:
        # 1) 若使用 --flag value 传参，严格按 flag 名称区分输入与输出（避免 $OUT_DIR/xxx 被误判为输出）
        if any(a.startswith("--") for a in c_args):
            idx_a = 0
            while idx_a < len(c_args):
                ca = c_args[idx_a]
                nxt_a = c_args[idx_a + 1] if idx_a + 1 < len(c_args) else ""
                if ca.startswith("-"):
                    fl = ca.lstrip("-").lower()
                    if nxt_a and not nxt_a.startswith("-"):
                        res_v = _resolve_shell_tok(nxt_a)
                        if any(k in fl for k in ("out", "report", "prefix")):
                            call_outs.append(res_v)
                        elif not any(fl.endswith(s) for s in ("bin", "threads", "cpus", "mem", "jobs")):
                            call_ins.append(res_v)
                        idx_a += 2
                        continue
                idx_a += 1
            continue

        # 2) 位置参数与 key=value 子命令调用
        subcmd = c_args[0].lower() if c_args and re.match(r"^[a-z][a-z0-9_]+$", c_args[0]) else ""
        start_i = 1 if subcmd and subcmd not in ("mpg", "hpg") else 0
        resolved_seq: list[tuple[str, str, bool]] = []
        for raw_a in c_args[start_i:]:
            if raw_a in ("mPG", "hPG", "<样本>", "pre_filter", "post_filter"):
                continue
            is_kv = "=" in raw_a and not raw_a.startswith("-")
            rhs_raw = raw_a.split("=", 1)[-1].strip("\"'") if is_kv else raw_a.strip("\"'")
            # 仅提取末级变量名（不把路径前缀 $OUT_DIR 计入变量名）
            leaf_var = Path(rhs_raw.replace("\\", "/")).name.strip("${}")
            res_a = _resolve_shell_tok(raw_a)
            resolved_seq.append((leaf_var.upper(), res_a, is_kv))

        for pos_i, (vname, res_val, is_kv) in enumerate(resolved_seq):
            is_last = pos_i == len(resolved_seq) - 1
            if any(vname.endswith(s) for s in ("_BIN", "_EXE", "_THREADS", "_CPUS", "_MEM", "_SEC")):
                continue
            if is_kv:
                call_ins.append(res_val)
            elif any(vname.startswith(p) or vname.endswith(p) for p in ("OUT", "REPORT", "BENCH_TSV", "QV_TSV", "BASIC_QC_TSV", "TRANSGENE_TSV", "ENV_TSV", "UL_STATS", "UL_FILTERED")):
                call_outs.append(res_val)
            elif is_last and subcmd in ("fastq_stats", "combine_ul_stats", "compute_qv", "build_species_benchmark"):
                call_outs.append(res_val)
            else:
                call_ins.append(res_val)

    # 补充扫描模块常量中定义的输入/输出路径
    for cname, cval in const_map.items():
        clow = cname.lower()
        str_m = re.findall(r"['\"]([^'\"]+\.[A-Za-z0-9.]+)['\"]", cval)
        for sm in str_m:
            if any(k in clow for k in ("out", "report", "summary", "verify")):
                ast_writes.append(sm)
            elif any(k in clow for k in ("in", "ref", "plasmid", "raw", "fq", "fa", "bam", "vcf", "manifest")):
                ast_reads.append(sm)

    raw_out_candidates = [*call_outs, *ast_writes, *argparse_outs]
    if not raw_out_candidates:
        read_set = set(ast_reads)
        raw_out_candidates = [
            fl for fl in all_file_literals
            if fl not in read_set and any(k in fl.lower() for k in ("summary", "benchmark", "hits", "report", "pass", "stats", "asr", "selection", "result"))
        ]
    out_cats = {summarize_artifact_token(x, role="output")[0] for x in raw_out_candidates}
    out_cats.discard("")

    # 过滤掉本脚本自己先产出、随后在 merge 子命令中再读回的同类别中间表（保留真正的上游输入；若脚本本身就是纯汇总脚本则保留）
    raw_in_candidates = [*call_ins, *ast_reads, *argparse_ins]
    filtered_ins = [
        x for x in raw_in_candidates
        if summarize_artifact_token(x, role="input")[0] not in out_cats
    ]
    eff_ins = filtered_ins if filtered_ins else raw_in_candidates

    inputs_summary = summarize_artifact_list(eff_ins, role="input", max_items=6)
    outputs_summary = summarize_artifact_list(raw_out_candidates, role="output", max_items=6)

    # 针对无文件字面量的特定脚本类型（如并发调度器、共享工具库、汇总脚本）生成精准输入输出总结，彻底杜绝敷衍套话
    txt_low = txt.lower()
    if not inputs_summary:
        if "processpoolexecutor" in txt_low or "threadpoolexecutor" in txt_low and "tsv" in txt_low:
            inputs_summary = "待并发调度的子任务清单表（TSV，含任务编号、工作目录与执行命令）"
        elif "common" in stem_low or "util" in stem_low:
            inputs_summary = "同阶段各步骤传入的序列文件（FASTA）、系统发育树与统计表路径"
        elif "codeml" in txt_low and ("hyphy" in txt_low or "absrel" in txt_low or "busted" in txt_low):
            inputs_summary = "各同源群密码子比对结果、PAML codeml 输出文件（mlc/rst）与 HyPhy JSON 检验结果"
        elif "asr" in stem_low or "ancestral" in txt_low:
            inputs_summary = "PAML codeml 边缘祖先重构文件（rst）与 IQ-TREE 祖先状态概率表（*.state）"
        elif "cohort" in stem_low or "ortholog" in txt_low:
            inputs_summary = "跨物种直系同源基因座清单、CDS/蛋白序列与物种树拓扑"
        elif "verify" in stem_low or "report" in stem_low or "summar" in stem_low:
            inputs_summary = "本阶段上游各模块产出的质控指标表、比对统计表与模型结果表"
        else:
            inputs_summary = "上游流程产出的序列/比对文件及运行参数配置"

    if not outputs_summary:
        if "processpoolexecutor" in txt_low and "tsv" in txt_low:
            outputs_summary = "各并行子任务退出码、耗时记录与汇总执行状态表"
        elif "common" in stem_low or "util" in stem_low:
            outputs_summary = "标准化序列解析对象、统计函数计算结果与原子化落盘 TSV/FASTA 文件"
        else:
            outputs_summary = "经阈值过滤与校验后的统计汇总表（*.tsv）"

    # 合成精准的方法逻辑描述
    has_subproc = "subprocess" in txt or "run_cmd" in fn_names
    method_parts: list[str] = []
    if has_subproc and "igzip" in txt_low and ("min_len" in txt_low or "len(seq" in txt_low):
        min_v = scalars.get("MIN_UL_LEN", "10000")
        method_parts.append(f"使用 `igzip -dc` 流式读取 FASTQ，按读长 `>= {min_v} bp` 过滤或校验读段完整性，并用 `pigz` 多线程压缩原子写盘")
    if ("before_reads" in txt and "after_reads" in txt) or ("compute_n50" in fn_names or "compute_n50_and_aun" in fn_names):
        method_parts.append("统计过滤前后读段数、总碱基量与读长 N50/auN")
    if "TELO_FWD_RE" in const_map or ("re.compile" in txt and ("TTAGGG" in txt or "CCCTAA" in txt)):
        win_v = " ".join(const_map.get("END_WIN", scalars.get("TELO_WINDOW", "10000")).split())
        method_parts.append(f"扫描 contig 两端 `{win_v} bp` 窗口内的端粒重复基序 `(TTAGGG)5+`/`(CCCTAA)5+`，统计连续性（N50/L50/auN）、两端端粒数、T2T contig 数与内部 ITS 数")
    if "calc_merqury_qv" in fn_names or ("meryl" in txt_low and ("difference" in txt_low or "merqury" in txt_low)):
        k_v = scalars.get("KMER_SIZE", "31")
        method_parts.append(f"利用 `meryl`（`k={k_v}`）统计组装独有错误 k-mer 比例，按 Merqury 对数误差公式核算 HiFi/NGS 一致性 QV（优先只读复用共享库，超时自动本地建库）")
    if "yak" in txt_low and ("compute_yak_qv" in fn_names or "yak_qv" in txt_low or "yak_bin" in txt_low):
        method_parts.append("调用 `yak qv` 独立交叉核算短读长 k-mer 质量值")
    if "blastn" in txt_low or "transgene_table" in txt_low:
        method_parts.append("整理 `blastn` 同源比对命中区间（高置信过滤 `length>=500 & pident>=95%`），定位标记质粒在组装 contig 上的精确坐标")
    if "codeml" in txt_low and ("lnl" in txt_low or "omega" in txt_low or "beb" in txt_low):
        method_parts.append("解析多起点 `codeml` 最大似然值（`max lnL`）收敛结果与似然比检验（LRT），结合 BH-FDR 多重检验校正提取正选择/松弛选择信号与 BEB 位点")
    if ("asr" in stem_low or "ancestral" in txt_low) and ("altall" in txt_low or "posterior" in txt_low):
        method_parts.append("整合双引擎边缘祖先序列重构后验概率，同时构建最大后验 `ML` 序列与次优替换稳健集 `AltAll` 序列以检验功能位点演化稳健性")
    if "processpoolexecutor" in txt_low:
        method_parts.append("基于 `ProcessPoolExecutor` 按节点分配核心数并发调度独立子任务，实时捕获非零退出码并汇总耗时")
    if "flock" in txt:
        method_parts.append("通过 `fcntl.flock` 文件排他锁等待多样本全部就绪后确定性合并汇总表并生成阶段报告")
    if any(k in const_map for k in ("TOTAL_GB_RANGE", "LEN_BOUNDS", "YAK_QV_MIN")) or "verification_pass.tsv" in txt:
        method_parts.append("对照预设生物学质控区间逐项执行硬门槛与防回退断言，输出 `PASS/FAIL` 核验明细")

    if not method_parts:
        if fn_docs_cn:
            method_parts.extend(fn_docs_cn)
        else:
            for kw, desc in (
                ("minimap2", "调用 `minimap2` 进行全长序列比对并审计读段归属"),
                ("bcftools", "调用 `bcftools` 检出并按深度/质量阈值过滤锚点变异位点"),
                ("beta", "构建二项与 Beta-二项分布似然函数，通过极大似然法（MLE）估计样本混合比例与过度离散参数"),
                ("macse", "执行密码子框保持的多序列比对并剔除移码/提前终止噪声"),
            ):
                if kw in txt_low:
                    method_parts.append(desc)
        if ".tmp" in txt and "replace" in txt:
            method_parts.append("所有产出均经 `.tmp` 临时文件校验后原子替换落盘")

    # 合成纯正中文「主要目的」（仅当 docstring 本身含中文时直接采用；纯英文 docstring 一律转为准确中文总结）
    purpose = ""
    if mod_doc and has_chinese(mod_doc):
        purpose = " ".join(x.strip() for x in mod_doc.splitlines()[:2] if x.strip())[:180]
    if not purpose and spec_text:
        for ln in spec_text.splitlines():
            if (fp.name.lower() in ln.lower() or stem_low in ln.lower()) and has_chinese(ln):
                cleaned = re.sub(r"^[-*#\d.)>\s`]+", "", ln.strip()).replace("**", "").replace("`", "")
                if 10 <= len(cleaned) <= 150 and "必须执行" not in cleaned and "否则视为" not in cleaned:
                    purpose = cleaned
                    break
    if not purpose:
        if "filter" in name_low and "ul" in name_low:
            min_v = scalars.get("MIN_UL_LEN", "10000")
            purpose = f"流式过滤超长 ONT UL 读段（保留 >= {min_v} bp）并统计过滤前后读段数、总碱基量与 N50"
        elif "qc_helpers" in name_low or ("qc" in name_low and any(k in name_low for k in ("verkko", "hifiasm", "asm"))):
            purpose = "一站式完成读段过滤统计、新旧组装连续性与端粒/T2T 扫描、meryl/yak 多源 QV 核算、转基因落点整理及多样本加锁汇总核验"
        elif "qv_calc" in name_low or ("qv" in name_low and "meryl" in txt_low):
            purpose = "校验 meryl k-mer 库完整性，解析 Merqury 与 yak 组装质量值（QV）并生成基线达标核验表"
        elif "kinship" in stem_low or "het" in stem_low or "ibd" in stem_low:
            purpose = "汇总锚点变异基因型，计算全基因组杂合度、等位基因平衡（AB）分布与样本间成对亲缘系数（IBS/Kinship）"
        elif "mixture" in stem_low or "mle" in stem_low:
            purpose = "构建二项与 Beta-二项混合分布似然模型，极大似然估计（MLE）异源样本混合比例与似然比统计量"
        elif "force_call" in stem_low or "callable" in stem_low:
            purpose = "在锚点 SNV 位点执行并行精确强制分型（Force-calling），并统计全基因组有效可分型区间碱基数"
        elif "anchor_snv" in stem_low:
            purpose = "合并分块变异检出结果，按深度、质量与等位基因条件逐级筛选高置信物种/个体锚点 SNV"
        elif "depth" in stem_low and "chunk" in stem_low:
            purpose = "统计各样本染色体测序深度分布中位数/均值，并生成负载均衡的全基因组并行分块区间"
        elif "chrm" in stem_low:
            purpose = "构建双坐标系线粒体（chrM）一致性序列，定量分析覆盖深度、异质性位点与谱系成对差异"
        elif "sex" in stem_low and "plasmid" in stem_low:
            purpose = "定量性染色体与常染色体测序剂量比、Y 特异单拷贝基因覆盖度以及外源质粒整合拷贝数"
        elif "kmer_origin" in stem_low:
            purpose = "基于多物种参考库与原始测序库交叉检索异常 k-mer 来源，执行跨文库溯源召回审计"
        elif "symmetric" in stem_low and ("yak" in stem_low or "meryl" in stem_low):
            purpose = "在对称测序深度下提取核基因组读段，对比评估不同组装版本的 yak 与 meryl k-mer 一致性"
        elif "alignment_audit" in stem_low:
            purpose = "审计竞争比对 BAM 中主比对读段的跨物种归属比例与读段计数闭合性"
        elif "build_ref" in stem_low or "mask" in stem_low:
            purpose = "构建跨物种与质粒联合竞争比对参考基因组，并屏蔽高同源低复杂度易混淆区段"
        elif "subsample" in stem_low:
            purpose = "精确统计原始 FASTQ 碱基总量并执行确定性等步长抽样以对齐样本测序深度"
        elif "summar" in name_low or "merge" in name_low or ("report" in name_low and "verify" in name_low):
            purpose = "汇总多样本/多模块核心定量指标、交叉核验计数闭合与质控阈值，生成阶段综合报告与验收表"
        elif "verify" in name_low:
            purpose = "独立执行阶段产出完整性、计数闭合与生物学阈值硬门槛自动核验"
        elif "parallel_tsv" in name_low:
            purpose = "按分配 CPU 核心数多进程并发调度 TSV 任务队列，统一管控日志、超时与退出码"
        elif "common" in stem_low or "util" in stem_low:
            purpose = "提供同阶段各分析脚本共用的序列/树文件解析、确定性统计计算与原子写盘基础函数"
        elif "cohort" in stem_low:
            purpose = "构建跨物种直系同源基因群与敏感性对照队列，输出标准化密码子与蛋白序列集"
        elif "selection" in stem_low:
            purpose = "汇总多起点 PAML codeml 与 HyPhy 选择压力检验结果，执行收敛性核查与多重检验校正"
        elif "asr" in stem_low:
            purpose = "整合 PAML 与 IQ-TREE 双引擎边缘祖先序列重构（ML 与 AltAll），量化关键功能位点演化替换"
        elif step_comments and has_chinese(step_comments[0]):
            purpose = re.sub(r"^Step\s*\d+[a-z]?\s*[:：-]?\s*", "", step_comments[0], flags=re.I)
        else:
            non_generic = [
                m for m in method_parts
                if "ProcessPoolExecutor" not in m and ".tmp" not in m and "fcntl.flock" not in m
            ]
            if non_generic:
                purpose = re.sub(r"`([^`]+)`", r"\1", non_generic[0])[:110]
            else:
                purpose = f"执行 {fp.name} 数据清洗、定量统计与结果表生成"

    return {
        "purpose": purpose,
        "inputs": inputs_summary,
        "outputs": outputs_summary,
        "method": "；".join(method_parts) if method_parts else "按规格书参数执行数据解析、分组统计、阈值校验与原子化结果输出。",
    }
