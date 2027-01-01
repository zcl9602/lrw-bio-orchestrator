"""本地与远程集群环境档案自动探测、摘要索引与工程师沉淀。"""

from __future__ import annotations

import os
import platform
import re
import shlex
import shutil
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .core import IS_WINDOWS, now_iso, write_text_utf8_lf

if TYPE_CHECKING:
    from .mcp_bridge import LrwMcpBridge


DEFAULT_BIO_TOOLS = [
    "bash", "python3", "perl", "Rscript", "pixi", "mamba", "conda", "apptainer", "singularity",
    "samtools", "bcftools", "bedtools", "minimap2", "bwa", "bwa-mem2", "seqkit", "fastp",
    "hisat2", "STAR", "featureCounts", "stringtie", "mafft", "iqtree2", "iqtree", "raxml-ng",
    "orthofinder", "mmseqs", "diamond", "blastn", "makeblastdb", "codeml", "plink", "vcftools",
    "gatk", "macs3", "fastqc", "multiqc",
]

# 允许从系统目录 (/usr/bin, /bin) 收录的基础脚本/并发/压缩/编译工具白名单，过滤掉 ModemManager 等数千条无关系统命令
CORE_SYSTEM_BIN_ALLOWLIST = {
    t.lower()
    for t in [
        *DEFAULT_BIO_TOOLS,
        "sh", "env", "python", "r", "java", "awk", "gawk", "sed", "grep", "egrep", "fgrep",
        "sort", "uniq", "cut", "paste", "join", "comm", "tr", "wc", "head", "tail", "find",
        "xargs", "parallel", "gzip", "gunzip", "zcat", "pigz", "bgzip", "tabix", "bzip2", "xz",
        "tar", "zip", "unzip", "rsync", "curl", "wget", "git", "sha256sum", "md5sum",
        "gcc", "g++", "gfortran", "make", "cmake", "pkg-config", "sqlite3", "jq", "bc",
        "hyphy", "iqtree3", "macse", "trimal", "muscle", "clustalo", "prank", "spaln",
        "miniprot", "salmon", "kallisto", "subread", "snpeff", "freebayes", "sniffles",
        "flye", "hifiasm", "verkko", "busco", "repeatmasker", "prefetch", "fasterq-dump",
    ]
}

_EXCLUDED_SYSTEM_PREFIXES = ("/usr/sbin/", "/sbin/", "/usr/lpp/", "/etc/")
_FILTERED_SYSTEM_PREFIXES = ("/usr/bin/", "/bin/")


def _is_software_section(sec: str) -> bool:
    low = sec.lower()
    return ("软件" in sec) or ("verified tools" in low) or ("tools" in low)


def _is_data_section(sec: str) -> bool:
    low = sec.lower()
    return ("数据" in sec) or ("目录" in sec) or ("data" in low) or ("paths" in low)


def _should_keep_probed_binary(name: str, path: str, extra_tools_lower: set[str] | None = None) -> bool:
    """过滤 workspace_env 返回的海量系统管理命令，仅保留用户/生信目录工具及核心系统白名单。"""
    n_low = name.strip().lower()
    p_norm = path.strip()
    if not n_low or not p_norm.startswith("/"):
        return False
    if extra_tools_lower and n_low in extra_tools_lower:
        return True
    if p_norm.startswith(_EXCLUDED_SYSTEM_PREFIXES):
        return False
    if p_norm.startswith(_FILTERED_SYSTEM_PREFIXES):
        return n_low in CORE_SYSTEM_BIN_ALLOWLIST
    return True


def server_doc_needs_bootstrap(doc_path: Path) -> bool:
    """判断环境档案是否尚未生成或仅含未探测的空模板（无真实已验证路径）"""
    if not doc_path.is_file():
        return True
    text = doc_path.read_text(encoding="utf-8-sig")
    if "AUTO_PROBED_AT:" in text:
        return False
    # 若没有任何未注释的绝对路径软件条目（排除仅含默认 /bin/bash 的空壳模板），自动触发首次探测
    real_bins = [
        ln for ln in text.splitlines()
        if ln.strip().startswith("-") and ":" in ln and not ln.strip().startswith("#")
        and ("/" in ln.split(":", 1)[1] or "\\" in ln.split(":", 1)[1])
        and ln.split(":", 1)[1].strip() != "/bin/bash"
        and "LRW_" not in ln and "REMOTE_WORK_ROOT" not in ln
    ]
    return len(real_bins) == 0


