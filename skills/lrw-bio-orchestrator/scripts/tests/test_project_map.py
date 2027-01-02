"""Unit tests for readable method blueprint drafts, script command digests, reconciliation README, and PROJECT_MAP.md."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from daemon_lib import project_map, state, workflow_helpers  # noqa: E402


class TestProjectMapAndReconciliation(unittest.TestCase):
    def test_resolve_project_map_path_layouts(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            proj = Path(td) / "demo_project"
            t1 = proj / "tasks" / "01_qc"
            t2 = proj / "lrw_tasks" / "02_align"
            t3 = proj / "03_direct"
            for d in (t1, t2, t3):
                d.mkdir(parents=True)

            self.assertEqual(project_map.resolve_project_map_path(t1), (proj / "PROJECT_MAP.md").resolve())
            self.assertEqual(project_map.resolve_project_map_path(t2), (proj / "PROJECT_MAP.md").resolve())
            self.assertEqual(project_map.resolve_project_map_path(t3), (proj / "PROJECT_MAP.md").resolve())

            custom = project_map.resolve_project_map_path(t1, spec_meta={"PROJECT_MAP": "docs/CUSTOM_MAP.md"})
            self.assertEqual(custom, (proj / "docs" / "CUSTOM_MAP.md").resolve())

    def test_method_draft_sync_and_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td) / "tasks" / "01_align"
            tdir.mkdir(parents=True)

            stage1 = "STATUS: DEBATE [阶段一：工作内容与前提确认]\n\n1. 请确认物种与样本清单。\n"
            self.assertIsNone(project_map.sync_method_draft_file(tdir, stage1))
            self.assertFalse((tdir / "01_method_draft.md").exists())

            stage2 = (
                "STATUS: DEBATE [阶段二：方法细节确认]\n\n"
                "## 1. 科学目的\n评估跨物种比对率。\n\n"
                "## 3. 逐步流程与预期命令骨架\nStep 1: minimap2 -ax splice\n"
            )
            draft = project_map.sync_method_draft_file(tdir, stage2)
            self.assertEqual(draft, tdir / "01_method_draft.md")
            body = draft.read_text(encoding="utf-8")
            self.assertIn("# 方法蓝图草稿（待确认）：01_align", body)
            self.assertNotIn("STATUS: DEBATE", body)
            self.assertIn("minimap2 -ax splice", body)

            project_map.cleanup_method_draft_file(tdir)
            self.assertFalse((tdir / "01_method_draft.md").exists())

    def test_scripts_digest_and_deterministic_readme_reconciliation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td) / "tasks" / "02_deg"
            scripts_dir = tdir / "scripts"
            scripts_dir.mkdir(parents=True)

            # Build a script longer than 28 lines so both header and body command extraction are exercised
            header_lines = [
                "#!/usr/bin/env bash",
                "set -euo pipefail",
                "SAMTOOLS_BIN=/opt/bio/bin/samtools",
                "THREADS=16",
                "MIN_MAPQ=20",
            ] + [f"# pad {i}" for i in range(25)]
            body_lines = [
                'echo "[INFO] start"',
                '"$SAMTOOLS_BIN" view -@ "$THREADS" -q "$MIN_MAPQ" -b input.bam > results/filtered.bam',
                '"$SAMTOOLS_BIN" flagstat results/filtered.bam > results/flagstat.txt',
            ]
            (scripts_dir / "run.sh").write_text("\n".join(header_lines + body_lines) + "\n", encoding="utf-8", newline="\n")

            digest = project_map.build_executed_scripts_digest(scripts_dir)
            self.assertIn("MIN_MAPQ=20", digest)
            self.assertIn("view -@", digest)
            self.assertNotIn('echo "[INFO] start"', digest)

            audit_text = (
                "STATUS: PASS\n\n"
                "所有输出通过校验。\n\n"
                "=== ARCHIVE_NOTES ===\n"
                "### 实际执行 vs 原方案对账\n"
                "- 与原方案一致（软件、关键参数与步骤无偏差）。\n\n"
                "### 核心结果、清理建议与下一步\n"
                "- [事实] 共保留 12.4M 条高质量比对 reads。\n\n"
                "=== PROJECT_MAP_ENTRY ===\n"
                "```text\n"
                "GOAL: 过滤低质量比对并统计覆盖度\n"
                "METHOD: samtools view (-q 20, 16 threads) + flagstat\n"
                "OUTPUTS: results/filtered.bam, results/flagstat.txt\n"
                "FINDINGS: [事实] 保留 12.4M reads (92.1%)，无离群样本\n"
                "DECISIONS: 无偏差；下一步进入剪接定量\n"
                "```\n"
            )
            notes, entry = project_map.parse_audit_sections(audit_text)
            self.assertIn("实际执行 vs 原方案对账", notes)
            self.assertNotIn("PROJECT_MAP_ENTRY", notes)
            self.assertEqual(entry["GOAL"], "过滤低质量比对并统计覆盖度")
            self.assertIn("samtools view", entry["METHOD"])

            workflow_helpers.build_deterministic_readme(
                task_dir=tdir,
                target={"backend": "local"},
                approved_sha256="abcdef123456",
                receipt={"pid": 999, "work_dir": str(tdir / "workspace")},
                audit_text=audit_text,
                probe_text="results/filtered.bam 1024 B\n=== 2. 详情 ===\n...",
            )
            readme = (tdir / "README.md").read_text(encoding="utf-8")
            self.assertIn("实际执行 vs 原方案对账", readme)
            self.assertIn("核心执行命令摘录", readme)
            self.assertNotIn("PROJECT_MAP_ENTRY", readme)

    def test_project_map_lifecycle_preserves_goal_and_upserts_in_place(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            proj = Path(td) / "hm_project"
            t1 = proj / "tasks" / "01_qc"
            t2 = proj / "tasks" / "02_splice"
            t1.mkdir(parents=True)
            t2.mkdir(parents=True)
            spec1 = t1 / "01_spec.md"
            spec1.write_text(
                "BACKEND: local\nWORKSPACE: local\nPROJECT_MAP: PROJECT_MAP.md\n\n"
                "## 1. 科学目的\n评估原始测序质量与接头残留。\n\n"
                "## 3. 逐步分析流程\n使用 fastp 过滤 Q20 并输出质控表。\n",
                encoding="utf-8",
            )
            meta1 = state.parse_spec_header(spec1)
            self.assertEqual(meta1.get("PROJECT_MAP"), "PROJECT_MAP.md")
            map_path = project_map.resolve_project_map_path(t1, spec_meta=meta1)

            # 1. Start task 1 -> creates map & marks in-progress
            project_map.update_project_map_on_start(t1, spec1, map_path)
            self.assertTrue(map_path.is_file())
            txt = map_path.read_text(encoding="utf-8")
            self.assertIn("| `01_qc` | 🔄 进行中 |", txt)

            # Simulate user editing Section 1 goal
            txt = txt.replace(
                "（首次自动创建，可由研究者或架构师补充为 1～2 句课题总目标）",
                "解析人-猴融合二倍体顺反式剪接调控机制",
            )
            map_path.write_text(txt, encoding="utf-8", newline="\n")

            # 2. Pass task 1 -> updates in-place (no duplicate row) and preserves Section 1
            audit1 = (
                "STATUS: PASS\n=== ARCHIVE_NOTES ===\n通过。\n=== PROJECT_MAP_ENTRY ===\n"
                "GOAL: 原始读段质控\n"
                "METHOD: fastp (Q20, min_len=50)\n"
                "OUTPUTS: results/qc_summary.tsv\n"
                "FINDINGS: [事实] 全部 12 样本 Q30 > 93%\n"
                "DECISIONS: 改用 --detect_adapter_for_pe 适配双端接头\n"
            )
            project_map.update_project_map_on_pass(t1, spec1, audit1, map_path)
            txt2 = map_path.read_text(encoding="utf-8")
            self.assertIn("解析人-猴融合二倍体顺反式剪接调控机制", txt2)
            self.assertEqual(txt2.count("| `01_qc` |"), 1)
            self.assertIn("✅ 已完成", txt2)
            self.assertIn("--detect_adapter_for_pe", txt2)

            # 3. Escalate task 2 -> adds second row cleanly and loads excerpt for architect
            spec2 = t2 / "01_spec.md"
            spec2.write_text("## 1. 科学目的\n定量同源剪接位点。\n", encoding="utf-8")
            project_map.update_project_map_on_escalation(t2, spec2, map_path, "生物学数据异常")
            txt3 = map_path.read_text(encoding="utf-8")
            self.assertEqual(txt3.count("| `01_qc` |"), 1)
            self.assertEqual(txt3.count("| `02_splice` |"), 1)
            self.assertIn("⚠️ 待决策/异常", txt3)
            excerpt = project_map.load_project_map_excerpt(map_path)
            self.assertIn("项目全局地图", excerpt)
            self.assertIn("01_qc", excerpt)

    def test_project_map_next_pivot_and_legacy_map_upgrade(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            proj = Path(td) / "demo_proj"
            t1 = proj / "tasks" / "01_screen"
            t1.mkdir(parents=True)
            spec1 = t1 / "01_spec.md"
            spec1.write_text("## 1. 科学目的\n筛查候选区域。\n", encoding="utf-8")
            map_path = proj / "PROJECT_MAP.md"

            # Simulate an older PROJECT_MAP.md without Section 4 markers
            legacy_map = (
                "# 项目全局地图 (PROJECT_MAP)\n\n"
                "> 最后更新：`2026-12-01T00:00:00Z`\n\n"
                "## 二、阶段总览与进展账\n\n"
                "| 阶段/任务 | 状态 | 科学目标 | 核心方法与关键参数 | 核心产出 | 关键结论（[事实]/[线索]） | 更新日期 |\n"
                "| :--- | :--- | :--- | :--- | :--- | :--- | :--- |\n"
                "<!-- PROJECT_STAGES_START -->\n<!-- PROJECT_STAGES_END -->\n\n"
                "## 三、关键路线决策、偏差与待跟进风险\n"
                "<!-- PROJECT_DECISIONS_START -->\n<!-- PROJECT_DECISIONS_END -->\n"
            )
            map_path.write_text(legacy_map, encoding="utf-8")

            audit_txt = (
                "STATUS: PASS\n=== ARCHIVE_NOTES ===\n完成。\n=== PROJECT_MAP_ENTRY ===\n"
                "GOAL: 筛查候选调控区\n"
                "METHOD: bedtools intersect\n"
                "OUTPUTS: results/candidates.tsv\n"
                "FINDINGS: [事实] 检出 142 个高置信区段\n"
                "DECISIONS: 无\n"
                "NEXT_PIVOT: 亚组 B 出现显著反向富集，下一阶段优先拆解序列组成混杂\n"
            )
            project_map.update_project_map_on_pass(t1, spec1, audit_txt, map_path)
            updated = map_path.read_text(encoding="utf-8")
            self.assertIn("OPEN_QUESTIONS / NEXT_PIVOT", updated)
            self.assertIn("亚组 B 出现显著反向富集", updated)

    def test_cmd_co_pi_subcommand_updates_method_draft_in_place(self) -> None:
        from unittest import mock
        import daemon_runner
        from daemon_lib import commands

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prompts_dir = root / "agents"
            servers_dir = root / "servers"
            prompts_dir.mkdir()
            servers_dir.mkdir()
            (prompts_dir / "bio-architect.md").write_text("# arch\n", encoding="utf-8")
            (prompts_dir / "bio-co-pi.md").write_text("# co-pi\n", encoding="utf-8")
            (servers_dir / "local.md").write_text(
                "# Server Profile: local\n- BACKEND: local\n- AUTO_PROBED_AT: 2026-01-01T00:00:00Z\n",
                encoding="utf-8",
            )

            tdir = root / "tasks" / "01_model"
            tdir.mkdir(parents=True)
            (tdir / "00_request.md").write_text("# Goal\nTest explanatory power.\n", encoding="utf-8")
            (tdir / "01_method_draft.md").write_text(
                "## 1. 科学目的\n检验基因体内部机制。\n\n## 3. 逐步流程与预期命令骨架\nStep 1: python calc.py\n\n## 4. 关键参数决策表\n| p | 0.05 |\n",
                encoding="utf-8",
            )

            parser = daemon_runner.build_arg_parser()
            args = parser.parse_args([
                "--prompts-dir", str(prompts_dir),
                "--servers-dir", str(servers_dir),
                "co-pi", str(tdir), "--backend", "local",
            ])

            with mock.patch("daemon_lib.co_pi.run_agy_agent", return_value="STATUS: APPROVED\n\n### QUESTION\n- 请确认对照组样本阈值\n") as m_agy:
                commands.cmd_co_pi(args)

            self.assertEqual(m_agy.call_count, 1)
            updated_draft = (tdir / "01_method_draft.md").read_text(encoding="utf-8")
            self.assertIn("Co-PI 异构预审结论", updated_draft)
            self.assertIn("请确认对照组样本阈值", updated_draft)
            self.assertTrue((tdir / "state" / "co_pi_review.md").is_file())

    def test_array_failure_diagnostics_catches_nonzero_status_and_missing_subtask_logs(self) -> None:
        from unittest import mock
        from daemon_lib import backends

        bridge = mock.MagicMock()
        run_rel = "._lrworkspace_jobs/run.demo123"
        receipt = {
            "backend": "lrw",
            "handle_type": "scheduler_array",
            "workspace_id": "ws-demo",
            "job_id": "9901",
            "run_relative": run_rel,
            "array_tasks": 3,
        }

        def _fake_call(tool: str, payload: dict[str, object]) -> dict[str, object]:
            if tool == "workspace_diagnose_job":
                jid = str(payload["job_id"])
                if jid == "9901":
                    # Simulates main array job returning succeeded Task 2's stdout while overall state is Failed
                    return {"state": "Failed", "exit_code": 1, "stdout_tail": "Task 2 completed cleanly", "stderr_tail": ""}
                if jid == "9901_1":
                    # Task 1 died of OOM before creating any files in array.0001/{out,err}
                    return {"state": "OutOfMemory", "exit_code": 137, "signatures": ["oom_killed"], "stderr_tail": "oom-kill event"}
                return {"state": "Unknown", "exit_code": 1}
            if tool == "workspace_read_file":
                rp = str(payload["relative_path"])
                if rp.endswith("manifest.tsv"):
                    return {
                        "content": (
                            "task_id\tcommand_start\tcommand_end\tcommand_count\tcommand_file\n"
                            "1\t1\t1\t1\tcmd.0001.sh\n"
                            "2\t2\t2\t1\tcmd.0002.sh\n"
                            "3\t3\t3\t1\tcmd.0003.sh\n"
                        )
                    }
                if rp.endswith("commands.tsv"):
                    return {
                        "content": (
                            "command_index\tsource_line\tcommand_json\n"
                            '1\t1\t"meryl count sample_A"\n'
                            '2\t2\t"meryl count sample_B"\n'
                            '3\t3\t"meryl count sample_C"\n'
                        )
                    }
                if "status.9901-2." in rp:
                    return {"content": "command_index\texit_status\n2\t0\n"}
                if "status.9901-3." in rp:
                    return {"content": "command_index\texit_status\n3\t127\n"}
                if "job.9901-3." in rp and rp.endswith(".err"):
                    return {"content": "meryl: error loading shared libraries"}
                return {"content": ""}
            if tool == "workspace_search_files":
                rp = str(payload["relative_path"])
                if rp.endswith("/out"):
                    # Note: NO status or out file for Task 1! Only Tasks 2 and 3 exist.
                    return {
                        "files": [
                            f"{run_rel}/array.0001/out/status.9901-2.100.tsv",
                            f"{run_rel}/array.0001/out/job.9901-2.100.out",
                            f"{run_rel}/array.0001/out/status.9901-3.100.tsv",
                            f"{run_rel}/array.0001/out/job.9901-3.100.out",
                        ]
                    }
                if rp.endswith("/err"):
                    return {
                        "files": [
                            f"{run_rel}/array.0001/err/job.9901-2.100.err",
                            f"{run_rel}/array.0001/err/job.9901-3.100.err",
                        ]
                    }
            raise AssertionError(f"Unexpected tool call: {tool}({payload})")

        bridge.call_tool.side_effect = _fake_call
        snap = backends.query_lrw_job_once(bridge, receipt)
        self.assertTrue(snap["done"])
        self.assertEqual(snap["exit_code"], 1)
        err_tail = snap["stderr_tail"]
        self.assertIn("nonzero_status_tasks=[3]", err_tail)
        self.assertIn("missing_all_log_tasks=[1]", err_tail)
        self.assertIn("error loading shared libraries", err_tail)
        self.assertIn("OutOfMemory", err_tail)
        self.assertIn("meryl count sample_A", err_tail)


if __name__ == "__main__":
    unittest.main()
