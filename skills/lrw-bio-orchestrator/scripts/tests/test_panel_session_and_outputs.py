"""测试侧边栏架构主体高亮（无连线动画）、可后退同项目切换、毫秒级内联文件预览、GFM表格渲染、去 smoke_test 及 Verkko/自写脚本四要素语义提取。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

_SCRIPTS_DIR = Path(__file__).resolve().parents[1]
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import bio_panel_mcp
from daemon_lib import core, panel_disk_cache


class TestPanelSessionAndAgentOutputs(unittest.TestCase):
    def test_bundled_ui_subject_highlight_static_lines_reversible_switch_and_gfm_tables(self) -> None:
        client_js = (_SCRIPTS_DIR.parent / "ui" / "bio_panel_client.js").read_text(encoding="utf-8")
        bundled_html = (_SCRIPTS_DIR.parent / "ui" / "bio_panel.html").read_text(encoding="utf-8")

        # 1. Top-right Live indicator is purely static display (no #btn-live button)
        self.assertNotIn('id="btn-live"', client_js)
        self.assertNotIn('id="btn-live"', bundled_html)
        self.assertIn('class="live-indicator"', client_js)
        self.assertIn("pointer-events: none", bundled_html)

        # 2. Zero animated flow lines (flowDash / edge-active removed); highlight strictly on subject cards
        self.assertNotIn("edge-active", client_js)
        self.assertNotIn("flowDash", bundled_html)
        self.assertIn("isSubjectActiveRunning", client_js)
        self.assertIn("subj-live-dot", client_js)
        self.assertIn("M 140 228 L 140 266", client_js)
        self.assertIn("M 378 310 L 262 310", client_js)

        # 3. Reversible project switcher ('← 切换项目'), GFM pipe table renderer, and inline file preview
        self.assertIn("btn-toggle-proj-picker", client_js)
        self.assertIn("← 切换项目", client_js)
        self.assertIn("isTableSeparatorRow", client_js)
        self.assertIn("md-tbl", bundled_html)
        self.assertIn("panel_read_file", client_js)
        self.assertIn('data-agent-pane="model"', client_js)
        self.assertIn('data-agent-pane="output"', client_js)

        # 4. Distinct 2-3 char role output labels, default output pane on click, and interactive status filter pills
        for lbl in ("蓝图", "评议", "代码", "核验", "简报", "归档", "图稿"):
            self.assertIn(lbl, client_js)
            self.assertIn(lbl, bundled_html)
        self.assertIn('agentPaneMode: "output"', client_js)
        self.assertIn('data-map-filter="running"', client_js)
        self.assertIn('data-map-filter="not_started"', client_js)
        self.assertIn('data-map-filter="completed"', client_js)
        self.assertIn('data-map-filter="error"', client_js)
        self.assertIn("kpi-pill-on", bundled_html)

        # 5. Zero-lag Frame-0 boot snapshot, autoResize: false, webMcpBridge: false, and zero SVG <feDropShadow> filters
        self.assertIn("__LRW_BOOT_SNAP__", client_js)
        self.assertIn("autoResize: false", client_js)
        self.assertIn("webMcpBridge: false", client_js)
        self.assertNotIn("feDropShadow", client_js)
        self.assertNotIn("feDropShadow", bundled_html)
        self.assertNotIn("1500", client_js.split("app.connect()")[1])

    def test_verkko_array_command_semantic_scripts_no_smoke_and_inline_file_preview(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            reg_file = root / "registry.json"
            ag_cfg_file = root / "agents_cfg.json"
            brain_dir = root / "brain"

            shared_ws = root / "shared_workspace"
            shared_ws.mkdir(parents=True)
            core.write_text_utf8_lf(shared_ws / "PROJECT_MAP.md", "# Shared Workspace\n## 1. 目标\n测试同项目隔离与 Verkko 解析。\n")
            lrw_tasks = shared_ws / "lrw_tasks"

            t_vk = lrw_tasks / "20270101_t2t_01b_verkko"
            (t_vk / "scripts").mkdir(parents=True)
            (t_vk / "state").mkdir(parents=True)
            (t_vk / "figures").mkdir(parents=True)
            core.write_text_utf8_lf(t_vk / "01_spec.md", "# 01_spec\n- BACKEND: lrw\n- WORKSPACE: T2T\nVerkko T2T 组装规格书。\n")
            core.write_text_utf8_lf(t_vk / "state" / "smoke_test.md", "STATUS: PASS\n内部冒烟记录不应展示在工程师产出中。\n")
            core.write_text_utf8_lf(t_vk / "scripts" / "commands.txt", "/usr/bin/bash ./scripts/run.sh hPG\n")
            core.write_text_utf8_lf(
                t_vk / "scripts" / "run.sh",
                '#!/usr/bin/env bash\n'
                'VERKKO_BIN="/opt/pixi/envs/verkko/bin/verkko"\n'
                'PYTHON_BIN="/opt/pixi/envs/core/bin/python3"\n'
                'THREADS=64\n'
                'THREADS_PER_JOB=64\n'
                'MIN_UL_LEN=10000\n'
                'HIFI_COV=25\n'
                'TELO_MOTIF="CCCTAA"\n'
                'KMER_SIZE=31\n'
                'UL_NOMEF_FQ="/data/hPG.ul.noMEF.fastq.gz"\n'
                'UL_FILTERED="$OUT/hPG.ul_ge10k.fastq.gz"\n'
                'UL_STATS="$OUT/hPG_ul_filter_stats.tsv"\n'
                'HIFI_LINK="$OUT/hPG.hifi-corrected.fasta.gz"\n'
                '# Step 1: UL >= 10kb filter\n'
                '"$PYTHON_BIN" "$SCRIPT_DIR/filter_ul_stats.py" hPG "$UL_NOMEF_FQ" "$UL_FILTERED" "$UL_STATS" "$MIN_UL_LEN"\n'
                'VERKKO_CMD=(\n'
                '  "$VERKKO_BIN"\n'
                '  -d "$VERKKO_DIR"\n'
                '  --haploid\n'
                '  --no-correction\n'
                '  --hifi-coverage "$HIFI_COV"\n'
                '  --telomere-motif "$TELO_MOTIF"\n'
                '  --hifi "$HIFI_LINK"\n'
                '  --nano "$UL_FILTERED"\n'
                '  --local-cpus "$THREADS_PER_JOB"\n'
                '  --sto-run 4 8 4\n'
                ')\n'
                '"${VERKKO_CMD[@]}"\n'
                '"$PYTHON_BIN" "$SCRIPT_DIR/qc_verkko.py" hPG "$VERKKO_ASM"\n',
            )
            core.write_text_utf8_lf(
                t_vk / "scripts" / "filter_ul_stats.py",
                'import subprocess, sys\n'
                'def compute_n50(xs): return 0\n'
                'in_fq = sys.argv[2]\n'
                'out_fq_gz = sys.argv[3]\n'
                'out_stats = sys.argv[4]\n'
                'min_len = int(sys.argv[5])\n'
                'subprocess.Popen(["igzip", "-dc", in_fq])\n'
                'before_reads = 0; after_reads = 0\n',
            )
            core.write_text_utf8_lf(
                t_vk / "scripts" / "qc_verkko.py",
                'import re, subprocess\n'
                'END_WIN = 10000\n'
                'TELO_FWD_RE = re.compile(r"(?:TTAGGG){5,}")\n'
                'def calc_merqury_qv(u, t, k): return "65.0"\n'
                'def compute_yak_qv(): pass\n'
                'def run_single_blast(): pass\n'
                'metrics = {"total_bp": 1, "n50": 2, "n_t2t_contigs": 3}\n'
                'out = "hPG_asm_benchmark.tsv"\n',
            )
            core.write_text_utf8_lf(t_vk / "state" / "review_code.md", "STATUS: APPROVED\n- 核验通过。\n")
            core.write_text_utf8_lf(t_vk / "state" / "daemon.lock", json.dumps({"pid": os.getpid()}))

            # Second separate project in another conversation
            proj2 = root / "other_proj_phylo"
            t_ph = proj2 / "20261231_phylo_s2"
            (t_ph / "state").mkdir(parents=True)
            core.write_text_utf8_lf(t_ph / "01_spec.md", "# Phylo spec\n演化选择压力分析。\n")

            c1 = brain_dir / "conv-t2t" / ".system_generated" / "logs"
            c1.mkdir(parents=True)
            esc_vk = str(t_vk.resolve()).replace("\\", "\\\\\\\\")
            core.write_text_utf8_lf(
                c1 / "transcript.jsonl",
                json.dumps({"step_index": 0, "source": "USER_EXPLICIT", "content": "跑 Verkko"}) + "\n"
                + json.dumps({"step_index": 1, "source": "MODEL", "status": "RUNNING", "content": f'daemon_runner.py run \\"{esc_vk}\\"'}) + "\n",
            )

            c2 = brain_dir / "conv-phylo" / ".system_generated" / "logs"
            c2.mkdir(parents=True)
            core.write_text_utf8_lf(
                c2 / "transcript.jsonl",
                json.dumps({"step_index": 0, "source": "USER_EXPLICIT", "content": f"启动 {t_ph.as_posix()}"}) + "\n",
            )

            time.sleep(0.03)
            c_empty = brain_dir / "conv-empty" / ".system_generated" / "logs"
            c_empty.mkdir(parents=True)
            core.write_text_utf8_lf(
                c_empty / "transcript.jsonl",
                json.dumps({"step_index": 0, "source": "USER_EXPLICIT", "content": "普通闲聊无任务"}) + "\n",
            )

            with mock.patch.dict(
                "os.environ",
                {
                    "LRW_BIO_TASK_REGISTRY": str(reg_file),
                    "LRW_BIO_AGENT_CONFIG": str(ag_cfg_file),
                    "LRW_BIO_BRAIN_DIR": str(brain_dir),
                    "ANTIGRAVITY_ROOT_CONVERSATION_ID": "",
                    "ANTIGRAVITY_CONVERSATION_ID": "",
                    "ANTIGRAVITY_SOURCE_METADATA": "",
                    "LRW_BIO_CONVERSATION_ID": "",
                },
                clear=False,
            ):
                srv = bio_panel_mcp.BioPanelMcpServer(data_dir=root / "pdata")
                snap = srv.dispatch_tool_call("open_bio_panel", {})["structuredContent"]
                self.assertEqual(snap["conversation_id"], "conv-t2t")
                # Strictly single-project tasks (no cross-project mixing)
                self.assertEqual([t["name"] for t in snap["tasks"]], ["20270101_t2t_01b_verkko"])

                # Even after manually selecting conv-phylo, manual_switch=True keeps candidate_sessions so user can switch back!
                snap_sw = srv.dispatch_tool_call(
                    "panel_list_tasks",
                    {"conversation_id": "conv-phylo", "manual_switch": True},
                )["structuredContent"]
                self.assertEqual([t["name"] for t in snap_sw["tasks"]], ["20261231_phylo_s2"])
                self.assertEqual(len(snap_sw["candidate_sessions"]), 2)

                # Core command is verkko (NOT python3 filter_ul_stats.py!), with --local-cpus 64 (not 64_PER_JOB)
                cv = snap["selected"]["code_view"]
                self.assertEqual(len(cv["core_commands"]), 1)
                cc = cv["core_commands"][0]
                self.assertEqual(cc["tool"], "verkko")
                self.assertIn("T2T", cc["purpose"])
                self.assertIn("HiFi", cc["inputs"])
                self.assertIn("ONT UL", cc["inputs"])
                self.assertIn("--local-cpus 64", cc["command"])
                self.assertNotIn("64_PER_JOB", cc["command"])
                self.assertNotIn("filter_ul_stats.py", cc["command"])

                # Custom scripts have 4 semantic fields and zero generic boilerplate
                by_cs = {x["label"]: x for x in cv["custom_scripts"]}
                self.assertIn("10000 bp", by_cs["scripts/filter_ul_stats.py"]["purpose"])
                self.assertIn("igzip -dc", by_cs["scripts/filter_ul_stats.py"]["method"])
                self.assertIn("meryl", by_cs["scripts/qc_verkko.py"]["method"])
                self.assertIn("k=31", by_cs["scripts/qc_verkko.py"]["method"])

                # Engineer outputs NEVER include smoke_test.md
                eng_out = snap["selected"]["agent_outputs"]["engineer"]
                eng_file_labels = [f["label"] for f in eng_out["files"]]
                eng_sec_titles = [s["title"] for s in eng_out["sections"]]
                self.assertNotIn("smoke_test.md", eng_file_labels)
                self.assertFalse(any("smoke_test" in t for t in eng_sec_titles))

                # Fast inline file preview works for same-project file and blocks cross-project file
                ok_prev = srv.dispatch_tool_call(
                    "panel_read_file",
                    {"conversation_id": "conv-t2t", "path": str(t_vk / "scripts" / "filter_ul_stats.py")},
                )
                self.assertFalse(ok_prev.get("isError", False))
                self.assertIn("compute_n50", ok_prev["structuredContent"]["file_preview"]["content"])

                blocked_prev = srv.dispatch_tool_call(
                    "panel_read_file",
                    {"conversation_id": "conv-t2t", "path": str(t_ph / "01_spec.md")},
                )
                self.assertTrue(blocked_prev.get("isError", False))

    def test_persistent_panel_fast_cache_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache_fp = Path(tmp) / "panel_fast_cache.json"
            with mock.patch.dict(
                "os.environ",
                {
                    "LRW_BIO_PANEL_FAST_CACHE": str(cache_fp),
                    "LRW_BIO_TASK_REGISTRY": "",
                    "LRW_BIO_BRAIN_DIR": "",
                },
                clear=False,
            ):
                panel_disk_cache._LOADED = False
                panel_disk_cache._DIRTY = False
                panel_disk_cache._STORE = {"transcripts": {}, "code_views": {}}

                panel_disk_cache.put_disk_transcript_cache("cid1:1:10.0:100:0.0", {"tasks": ["t1"], "has_co_pi": True})
                panel_disk_cache.put_disk_code_view_cache("td1:sha1", {"task_name": "demo_stage", "has_code": True})
                panel_disk_cache.flush_panel_disk_cache()
                self.assertTrue(cache_fp.is_file())

                # Simulate brand-new cold process restart
                panel_disk_cache._LOADED = False
                panel_disk_cache._STORE = {"transcripts": {}, "code_views": {}}
                tr_hit = panel_disk_cache.get_disk_transcript_cache("cid1:1:10.0:100:0.0")
                cv_hit = panel_disk_cache.get_disk_code_view_cache("td1:sha1")
                self.assertIsNotNone(tr_hit)
                self.assertTrue(tr_hit["has_co_pi"])
                self.assertIsNotNone(cv_hit)
                self.assertEqual(cv_hit["task_name"], "demo_stage")

    def test_stdio_mcp_panel_run_brief_overview_and_task_never_pollute_stdout(self) -> None:
        """回归测试：通过真实 stdio 管道调用 panel_run_brief (overview / task) 与 panel_confirm_code 时，
        stdout 严禁混入 '[Agent 唤醒]' 等任何非 JSON-RPC 文本（此前触发 Go JSON 解码 invalid character 'A' 断连）。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            reg_file = root / "registry.json"
            ag_cfg_file = root / "agents_cfg.json"
            brain_dir = root / "brain"

            proj = root / "proj_brief"
            t1 = proj / "01_step_running"
            (t1 / "scripts").mkdir(parents=True)
            (t1 / "state").mkdir(parents=True)
            core.write_text_utf8_lf(t1 / "01_spec.md", "# Spec\n- BACKEND: local\n测试实时状态刷新。\n")
            core.write_text_utf8_lf(t1 / "scripts" / "run.py", "print('hello')\n")
            core.write_text_utf8_lf(
                t1 / "state" / "job_watch.json",
                json.dumps({"phase": "RUNNING", "attempt": 1, "target": {"backend": "local"}}, ensure_ascii=False),
            )
            core.write_text_utf8_lf(t1 / "state" / "daemon.lock", json.dumps({"pid": os.getpid()}))

            c_logs = brain_dir / "conv-brief" / ".system_generated" / "logs"
            c_logs.mkdir(parents=True)
            core.write_text_utf8_lf(
                c_logs / "transcript.jsonl",
                json.dumps({"step_index": 0, "source": "USER_EXPLICIT", "content": f"跑 {t1.as_posix()}"}) + "\n",
            )

            fake_agy = root / "fake_agy.py"
            core.write_text_utf8_lf(
                fake_agy,
                "import sys\n"
                "_ = sys.stdin.read()\n"
                "sys.stdout.write('### 实时运行总结\\n- 当前节点运行正常，已生成阶段汇总表。\\n')\n"
                "sys.stdout.flush()\n",
            )

            env = dict(os.environ)
            env.update(
                {
                    "PYTHONUTF8": "1",
                    "PYTHONIOENCODING": "utf-8",
                    "LRW_BIO_TASK_REGISTRY": str(reg_file),
                    "LRW_BIO_AGENT_CONFIG": str(ag_cfg_file),
                    "LRW_BIO_BRAIN_DIR": str(brain_dir),
                    "AGY_CMD_TEMPLATE": f'"{sys.executable}" "{fake_agy}"',
                }
            )

            mcp_script = _SCRIPTS_DIR / "bio_panel_mcp.py"
            requests = [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "panel_run_brief",
                        "arguments": {
                            "conversation_id": "conv-brief",
                            "scope": "overview",
                            "task_dir": str(t1),
                            "question": "有没有报错？",
                        },
                    },
                },
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "panel_run_brief",
                        "arguments": {
                            "conversation_id": "conv-brief",
                            "scope": "task",
                            "task_dir": str(t1),
                            "question": "单任务进展",
                        },
                    },
                },
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {
                        "name": "panel_confirm_code",
                        "arguments": {
                            "conversation_id": "conv-brief",
                            "task_dir": str(t1),
                            "action": "approve",
                        },
                    },
                },
            ]
            stdin_payload = "\n".join(json.dumps(r, ensure_ascii=False) for r in requests) + "\n"
            proc = subprocess.run(
                [sys.executable, "-u", str(mcp_script), "--data-dir", str(root / "pdata")],
                input=stdin_payload,
                capture_output=True,
                text=True,
                encoding="utf-8",
                env=env,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, msg=f"STDERR:\n{proc.stderr}\nSTDOUT:\n{proc.stdout}")
            stdout_lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
            self.assertEqual(len(stdout_lines), 4, msg=f"Unexpected stdout lines:\n{proc.stdout}")

            by_id: dict[int, dict] = {}
            for ln in stdout_lines:
                parsed = json.loads(ln)  # 每一行必须严格是合法 JSON-RPC 对象，绝无 '[Agent 唤醒]' 混入
                self.assertEqual(parsed.get("jsonrpc"), "2.0")
                by_id[int(parsed["id"])] = parsed

            self.assertFalse(by_id[2]["result"].get("isError", False), msg=str(by_id[2]))
            self.assertIn("实时运行总结", by_id[2]["result"]["structuredContent"]["overview"]["views"]["brief_text"])
            self.assertFalse(by_id[3]["result"].get("isError", False), msg=str(by_id[3]))
            self.assertIn("实时运行总结", by_id[3]["result"]["structuredContent"]["selected"]["brief_text"])
            self.assertFalse(by_id[4]["result"].get("isError", False), msg=str(by_id[4]))

    def test_server_jump_to_map_running_result_category_nav_and_summarized_io(self) -> None:
        client_js = (_SCRIPTS_DIR.parent / "ui" / "bio_panel_client.js").read_text(encoding="utf-8")
        bundled_html = (_SCRIPTS_DIR.parent / "ui" / "bio_panel.html").read_text(encoding="utf-8")

        # 1. Server card click jumps into Global Map filtered to "running" (NOT status tab)
        jump_fn = client_js.split("function jumpFromServerNode()")[1].split("}")[0]
        self.assertIn('state.tab = "map"', jump_fn)
        self.assertIn('state.mapFilter = "running"', jump_fn)
        self.assertNotIn('"status"', jump_fn)

        # 2. Result viewer has in-place status classification & task picker (no forced return to Global Map)
        self.assertIn('data-res-scope="overview"', client_js)
        self.assertIn('data-res-filter="running"', client_js)
        self.assertIn('data-res-filter="completed"', client_js)
        self.assertIn("data-res-task=", client_js)
        self.assertIn("项目总览", bundled_html)

        # 3. Semantic Input/Output summarizer handles variable chains, blastn -subject + > redirect, and multi-call helpers
        from daemon_lib.panel_code_digest import analyze_custom_scripts_semantic, extract_core_tool_commands
        from daemon_lib.state import calc_scripts_sha256

        with tempfile.TemporaryDirectory() as tmp:
            sdir = Path(tmp) / "scripts"
            sdir.mkdir(parents=True)
            core.write_text_utf8_lf(
                sdir / "run.sh",
                '#!/usr/bin/env bash\n'
                'HIFIASM_BIN="/opt/core/bin/hifiasm"\n'
                'BLASTN_BIN="/opt/core/bin/blastn"\n'
                'PYTHON_BIN="/opt/core/bin/python3"\n'
                'PB_EGFP="${PB_EGFP:-/db/PB-eGFP.fa}"\n'
                'MIN_UL_LEN=10000; KMER_SIZE=31; TELO_WINDOW=10000\n'
                'DEFAULT_HIFI="/clean/hPG-haESCs.filt.noMEF.fastq.gz"\n'
                'DEFAULT_UL="/clean/hPG-haESCs.ul.noMEF.fastq.gz"\n'
                'HIFI_NOMEF_FQ="$DEFAULT_HIFI"\n'
                'UL_NOMEF_FQ="$DEFAULT_UL"\n'
                'UL_GE10K_FQ="$OUT/${SP}.ul_ge10k.fastq.gz"\n'
                'ASM_PREFIX="$OUT/${SP}.hifiasm"\n'
                'ASM_FA="$OUT/${SP}.bp.p_ctg.fa"\n'
                'BLAST_EGFP_RAW="$OUT/${SP}_blast_PB-eGFP.tsv"\n'
                'BLAST_EGFP_TMP="${BLAST_EGFP_RAW}.tmp"\n'
                'OUTFMT="6 qseqid sseqid qstart qend sstart send length pident evalue bitscore"\n'
                'HELPERS="$SCRIPT_DIR/qc_helpers.py"\n'
                '"$HIFIASM_BIN" -l0 --hom-cov 38 --telo-m CCCTAA -t "$THREADS" --ul "$UL_GE10K_FQ" -o "$ASM_PREFIX" "$HIFI_NOMEF_FQ"\n'
                '"$BLASTN_BIN" -query "$PB_EGFP" -subject "$ASM_FA" -outfmt "$OUTFMT" > "$BLAST_EGFP_TMP"\n'
                '"$PYTHON_BIN" "$HELPERS" fastq_stats "$SP" pre_filter "$MIN_UL_LEN" "$UL_NOMEF_FQ" igzip "$OUT/${SP}_pre_stats.tsv.tmp"\n'
                '"$PYTHON_BIN" "$HELPERS" asm_qc "$SP" "$TELO_WINDOW" 5 "$OUT/${SP}_basic_qc.tsv" "new_hifiasm=$ASM_FA"\n'
                '"$PYTHON_BIN" "$HELPERS" merge_all "$OUT"\n',
            )
            core.write_text_utf8_lf(
                sdir / "qc_helpers.py",
                '"""Flat, stdlib-only QC, QV, transgene, and flock-locked merge helpers for 01a_hifiasm."""\n'
                'import fcntl, os\n'
                'def atomic_write_text(p, c): pass\n'
                'def main():\n'
                '    row = {"species": "hPG", "min_len_bp": 10000, "reads": 10}\n'
                '    atomic_write_text("asm_benchmark_all.tsv", "")\n'
                '    atomic_write_text("transgene_hits_all.tsv", "")\n'
                '    atomic_write_text("stage1a_hifiasm_report.md", "")\n'
                '    atomic_write_text("verification_pass.tsv", "")\n',
            )
            _, psha = calc_scripts_sha256(sdir)
            cmds, ctx = extract_core_tool_commands(sdir)
            cscripts = analyze_custom_scripts_semantic(sdir, psha, ctx)

            by_tool = {c["tool"]: c for c in cmds}
            self.assertIn("hifiasm", by_tool)
            self.assertIn("去饲养层高精度 HiFi 读段", by_tool["hifiasm"]["inputs"])
            self.assertNotIn("$HIFI_NOMEF_FQ", by_tool["hifiasm"]["inputs"])

            self.assertIn("blastn", by_tool)
            self.assertIn("外源转基因/载体质粒序列", by_tool["blastn"]["inputs"])
            self.assertIn("待检目标组装序列 (<样本>.bp.p_ctg.fa)", by_tool["blastn"]["inputs"])
            self.assertIn("BLAST 同源比对命中明细表", by_tool["blastn"]["outputs"])
            self.assertNotIn("写入任务结果目录对应产出文件", by_tool["blastn"]["outputs"])
            self.assertFalse(any("-subject" in p for p in by_tool["blastn"]["key_params"]))

            qc = cscripts[0]
            self.assertNotIn("Flat, stdlib-only", qc["purpose"])
            self.assertNotIn("读取主流程传入的上游序列或中间结果表", qc["inputs"])
            self.assertIn("ONT UL", qc["inputs"])
            self.assertIn("hifiasm 主组装序列", qc["inputs"])
            self.assertIn("组装连续性", qc["outputs"])
            self.assertIn("自动达标核验表 (verification_pass.tsv)", qc["outputs"])
            self.assertNotIn("min_len_bp", qc["outputs"])


if __name__ == "__main__":
    unittest.main()