def parse_need_env_probe(spec_text: str) -> tuple[list[str], list[str]] | None:
    """解析架构师输出的 NEED_ENV_PROBE 指令（自主申请探测未知软件或目录，无需打扰用户）"""
    lines = [ln.strip() for ln in spec_text.strip().splitlines() if ln.strip()]
    if not lines:
        return None
    first = lines[0].strip("`*")
    if not first.startswith("NEED_ENV_PROBE"):
        return None

    tools: list[str] = []
    paths: list[str] = []
    joined = "\n".join(lines[:12])
    m_tools_inline = re.search(r"tools\s*=\s*\[?([^\]\n]+)\]?", joined, re.I)
    m_paths_inline = re.search(r"paths\s*=\s*\[?([^\]\n]+)\]?", joined, re.I)
    if m_tools_inline:
        tools.extend(t.strip() for t in re.split(r"[,;\s]+", m_tools_inline.group(1)) if t.strip())
    if m_paths_inline:
        paths.extend(p.strip() for p in re.split(r"[,;]+", m_paths_inline.group(1)) if p.strip())

    for ln in lines[1:15]:
        u = ln.upper()
        if u.startswith("TOOLS:"):
            tools.extend(t.strip() for t in re.split(r"[,;\s]+", ln.split(":", 1)[1]) if t.strip())
        elif u.startswith("PATHS:"):
            paths.extend(p.strip() for p in re.split(r"[,;]+", ln.split(":", 1)[1]) if p.strip())

    tools = [re.sub(r"[^A-Za-z0-9_.+-]", "", t) for t in tools if re.sub(r"[^A-Za-z0-9_.+-]", "", t)]
    paths = [p.strip().strip("'\"") for p in paths if p.strip().strip("'\"")]
    return sorted(set(tools)), sorted(set(paths))


def _merge_probed_section_into_doc(
    doc_path: Path,
    header_block: str,
    found_bins: dict[str, str],
    absent_bins: list[str],
    found_paths: list[str],
    absent_paths: list[str],
) -> None:
    """将实地验证过的二进制路径与数据目录增量合并入 servers/<name>.md，保留已有已验证条目"""
    existing_bins: dict[str, str] = {}
    existing_paths: list[str] = []
    existing_absent_bins: set[str] = set()
    existing_absent_paths: set[str] = set()

    if doc_path.is_file():
        sec = ""
        for raw in doc_path.read_text(encoding="utf-8-sig").splitlines():
            s = raw.strip()
            if s.startswith("## "):
                sec = s
                continue
            if not s.startswith("- "):
                continue
            body = s[2:].strip()
            if _is_software_section(sec) and ":" in body:
                k, v = body.split(":", 1)
                k, v = k.strip(), v.strip()
                if v.startswith("[PROBED_NOT_FOUND"):
                    existing_absent_bins.add(k)
                elif "/" in v or "\\" in v:
                    existing_bins[k] = v
            elif _is_data_section(sec):
                if body.startswith("[PROBED_NOT_FOUND]"):
                    existing_absent_paths.add(body.replace("[PROBED_NOT_FOUND]", "").strip())
                else:
                    existing_paths.append(body)

    for k, v in found_bins.items():
        existing_bins[k] = v
        existing_absent_bins.discard(k)
    for k in absent_bins:
        if k not in existing_bins:
            existing_absent_bins.add(k)

    path_set = list(dict.fromkeys([*existing_paths, *found_paths]))
    for p in found_paths:
        existing_absent_paths.discard(p)
    for p in absent_paths:
        if p not in path_set:
            existing_absent_paths.add(p)

    out_lines = [header_block.rstrip(), "", "## 已探测参考数据与目录路径（由守护进程实地核验自动维护）"]
    if path_set:
        for p in path_set[:100]:
            out_lines.append(f"- {p}")
    else:
        out_lines.append("- (暂未发现预设数据库子目录，架构师可通过 NEED_ENV_PROBE 指定路径自动探测)")
    for ap in sorted(existing_absent_paths):
        out_lines.append(f"- [PROBED_NOT_FOUND] {ap}")

    out_lines.extend(["", "## 已验证软件二进制绝对路径（由守护进程自动探测维护，脚本前 25 行直接引用）"])
    for tool_name, bin_path in sorted(existing_bins.items()):
        out_lines.append(f"- {tool_name}: {bin_path}")
    for ab in sorted(existing_absent_bins):
        out_lines.append(f"- {ab}: [PROBED_NOT_FOUND（服务器上未预装；若 pixi 可用，工程师可在任务工作区内用 pixi 独立安装）]")

    doc_path.parent.mkdir(parents=True, exist_ok=True)
    write_text_utf8_lf(doc_path, "\n".join(out_lines) + "\n")


def summarize_server_doc_for_architect(doc_path: Path) -> str:
    """提取单个环境档案的极简索引（绝对路径 + 资源/调度头 + 工具名 + 缺失项），省去长路径列表以控制架构师额度"""
    keep_keys = (
        "BACKEND", "LRW_WORKSPACE", "NODE_EXECUTION_MODE", "SCHEDULER",
        "PARTITIONS", "MAX_CPUS_PER_NODE", "MAX_MEM_GB_PER_NODE", "REMOTE_WORK_ROOT",
        "OS_PLATFORM", "CPU_LOGICAL_CORES",
    )
    meta: list[str] = []
    found_tools: list[str] = []
    absent_tools: list[str] = []
    data_paths = 0
    absent_paths: list[str] = []
    sec = ""

    for raw in doc_path.read_text(encoding="utf-8-sig").splitlines():
        s = raw.strip()
        if s.startswith("## "):
            sec = s
            continue
        if not s.startswith("- "):
            continue
        body = s[2:].strip()
        if not sec and ":" in body:
            k, v = body.split(":", 1)
            k, v = k.strip().upper(), v.strip()
            if k in keep_keys and v:
                meta.append(f"{k}={v}")
        elif _is_software_section(sec) and ":" in body:
            k, v = body.split(":", 1)
            k, v = k.strip(), v.strip()
            if v.startswith("[PROBED_NOT_FOUND"):
                absent_tools.append(k)
            elif "/" in v or "\\" in v:
                found_tools.append(k)
        elif _is_data_section(sec):
            if body.startswith("[PROBED_NOT_FOUND]"):
                absent_paths.append(body.replace("[PROBED_NOT_FOUND]", "").strip())
            elif body and not body.startswith("(暂未发现"):
                data_paths += 1

    lines = [f"- servers/{doc_path.name} | path={doc_path.resolve()}"]
    if meta:
        lines.append("  " + " | ".join(meta))
    tool_parts = [f"已核实工具({len(found_tools)}): {', '.join(found_tools) if found_tools else '无'}"]
    if absent_tools:
        tool_parts.append(f"未预装({len(absent_tools)}): {', '.join(absent_tools)}")
    lines.append("  " + " | ".join(tool_parts))
    path_note = f"  已探测路径: {data_paths} 条"
    if absent_paths:
        path_note += f" | 不存在路径({len(absent_paths)}): {', '.join(absent_paths[:5])}"
    lines.append(path_note)
    return "\n".join(lines)


def build_architect_env_index(servers_dir: Path, preferred_doc: str | None = None) -> str:
    """
    为架构师生成精简环境索引：若已显式指定目标档案，仅展开该档案摘要（其余只列文件名）；
    绝不把整篇 servers/*.md 的上百条绝对路径塞进架构师提示词。
    """
    avail_docs = sorted(servers_dir.glob("*.md"))
    if not avail_docs:
        return "(servers/ 目录暂无档案)"

    chosen: list[Path] = []
    others: list[str] = []
    if preferred_doc:
        pref_stem = Path(preferred_doc).stem.lower()
        for p in avail_docs:
            if p.stem.lower() == pref_stem or p.name.lower() == preferred_doc.lower():
                chosen.append(p)
            else:
                others.append(p.name)
    if not chosen:
        chosen = avail_docs
        others = []

    blocks = [summarize_server_doc_for_architect(p) for p in chosen]
    if others:
        blocks.append(f"- 其他可用档案（按需自行读取）: {', '.join(others)} (目录: {servers_dir.resolve()})")
    blocks.append("注：以上仅为精简索引。如需核实具体绝对路径或子目录清单，请按 path 自行读取对应文件；写代码时由工程师直接读完整档案。")
    return "\n".join(blocks)


def extract_relevant_server_doc(doc_path: Path, reference_text: str, *, max_tools: int = 80) -> str:
    """
    为代码审核员/美工按需裁剪环境档案：保留档案头、参考数据目录、以及本任务 spec/scripts 实际引用或提及的工具条目
    （外加常用核心工具如 bash/python3/Rscript/pixi），避免将数千行无关系统命令整篇塞进高价审码 Prompt。
    """
    if not doc_path.is_file():
        return f"(环境档案不存在: {doc_path})"
    raw_lines = doc_path.read_text(encoding="utf-8-sig").splitlines()
    if len(raw_lines) <= 90:
        return "\n".join(raw_lines)

    ref_low = (reference_text or "").lower()
    ref_tokens = set(re.findall(r"[A-Za-z0-9_.+-]{2,}", ref_low))
    always_keep = {"bash", "python3", "python", "rscript", "r", "pixi", "perl", "pigz", "bgzip", "samtools", "parallel"}

    header_lines: list[str] = []
    data_lines: list[str] = []
    matched_tools: list[str] = []
    total_tools = 0
    sec = ""

    for raw in raw_lines:
        s = raw.strip()
        if s.startswith("## "):
            sec = s
            continue
        if not sec:
            if s:
                header_lines.append(raw)
            continue
        if _is_data_section(sec):
            if s and len(data_lines) < 40:
                data_lines.append(raw)
            continue
        if _is_software_section(sec) and s.startswith("- ") and ":" in s[2:]:
            total_tools += 1
            k, v = s[2:].split(":", 1)
            k_low = k.strip().lower()
            v_str = v.strip()
            v_low = v_str.lower()
            hit = (
                k_low in always_keep
                or k_low in ref_tokens
                or (len(v_low) >= 8 and not v_low.startswith("[probed") and v_low in ref_low)
            )
            if hit:
                matched_tools.append(raw)

    out = [*header_lines]
    if data_lines:
        out.extend(["", "## 已探测参考数据与目录路径", *data_lines])
    out.extend(["", f"## 本任务相关已验证软件路径（已从 {total_tools} 条中按需裁剪，完整档案见 {doc_path.resolve()}）"])
    if matched_tools:
        out.extend(matched_tools[:max_tools])
        if len(matched_tools) > max_tools:
            out.append(f"- ... [其余 {len(matched_tools) - max_tools} 条匹配项略，见完整档案]")
    else:
        out.append(f"- (未匹配到显式软件条目，可按路径检索 {doc_path.resolve()})")
    return "\n".join(out)


def auto_probe_local_environment(
    doc_path: Path,
    extra_tools: list[str] | None = None,
    extra_paths: list[str] | None = None,
) -> None:
    """自动扫描本机 Windows / Linux / macOS 软件与指定数据路径，自主生成/更新 servers/local.md"""
    tools_to_check = list(dict.fromkeys([*DEFAULT_BIO_TOOLS, *(extra_tools or [])]))
    found_bins: dict[str, str] = {"python3": Path(sys.executable).as_posix()}
    absent_bins: list[str] = []

    extra_search_dirs: list[Path] = [Path.home() / ".pixi" / "bin", Path.home() / ".local" / "bin"]
    if IS_WINDOWS:
        r_root = Path("C:/Program Files/R")
        if r_root.is_dir():
            extra_search_dirs.extend(sorted(r_root.glob("R-*/bin"), reverse=True))

    for t in tools_to_check:
        if t == "python3":
            continue
        hit = shutil.which(t)
        if not hit:
            exe_t = f"{t}.exe" if IS_WINDOWS else t
            for d in extra_search_dirs:
                cand = d / exe_t
                if cand.is_file():
                    hit = str(cand.resolve())
                    break
        if hit:
            found_bins[t] = Path(hit).resolve().as_posix()
        elif extra_tools and t in extra_tools:
            absent_bins.append(t)

    found_paths: list[str] = []
    absent_paths: list[str] = []
    for raw_p in (extra_paths or []):
        p = Path(raw_p).expanduser()
        if p.exists():
            found_paths.append(p.resolve().as_posix())
            if p.is_dir():
                for child in sorted(p.iterdir())[:30]:
                    found_paths.append(child.resolve().as_posix())
        else:
            absent_paths.append(raw_p)

    header = "\n".join([
        "# Server Profile: local (由守护进程自动探测维护，无需手工编辑)",
        "- BACKEND: local",
        f"- AUTO_PROBED_AT: {now_iso()}",
        f"- OS_PLATFORM: {platform.system()} {platform.release()} ({platform.machine()})",
        f"- CPU_LOGICAL_CORES: {os.cpu_count() or 4}",
    ])
    _merge_probed_section_into_doc(doc_path, header, found_bins, absent_bins, found_paths, absent_paths)
    print(f"[环境自维护] 已自动探测更新本地环境档案: {doc_path.name} (已核实软件 {len(found_bins)} 项)")


def _parse_workspace_env_snapshot(
    env_snap: dict[str, Any],
    found_bins: dict[str, str],
    extra_tools: list[str] | None = None,
) -> int:
    """解析 workspace_env 返回的 programs / runtimes（过滤海量无关系统管理命令，兼容旧版 tools / binaries 字段）"""
    extra_low = {t.strip().lower() for t in (extra_tools or []) if t.strip()}
    parsed = 0
    for item in env_snap.get("programs") or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        path = str(item.get("path") or "").strip()
        if _should_keep_probed_binary(name, path, extra_low):
            found_bins[name] = path
            parsed += 1
    for item in env_snap.get("runtimes") or []:
        if not isinstance(item, dict):
            continue
        path = str(item.get("path") or "").strip()
        kind = item.get("kind")
        if path.startswith("/"):
            bin_name = Path(path).name or (kind.lower() if isinstance(kind, str) else "")
            if _should_keep_probed_binary(bin_name, path, extra_low):
                found_bins[bin_name] = path
                parsed += 1
    for k, v in (env_snap.get("tools") or env_snap.get("binaries") or {}).items():
        if isinstance(v, str) and _should_keep_probed_binary(str(k), v, extra_low):
            found_bins[str(k)] = v
            parsed += 1
    return parsed


def auto_probe_lrw_environment(
    bridge: LrwMcpBridge,
    ws_info: dict[str, Any],
    doc_path: Path,
    extra_tools: list[str] | None = None,
    extra_paths: list[str] | None = None,
) -> None:
    """
    通过 lrworkspace-mcp 自动探测远程集群拓扑、分区限制、Pixi/Conda 软件绝对路径与参考数据目录，
    自主生成并增量更新 servers/<workspace>.md，全程无需用户手动维护。
    """
    ws_id = str(ws_info["workspace_id"])
    ws_name = str(ws_info.get("name") or ws_id)
    work_root = str(ws_info.get("remote_work_dir") or "")
    data_dirs = [str(d) for d in (ws_info.get("remote_data_dirs") or [])]
    node_mode = str(ws_info.get("node_execution_mode") or "submit_only")

    # 1. 获取集群调度器与分区拓扑
    scheduler = "unknown"
    part_summary = "未检测到分区信息"
    max_cpus = 64
    max_mem_gb = 256
    try:
        cinfo = bridge.call_tool("workspace_cluster_info", {"workspace_id": ws_id, "refresh": False})
        scheduler = str(cinfo.get("scheduler") or "none")
        parts = cinfo.get("partitions") or []
        if parts:
            part_summary = ", ".join(f"{p.get('name')}({p.get('total_nodes', '?')}nodes)" for p in parts[:8])
        nodes = cinfo.get("nodes") or []
        if nodes:
            max_cpus = max((int(n.get("cpu_cores") or 0) for n in nodes), default=64) or 64
            max_mem_mb = max((int(n.get("memory_mb") or 0) for n in nodes), default=262144) or 262144
            max_mem_gb = max(1, max_mem_mb // 1024)
    except Exception:
        pass

    tools_to_check = list(dict.fromkeys([*DEFAULT_BIO_TOOLS, *(extra_tools or [])]))
    candidate_dirs_to_check = list(dict.fromkeys([
        *data_dirs,
        f"{work_root.rstrip('/')}/database" if work_root else "",
        *(extra_paths or []),
    ]))
    candidate_dirs_to_check = [d for d in candidate_dirs_to_check if d]

    q_tools = " ".join(shlex.quote(t) for t in tools_to_check)
    q_dirs = " ".join(shlex.quote(d) for d in candidate_dirs_to_check)
    q_work = shlex.quote(work_root) if work_root else "''"

    probe_script = f"""set +e
SEARCH_BINS=""
for base in "$HOME/.pixi/bin" "$HOME/.local/bin" {q_work} "$HOME"; do
    [ -d "$base" ] || continue
    case "$base" in
        */bin) SEARCH_BINS="$SEARCH_BINS:$base" ;;
        *)
            for sub in $(find "$base" -maxdepth 4 -type d \\( -path '*/.pixi/envs/*/bin' -o -path '*/envs/*/bin' -o -path '*/pixi*/bin' \\) 2>/dev/null | head -n 40); do
                SEARCH_BINS="$SEARCH_BINS:$sub"
            done
            ;;
    esac
done
export PATH="$PATH$SEARCH_BINS"

for tool in {q_tools}; do
    hit=$(command -v "$tool" 2>/dev/null | head -n 1)
    if [ -n "$hit" ] && [ -x "$hit" ]; then
        printf 'FOUND_BIN\\t%s\\t%s\\n' "$tool" "$hit"
    else
        printf 'ABSENT_BIN\\t%s\\n' "$tool"
    fi
done

for d in {q_dirs}; do
    if [ -e "$d" ]; then
        printf 'FOUND_PATH\\t%s\\n' "$d"
        if [ -d "$d" ]; then
            find "$d" -maxdepth 2 -not -path '*/.*' \\( -type d -o -name '*.fa' -o -name '*.fasta' -o -name '*.fna' -o -name '*.gff*' -o -name '*.gtf' -o -name '*.mmi' \\) 2>/dev/null | head -n 35 | while IFS= read -r subp; do
                printf 'FOUND_PATH\\t%s\\n' "$subp"
            done
        fi
    else
        printf 'ABSENT_PATH\\t%s\\n' "$d"
    fi
done
"""

    found_bins: dict[str, str] = {"bash": "/bin/bash"}
    absent_bins: list[str] = []
    found_paths: list[str] = list(data_dirs)
    absent_paths: list[str] = []

    probe_stdout = ""
    env_probe_ok = False
    run_probe_ok = False
    if node_mode == "submit_only":
        # submit_only 集群禁止直连计算节点 SSH，直接用轻量 workspace_env 快照避免制造必然失败的 RPC 报错
        try:
            env_snap = bridge.call_tool("workspace_env", {"workspace_id": ws_id})
            if isinstance(env_snap, dict):
                _parse_workspace_env_snapshot(env_snap, found_bins, extra_tools=extra_tools)
                env_probe_ok = True
                if extra_tools:
                    for t in extra_tools:
                        if t not in found_bins:
                            absent_bins.append(t)
        except Exception:
            pass
    else:
        try:
            run_args: dict[str, Any] = {
                "workspace_id": ws_id,
                "command": probe_script,
                "background": False,
                "timeout_sec": 90,
            }
            if node_mode in ("direct_compute", "single_server"):
                run_args["force"] = "direct"
            else:
                # 强制走空闲计算节点两跳同步探测，绝不向 Slurm/PBS 队列乱塞探测作业
                run_args["force"] = "cluster"
                run_args["execution_path"] = "ssh"
            res = bridge.call_tool("workspace_run", run_args)
            result_obj = res.get("result") or {}
            probe_stdout = str(result_obj.get("stdout") or "")
            if probe_stdout or result_obj.get("exit_code") == 0:
                run_probe_ok = True
        except Exception:
            # 若所有计算节点均繁忙不可直连，降级调用登录节点轻量 workspace_env 快照获取 PATH 工具
            try:
                env_snap = bridge.call_tool("workspace_env", {"workspace_id": ws_id})
                if isinstance(env_snap, dict):
                    _parse_workspace_env_snapshot(env_snap, found_bins)
                    env_probe_ok = True
                    if extra_tools:
                        for t in extra_tools:
                            if t not in found_bins:
                                absent_bins.append(t)
            except Exception:
                pass

    for ln in probe_stdout.splitlines():
        parts = ln.split("\t")
        if parts[0] == "FOUND_BIN" and len(parts) >= 3:
            found_bins[parts[1].strip()] = parts[2].strip()
        elif parts[0] == "ABSENT_BIN" and len(parts) >= 2:
            tname = parts[1].strip()
            if extra_tools and tname in extra_tools:
                absent_bins.append(tname)
        elif parts[0] == "FOUND_PATH" and len(parts) >= 2:
            found_paths.append(parts[1].strip())
        elif parts[0] == "ABSENT_PATH" and len(parts) >= 2:
            p_str = parts[1].strip()
            if extra_paths and p_str in extra_paths:
                absent_paths.append(p_str)

    header_lines = [
        f"# Server Profile: {ws_name} (由守护进程通过 lrworkspace 自动探测维护，无需人工编辑)",
        "- BACKEND: lrw",
        f"- LRW_WORKSPACE: {ws_name}",
        f"- LRW_WORKSPACE_ID: {ws_id}",
    ]
    if env_probe_ok or run_probe_ok or len(found_bins) > 1:
        header_lines.append(f"- AUTO_PROBED_AT: {now_iso()}")
    header_lines.extend([
        f"- REMOTE_HOST: {ws_info.get('remote_host')}",
        f"- NODE_EXECUTION_MODE: {node_mode}",
        f"- SCHEDULER: {scheduler}",
        f"- PARTITIONS: {part_summary}",
        f"- MAX_CPUS_PER_NODE: {max_cpus}",
        f"- MAX_MEM_GB_PER_NODE: {max_mem_gb}",
        f"- REMOTE_WORK_ROOT: {work_root}",
    ])
    header = "\n".join(header_lines)
    _merge_probed_section_into_doc(doc_path, header, found_bins, absent_bins, found_paths, absent_paths)
    print(f"[环境自维护] 已自动探测更新远程集群档案: {doc_path.name} (已核实软件 {len(found_bins)} 项)")


def harvest_engineer_env_updates(
    scripts_dir: Path,
    server_doc: Path,
    target: dict[str, Any],
    bridge: LrwMcpBridge | None,
    ws_info: dict[str, Any] | None,
) -> None:
    """运行成功后，扫描 scripts/ 顶部新构建且实测可用的软件路径（如项目内新建的 pixi 环境），自动沉淀进服务器档案"""
    entry_candidates = [scripts_dir / "run.sh", scripts_dir / "run.py"]
    discovered_bins: dict[str, str] = {}
    doc_text = server_doc.read_text(encoding="utf-8-sig") if server_doc.is_file() else ""
    backend = str(target.get("backend") or "local")
    for ep in entry_candidates:
        if not ep.is_file():
            continue
        top_25 = "\n".join(ep.read_text(encoding="utf-8-sig").splitlines()[:25])
        for m in re.finditer(r"^\s*([A-Z][A-Z0-9_]*)\s*=\s*[\"']([^\"'$\n]+)[\"']", top_25, re.M):
            var_name, raw_path = m.group(1), m.group(2).strip()
            if not var_name.endswith(("_BIN", "_EXEC")) or raw_path in doc_text:
                continue
            if backend == "lrw":
                if raw_path.startswith("/"):
                    tool_guess = Path(raw_path).name
                    if tool_guess:
                        discovered_bins[tool_guess] = raw_path
            else:
                if (raw_path.startswith("/") or re.match(r"^[A-Za-z]:[/\\]", raw_path)) and (
                    Path(raw_path).is_file() or shutil.which(raw_path)
                ):
                    tool_guess = Path(raw_path).name
                    if tool_guess:
                        discovered_bins[tool_guess] = raw_path
    if not discovered_bins:
        return
    header_block = ""
    if server_doc.is_file():
        if "\n## " in doc_text:
            header_block = doc_text.split("\n## ", 1)[0].strip()
        elif not doc_text.lstrip().startswith("## "):
            header_block = doc_text.strip()
    if not server_doc.is_file() or not header_block.strip():
        extra_tools = sorted(discovered_bins.keys())
        if backend == "local":
            auto_probe_local_environment(server_doc, extra_tools=extra_tools)
        elif bridge is not None and ws_info is not None:
            auto_probe_lrw_environment(bridge, ws_info, server_doc, extra_tools=extra_tools)
        return
    _merge_probed_section_into_doc(server_doc, header_block, discovered_bins, [], [], [])
    print(f"[环境自维护] 已直接沉淀工程师实测路径 {len(discovered_bins)} 项至: {server_doc.name}")
