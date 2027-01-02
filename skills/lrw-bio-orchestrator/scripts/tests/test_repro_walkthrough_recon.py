"""Unit tests for 5 reproducibility locks, engineer code walkthrough confirmation (10m fallback), recon, and brief."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import daemon_runner  # noqa: E402
import bio_panel_mcp  # noqa: E402
from daemon_lib import (  # noqa: E402
    agent_config,
    agy_client,
    backends,
    core,
    provenance,
    recon_brief,
    state,
    walkthrough,
    workflow,
    workflow_helpers,
)


def _setup_prompts_and_servers(root: Path) -> tuple[Path, Path]:
    prompts_dir = root / "agents"
    servers_dir = root / "servers"
    prompts_dir.mkdir(parents=True, exist_ok=True)
    servers_dir.mkdir(parents=True, exist_ok=True)
    for fname in (
        "bio-architect.md",
        "bio-co-pi.md",
        "bio-engineer.md",
        "bio-code-reviewer.md",
        "bio-result-auditor.md",
        "bio-visual-designer.md",
    ):
        (prompts_dir / fname).write_text(f"# {fname}\n", encoding="utf-8")
    (servers_dir / "local.md").write_text(
        "# Server Profile: local\n- BACKEND: local\n- AUTO_PROBED_AT: 2026-01-01T00:00:00Z\n\n"
        "## 已验证软件二进制绝对路径\n- python3: /usr/bin/python3\n",
        encoding="utf-8",
    )
    return prompts_dir, servers_dir


class TestReproducibilityHardLocks(unittest.TestCase):
    def test_lock1_and_lock2_stale_detection_provenance_and_viz_tamper_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tdir = root / "task01"
            wdir = tdir / "workspace"
            (tdir / "scripts").mkdir(parents=True)
            (tdir / "state").mkdir(parents=True)
            (wdir / "logs").mkdir(parents=True)
            (wdir / "results" / "figures").mkdir(parents=True)
            (wdir / "results" / "tmp").mkdir(parents=True)

            in_file = root / "input_counts.tsv"
            in_file.write_text("gene_id\tcount\nG1\t10\n", encoding="utf-8")
            (tdir / "scripts" / "run.py").write_text(
                f'PYTHON_BIN = "{sys.executable.replace(chr(92), "/")}"\n'
                f'COUNTS_IN = "{str(in_file).replace(chr(92), "/")}"\n'
                "print('done')\n",
                encoding="utf-8",
            )

            stale_res = wdir / "results" / "old_leftover.tsv"
            stale_res.write_text("a\tb\n1\t2\n", encoding="utf-8")
            old_ts = time.time() - 120.0
            os.utime(stale_res, (old_ts, old_ts))

            marker = wdir / "logs" / "._run_start_marker"
            marker.write_text(f"{time.time():.6f}\n", encoding="utf-8")

            fresh_res = wdir / "results" / "fresh_deg.tsv"
            fresh_res.write_text("gene\tqval\nG1\t0.0012\n", encoding="utf-8")
            (wdir / "results" / "figures" / "fig1.png").write_bytes(b"PNGDATA")
            (wdir / "results" / "tmp" / "step1.done").write_text("ok\n", encoding="utf-8")

            probe_out = tdir / "state" / "probe_summary.txt"
            workflow_helpers.collect_local_probe(wdir, probe_out)
            probe_txt = probe_out.read_text(encoding="utf-8")
            self.assertIn("old_leftover.tsv [STALE_OLDER_THAN_RUN_START]", probe_txt)
            self.assertIn("fresh_deg.tsv", probe_txt)
            self.assertNotIn("fresh_deg.tsv [STALE_OLDER_THAN_RUN_START]", probe_txt)

            provenance.collect_local_provenance_and_hashes(
                task_dir=tdir,
                work_dir=wdir,
                state_dir=tdir / "state",
                approved_sha256="deadbeef1234",
            )
            prov = json.loads((tdir / "state" / "provenance.json").read_text(encoding="utf-8"))
            self.assertEqual(prov["approved_scripts_sha256"], "deadbeef1234")
            self.assertEqual(prov["python_hash_seed"], "42")
            self.assertIn("COUNTS_IN", prov["inputs"])
            self.assertTrue(prov["inputs"]["COUNTS_IN"]["fingerprint"].startswith("sha256:"))
            self.assertIn("results/old_leftover.tsv", prov["stale_results_older_than_run_start"])

            manifest = provenance.parse_results_sha256_tsv(tdir / "state" / "results_sha256.tsv")
            self.assertIn("results/fresh_deg.tsv", manifest)
            self.assertNotIn("results/figures/fig1.png", manifest)
            self.assertNotIn("results/tmp/step1.done", manifest)

            # Viz adding new figure files must pass immutability verification
            (wdir / "results" / "figures" / "fig2.pdf").write_bytes(b"%PDF-1.4")
            target = {"backend": "local", "work_subdir": "workspace"}
            self.assertEqual(
                provenance.verify_results_immutability_after_viz(task_dir=tdir, target=target, state_dir=tdir / "state"),
                [],
            )

            # Viz mutating a verified formal result table must immediately raise SECURITY_ALERT
            fresh_res.write_text("gene\tqval\nG1\t0.9999\n", encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "VIZ_MUTATED_RESULTS"):
                provenance.verify_results_immutability_after_viz(task_dir=tdir, target=target, state_dir=tdir / "state")

    def test_lock3_and_lock4_array_guard_shuffle_seed_and_remote_entry_env(self) -> None:
        self.assertEqual(core.utf8_child_env().get("PYTHONHASHSEED"), "42")
        entry_sh = backends.build_remote_daemon_entry_sh({"run.sh": "abc123"}, "SAMTOOLS_BIN=\"/opt/bin/samtools\"\n", approved_sha256="ff00")
        self.assertIn('export PYTHONHASHSEED="${PYTHONHASHSEED:-42}"', entry_sh)
        self.assertIn("logs/._run_start_marker", entry_sh)
        self.assertIn("[STALE_OLDER_THAN_RUN_START]", entry_sh)
        self.assertIn("logs/provenance.json", entry_sh)
        self.assertIn("logs/results_sha256.tsv", entry_sh)

        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td) / "arr_task"
            (tdir / "scripts").mkdir(parents=True)
            (tdir / "scripts" / "commands.txt").write_text(
                "bash scripts/worker.sh sampleA\nbash scripts/worker.sh sampleB;\n",
                encoding="utf-8",
            )
            (tdir / "scripts" / "worker.sh").write_text("echo ok\n", encoding="utf-8")
            fake_bridge = mock.MagicMock()
            fake_bridge.call_tool.side_effect = lambda name, args: (
                {"job_id": "99001", "batch": {"array_tasks": 2, "run_relative": "._lrworkspace_jobs/run.1"}}
                if name == "workspace_submit"
                else {"ok": True}
            )
            ws_info = {"workspace_id": "ws-1", "name": "hpc_demo", "remote_host": "hpc.local", "scheduler": "slurm"}
            target = {"work_subdir": "tasks/arr_task", "commands_file": "commands.txt", "batch": {"cpu": 4}}
            _, per_sha = state.calc_scripts_sha256(tdir / "scripts")
            backends.launch_lrw_array_job(fake_bridge, ws_info, tdir, target, per_sha)

            write_calls = [c for c in fake_bridge.call_tool.call_args_list if c.args[0] == "workspace_write_file"]
            guard_uploads = [c for c in write_calls if c.args[1].get("relative_path", "").endswith("/._array_guard.sh")]
            self.assertEqual(len(guard_uploads), 1)
            self.assertIn("SECURITY_ABORT", guard_uploads[0].args[1]["content"])

            submit_call = next(c for c in fake_bridge.call_tool.call_args_list if c.args[0] == "workspace_submit")
            sub_payload = submit_call.args[1]
            self.assertEqual(sub_payload["batch"]["shuffle_seed"], 42)
            cmds_sent = sub_payload["commands_text"].strip().splitlines()
            self.assertEqual(len(cmds_sent), 2)
            self.assertTrue(all("PYTHONHASHSEED=42" in ln and "bash ./._array_guard.sh && {" in ln for ln in cmds_sent))

    def test_lock5_archive_number_grounding_check(self) -> None:
        probe = "AUROC=0.8431 | p=1.42e-15 | retained_ratio=0.7625"
        notes_ok = "模型在独立验证集达到 AUROC 0.84（精确 0.8431），保留比例 76.25%，显著性 p = 1.42e-15。"
        res_ok = provenance.verify_archive_numbers_grounding(notes_ok, [probe])
        self.assertEqual(res_ok["ungrounded"], [])
        self.assertGreaterEqual(len(res_ok["grounded"]), 3)

        notes_fake = "AUROC 达到 0.9718，富集显著性 p = 3.88e-29。"
        res_fake = provenance.verify_archive_numbers_grounding(notes_fake, [probe])
        self.assertIn("0.9718", res_fake["ungrounded"])
        self.assertIn("3.88e-29", res_fake["ungrounded"])


class TestWalkthroughConfirmationAndIncrementalSha(unittest.TestCase):
    def test_default_timeout_is_600s_and_full_then_incremental_skip_locked_sha(self) -> None:
        self.assertEqual(core.DEFAULT_CODE_CONFIRM_TIMEOUT_SEC, 600)
        parser = daemon_runner.build_arg_parser()
        parsed = parser.parse_args(["run", "tasks/demo"])
        self.assertEqual(parsed.confirm_timeout, 600.0)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prompts_dir, servers_dir = _setup_prompts_and_servers(root)
            tdir = root / "t_wt"
            (tdir / "scripts").mkdir(parents=True)
            (tdir / "state").mkdir(parents=True)
            (tdir / "01_spec.md").write_text("- BACKEND: local\n## 1. Goal\n", encoding="utf-8")
            (tdir / "scripts" / "step1_keep.py").write_text("KEEP_A = 100\n", encoding="utf-8")
            (tdir / "scripts" / "run.py").write_text("THRESH = 0.05\n", encoding="utf-8")
            (tdir / "state" / "smoke_test.md").write_text("STATUS: PASS\n", encoding="utf-8")

            # Case 1: Round 1 full walkthrough -> user approves -> Reviewer REJECTS run.py ->
            # Round 2 Engineer modifies ONLY run.py -> incremental walkthrough skips step1_keep.py ->
            # 10m timeout triggers Architect auto-confirm -> Reviewer APPROVES -> zero extra confirm!
            args = parser.parse_args([
                "--prompts-dir", str(prompts_dir),
                "--servers-dir", str(servers_dir),
                "run", str(tdir), "--backend", "local", "--dry-run", "--confirm-timeout", "0.01",
            ])

            walkthrough_snapshots: list[str] = []
            arch_confirm_calls = 0
            rev_calls = 0
            eng_calls = 0

            def _fake_agy(**kwargs: object) -> str:
                nonlocal arch_confirm_calls, rev_calls, eng_calls
                role = kwargs["role"]
                if role == "engineer":
                    eng_calls += 1
                    if eng_calls == 1:
                        # Pre-stage immediate user approval signal for Round 1
                        comb_sha, _ = state.calc_scripts_sha256(tdir / "scripts")
                        walkthrough.write_confirm_response_signal(tdir, action="approve", target_sha256=comb_sha)
                    elif eng_calls == 2:
                        # Modify ONLY run.py; leave step1_keep.py untouched! Do NOT send user signal so 10m fallback triggers!
                        (tdir / "scripts" / "run.py").write_text("THRESH = 0.01\n", encoding="utf-8")
                    return "ok"
                if role == "code_reviewer":
                    rev_calls += 1
                    walkthrough_snapshots.append((tdir / walkthrough.WALKTHROUGH_FILENAME).read_text(encoding="utf-8"))
                    out_f = kwargs["expected_output_file"]
                    assert isinstance(out_f, Path)
                    if rev_calls == 1:
                        out_f.write_text("STATUS: REJECTED\nAdjust THRESH to 0.01 in run.py\n", encoding="utf-8")
                        return "STATUS: REJECTED\n"
                    out_f.write_text("STATUS: APPROVED\n", encoding="utf-8")
                    return "STATUS: APPROVED\n"
                if role == "architect_confirm":
                    arch_confirm_calls += 1
                    out_f = kwargs["expected_output_file"]
                    assert isinstance(out_f, Path)
                    out_f.write_text("STATUS: APPROVED\nAligned with 01_spec.md.\n", encoding="utf-8")
                    return "STATUS: APPROVED\n"
                raise AssertionError(f"Unexpected role: {role}")

            with (
                mock.patch.object(workflow, "run_agy_agent", side_effect=_fake_agy),
                mock.patch.object(workflow, "check_engineer_smoke_test", return_value=("pass", None)),
            ):
                workflow.execute_workflow(tdir, args, is_resume=False)

            self.assertEqual(eng_calls, 2)
            self.assertEqual(rev_calls, 2)
            self.assertEqual(arch_confirm_calls, 1)
            self.assertEqual(len(walkthrough_snapshots), 2)

            # Round 1: full walkthrough with mandatory fixed 10-min notice
            wt_r1 = walkthrough_snapshots[0]
            self.assertIn("工程师代码实现方案与代表性逻辑确认", wt_r1)
            self.assertIn("KEEP_A = 100", wt_r1)
            self.assertIn(walkthrough.WALKTHROUGH_WAIT_NOTICE, wt_r1)

            # Round 2: incremental walkthrough omits unchanged SHA-locked step1_keep.py body and shows diff of run.py + fixed notice
            wt_r2 = walkthrough_snapshots[1]
            self.assertIn("工程师代码方案增量确认", wt_r2)
            self.assertIn("已确认并固定 SHA（本次未改动，无需重复展示）", wt_r2)
            self.assertIn("`scripts/step1_keep.py`", wt_r2)
            self.assertNotIn("KEEP_A = 100", wt_r2)
            self.assertIn("+THRESH = 0.01", wt_r2)
            self.assertIn(walkthrough.WALKTHROUGH_WAIT_NOTICE, wt_r2)

            w_final = state.load_watch_state(tdir)
            self.assertEqual(w_final["phase"], "APPROVED")
            self.assertEqual(len(w_final["code_confirm_history"]), 2)
            self.assertEqual(w_final["code_confirm_history"][0]["by"], "user")
            self.assertEqual(w_final["code_confirm_history"][1]["by"], "architect_timeout_10m")

    def test_pause_on_walkthrough_and_confirm_code_cli_resume(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prompts_dir, servers_dir = _setup_prompts_and_servers(root)
            tdir = root / "t_pause"
            (tdir / "scripts").mkdir(parents=True)
            (tdir / "state").mkdir(parents=True)
            (tdir / "01_spec.md").write_text("- BACKEND: local\n## 1. Goal\n", encoding="utf-8")
            (tdir / "scripts" / "run.py").write_text("X = 1\n", encoding="utf-8")
            (tdir / "state" / "smoke_test.md").write_text("STATUS: PASS\n", encoding="utf-8")

            parser = daemon_runner.build_arg_parser()
            args_pause = parser.parse_args([
                "--prompts-dir", str(prompts_dir),
                "--servers-dir", str(servers_dir),
                "run", str(tdir), "--backend", "local", "--dry-run", "--pause-on-walkthrough",
            ])
            eng_calls = 0
            rev_calls = 0

            def _fake_agy(**kwargs: object) -> str:
                nonlocal eng_calls, rev_calls
                if kwargs["role"] == "engineer":
                    eng_calls += 1
                    return "ok"
                if kwargs["role"] == "code_reviewer":
                    rev_calls += 1
                    out_f = kwargs["expected_output_file"]
                    assert isinstance(out_f, Path)
                    out_f.write_text("STATUS: APPROVED\n", encoding="utf-8")
                    return "STATUS: APPROVED\n"
                raise AssertionError(f"Unexpected role: {kwargs['role']}")

            with (
                mock.patch.object(workflow, "run_agy_agent", side_effect=_fake_agy),
                mock.patch.object(workflow, "check_engineer_smoke_test", return_value=("pass", None)),
            ):
                workflow.execute_workflow(tdir, args_pause, is_resume=False)

            self.assertEqual(eng_calls, 1)
            self.assertEqual(rev_calls, 0)
            self.assertEqual(state.load_watch_state(tdir)["phase"], "WAITING_CODE_CONFIRM")
            self.assertTrue((tdir / walkthrough.WALKTHROUGH_FILENAME).is_file())

            # User approves via confirm-code --approve --resume -> skips re-running engineer, runs code_reviewer once, locks SHA!
            args_confirm = parser.parse_args([
                "--prompts-dir", str(prompts_dir),
                "--servers-dir", str(servers_dir),
                "confirm-code", str(tdir), "--approve", "--resume", "--backend", "local", "--dry-run",
            ])
            with (
                mock.patch.object(workflow, "run_agy_agent", side_effect=_fake_agy),
                mock.patch.object(workflow, "check_engineer_smoke_test", return_value=("pass", None)),
            ):
                walkthrough.cmd_confirm_code(args_confirm)

            self.assertEqual(eng_calls, 1)  # Engineer was NOT re-invoked!
            self.assertEqual(rev_calls, 1)
            self.assertEqual(state.load_watch_state(tdir)["phase"], "APPROVED")


class TestEngineerReconAndLowCostBrief(unittest.TestCase):
    def test_readonly_recon_guard_need_data_recon_and_brief(self) -> None:
        self.assertTrue(recon_brief.is_safe_readonly_recon_sh("ls -lh /data/raw && gzip -dc /data/raw/a.tsv.gz | head -n 5"))
        self.assertFalse(recon_brief.is_safe_readonly_recon_sh("rm -rf /data/raw/tmp"))
        self.assertFalse(recon_brief.is_safe_readonly_recon_sh("head -n 5 a.tsv > b.tsv"))
        self.assertFalse(recon_brief.is_safe_readonly_recon_sh("sbatch job.sh"))

        parsed = recon_brief.parse_need_data_recon("NEED_DATA_RECON:\nPATHS: /data/a, /data/b\nQUESTIONS: check gene_id version\n")
        self.assertEqual(parsed, (["/data/a", "/data/b"], "check gene_id version"))

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prompts_dir, servers_dir = _setup_prompts_and_servers(root)
            raw_dir = root / "upstream_data"
            raw_dir.mkdir()
            (raw_dir / "matrix.tsv").write_text("gene_id\ts1\ts2\nENSG0001.15\t12\t34\n", encoding="utf-8")

            tdir = root / "t_recon"
            tdir.mkdir()
            (tdir / "00_request.md").write_text(f"Analyze {raw_dir}\n", encoding="utf-8")

            seen_calls: list[dict[str, object]] = []

            def _fake_recon_agy(**kwargs: object) -> str:
                seen_calls.append(dict(kwargs))
                out_f = kwargs.get("expected_output_file")
                assert isinstance(out_f, Path)
                if kwargs["role"] == "engineer_recon":
                    txt = "# Recon\n- matrix.tsv header: `gene_id\\ts1\\ts2` (Ensembl with .15 suffix)\n"
                    out_f.write_text(txt, encoding="utf-8")
                    return txt
                if kwargs["role"] == "result_briefer":
                    txt = "目前已产出差异表达汇总，核心基因显著上调，无异常报错。"
                    out_f.write_text(txt, encoding="utf-8")
                    return txt
                return "ok"

            parser = daemon_runner.build_arg_parser()
            rc_args = parser.parse_args([
                "--prompts-dir", str(prompts_dir),
                "recon", str(tdir), "--backend", "local", "--paths", str(raw_dir), "-q", "check ID suffix",
            ])
            with mock.patch.object(recon_brief, "run_agy_agent", side_effect=_fake_recon_agy):
                recon_brief.cmd_recon(rc_args)

            self.assertEqual(seen_calls[0]["role"], "engineer_recon")
            self.assertEqual(seen_calls[0]["thinking"], "medium")
            self.assertEqual(seen_calls[0]["session_key"], "engineer")
            self.assertIn("ENSG0001.15", str(seen_calls[0]["instruction"]))
            self.assertTrue((tdir / "state" / "data_recon.md").is_file())

            br_args = parser.parse_args([
                "--prompts-dir", str(prompts_dir),
                "--servers-dir", str(servers_dir),
                "brief", str(tdir), "-q", "关键发现是什么",
            ])
            with mock.patch.object(recon_brief, "run_agy_agent", side_effect=_fake_recon_agy):
                recon_brief.cmd_brief(br_args)

            self.assertEqual(seen_calls[1]["role"], "result_briefer")
            self.assertEqual(seen_calls[1]["thinking"], "low")
            self.assertTrue((tdir / "state" / "latest_brief.md").is_file())


class TestBioPanelMcpApp(unittest.TestCase):
    def test_mcp_app_manifest_visibility_html_resource_and_app_actions(self) -> None:
        tools = bio_panel_mcp.get_mcp_tools_manifest()
        by_name = {t["name"]: t for t in tools}
        self.assertIn("open_bio_panel", by_name)
        entry_meta = by_name["open_bio_panel"]["_meta"]
        self.assertEqual(entry_meta["ui"]["resourceUri"], "ui://lrw-bio/panel.html")
        ep_types = {ep["type"] for ep in entry_meta["com.google.antigravity/ui"]["entrypoints"]}
        self.assertEqual(ep_types, {"aux_pane"})

        # All 6 interactive action tools must be strictly app-only (0 model context tokens)
        for app_tool in (
            "panel_list_tasks",
            "panel_get_task",
            "panel_run_brief",
            "panel_confirm_code",
            "panel_set_agent_model",
            "panel_open_html_report",
        ):
            self.assertEqual(by_name[app_tool]["_meta"]["ui"]["visibility"], ["app"])

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            reg_file = root / "registry.json"
            ag_cfg_file = root / "agent_models.json"
            data_dir = root / "plugin_data"
            proj_dir = root / "proj_demo"
            task_dir = proj_dir / "01_stage"
            (task_dir / "scripts").mkdir(parents=True)
            (task_dir / "state").mkdir(parents=True)
            (proj_dir / "PROJECT_MAP.md").write_text("# 项目全局地图\n- 核心结论 A\n", encoding="utf-8")
            (task_dir / "01_spec.md").write_text("- BACKEND: local\n## 1. Goal\n", encoding="utf-8")
            (task_dir / "scripts" / "run.py").write_text("print('hi')\n", encoding="utf-8")
            (task_dir / walkthrough.WALKTHROUGH_FILENAME).write_text(
                f"# Walkthrough\n\n> {walkthrough.WALKTHROUGH_WAIT_NOTICE}\n",
                encoding="utf-8",
            )

            with mock.patch.dict(
                "os.environ",
                {"LRW_BIO_TASK_REGISTRY": str(reg_file), "LRW_BIO_AGENT_CONFIG": str(ag_cfg_file)},
                clear=False,
            ):
                state.save_watch_state(task_dir, {
                    "phase": "WAITING_CODE_CONFIRM",
                    "attempt": 1,
                    "pending_confirm_since": core.now_iso(),
                    "target": {"backend": "local", "workspace": "local"},
                })
                srv = bio_panel_mcp.BioPanelMcpServer(data_dir=data_dir)
                html_text = srv._load_html()
                self.assertIn("<!doctype html>", html_text.lower())
                self.assertLess(len(html_text.encode("utf-8")), 10 * 1024 * 1024)

                # Entrypoint called with empty {} auto-discovers registered task, 7-stage pipeline & 7-agent roster
                res_open = srv.dispatch_tool_call("open_bio_panel", {})
                self.assertFalse(res_open.get("isError", False))
                snap = res_open["structuredContent"]
                self.assertEqual(len(snap["tasks"]), 1)
                self.assertEqual(snap["selected"]["name"], "01_stage")
                self.assertTrue(snap["selected"]["waiting_confirm"])
                self.assertEqual(snap["pipeline"]["current_stage_index"], 3)
                self.assertEqual(snap["pipeline"]["tone"], "needs_you")
                self.assertEqual(len(snap["agent_system"]["roster"]), 7)

                # Click agent in Swarm panel to switch model & thinking strength (respects explicit Helium High & Carbon clamp)
                res_set = srv.dispatch_tool_call(
                    "panel_set_agent_model",
                    {
                        "agent_key": "code_reviewer",
                        "model": "helium",
                        "thinking": "high",
                        "scope": "global",
                        "task_dir": str(task_dir),
                    },
                )
                self.assertFalse(res_set.get("isError", False))
                roster_after = {a["key"]: a for a in res_set["structuredContent"]["agent_system"]["roster"]}
                self.assertEqual(roster_after["code_reviewer"]["resolved_cli_model"], "gemini-helium-high")
                self.assertEqual(roster_after["code_reviewer"]["override_scope"], "global")
                # Engineer (helium) == Code Reviewer (helium) triggers non-blocking heterogeneity hint
                self.assertTrue(any("同源盲区" in w for w in res_set["structuredContent"]["agent_system"]["warnings"]))

                # Carbon + xhigh automatically clamps to supported high tier
                srv.dispatch_tool_call(
                    "panel_set_agent_model",
                    {"agent_key": "result_auditor", "model": "carbon", "thinking": "xhigh", "scope": "task", "task_dir": str(task_dir)},
                )
                eff_m, eff_t, has_ov = agent_config.resolve_role_model_and_thinking("result_auditor", "neon", "high", task_dir)
                self.assertEqual((eff_m, eff_t, has_ov), ("carbon", "high", True))

                # Activity telemetry records runs & elapsed_sec for live graph node pulsing
                agent_config.record_agent_activity(
                    task_dir,
                    role="code_reviewer",
                    status="done",
                    resolved_model="gemini-helium-high",
                    thinking="high",
                    elapsed_sec=4.2,
                )
                snap_act = srv.dispatch_tool_call("panel_get_task", {"task_dir": str(task_dir)})["structuredContent"]
                rev_entry = next(a for a in snap_act["agent_system"]["roster"] if a["key"] == "code_reviewer")
                self.assertEqual(rev_entry["status"], "done")
                self.assertEqual(rev_entry["runs"], 1)
                self.assertEqual(rev_entry["elapsed_sec"], 4.2)

                # Reset all overrides
                res_rst = srv.dispatch_tool_call(
                    "panel_set_agent_model",
                    {"agent_key": "all", "scope": "global", "reset": True, "task_dir": str(task_dir)},
                )
                self.assertFalse(res_rst.get("isError", False))

                # Simulate live daemon lock PID -> panel_confirm_code writes signal directly without spawning subprocess
                (task_dir / "state" / "daemon.lock").write_text(
                    json.dumps({"pid": os.getpid(), "acquired_at": core.now_iso()}),
                    encoding="utf-8",
                )
                res_conf = srv.dispatch_tool_call(
                    "panel_confirm_code",
                    {"task_dir": str(task_dir), "action": "approve"},
                )
                self.assertFalse(res_conf.get("isError", False))
                sig_p = task_dir / "state" / walkthrough.CONFIRM_RESPONSE_FILENAME
                self.assertTrue(sig_p.is_file())
                self.assertEqual(json.loads(sig_p.read_text(encoding="utf-8"))["action"], "approve")

    def test_session_strict_isolation_master_detail_copi_and_three_views(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            reg_file = root / "registry.json"
            ag_cfg_file = root / "agent_models.json"
            brain_dir = root / "brain"

            # Conversation Alpha owns a 4-stage project covering all 4 status buckets:
            # running (02_deg_model), not_started (03_unstarted), completed (01_qc_curation), error (04_broken)
            proj_a = root / "proj_alpha"
            t_a1 = proj_a / "01_qc_curation"
            t_a2 = proj_a / "02_deg_model"
            t_a3 = proj_a / "03_unstarted"
            t_a4 = proj_a / "04_broken"
            for t in (t_a1, t_a2, t_a3, t_a4):
                (t / "scripts").mkdir(parents=True)
                (t / "state").mkdir(parents=True)
            (proj_a / "PROJECT_MAP.md").write_text(
                "# 项目全局地图\n## 1. 核心科学问题与总体目标\n解析跨物种顺反调控分化机制。\n",
                encoding="utf-8",
            )
            (proj_a / "docs").mkdir()
            (proj_a / "docs" / "final_present.html").write_text("<!doctype html><html><body>Report</body></html>", encoding="utf-8")

            (t_a1 / "01_spec.md").write_text("- BACKEND: lrw\n- WORKSPACE: clusterA\n## 1. Goal\n完成样本质控清洗。\n", encoding="utf-8")
            (t_a1 / "scripts" / "commands.txt").write_text("/usr/bin/bash ./scripts/run.sh mPG\n", encoding="utf-8")
            (t_a1 / "scripts" / "run.sh").write_text(
                '#!/usr/bin/env bash\n'
                'HIFIASM_BIN="/share/soft/bin/hifiasm"\n'
                'HELPERS="scripts/filter_qc.py"\n'
                'if ! "$HIFIASM_BIN" --primary --hom-cov 39 -t 64 -o mPG.asm reads.fq.gz; then exit 1; fi\n'
                'python3 "$HELPERS" --min-reads 1000\n',
                encoding="utf-8",
            )
            (t_a1 / "scripts" / "filter_qc.py").write_text(
                '"""过滤低质量组装片段并汇总 N50 与标记支持度。"""\n'
                'MIN_CONTIG_LEN = 10000\n'
                'OUT_TSV = "results/qc_summary.tsv"\n'
                'def compute_contig_qc():\n'
                '    """流式统计 contig 长度与 QV 分布"""\n'
                '    return True\n',
                encoding="utf-8",
            )
            (t_a1 / "README.md").write_text("# 阶段 01 归档结论\n共保留 48 个高质量样本，中位测序深度 42.5M。\n", encoding="utf-8")
            (t_a1 / "docs").mkdir()
            (t_a1 / "docs" / "stage01_report.html").write_text("<!doctype html><html><body>Stage1</body></html>", encoding="utf-8")

            (t_a2 / "01_spec.md").write_text("- BACKEND: lrw\n- WORKSPACE: clusterA\n## 1. Goal\n拟合顺反表达模型。\n", encoding="utf-8")
            (t_a2 / "scripts" / "run.sh").write_text("#!/usr/bin/env bash\nRscript scripts/fit_cistrans.R\n", encoding="utf-8")

            (t_a3 / "00_request.md").write_text("# 待启动阶段\n后续富集验证。\n", encoding="utf-8")
            (t_a4 / "01_spec.md").write_text("- BACKEND: lrw\n- WORKSPACE: clusterA\n## 1. Goal\n异常阶段。\n", encoding="utf-8")

            # Conversation Beta owns an unrelated project (must NEVER leak into Conversation Alpha)
            proj_b = root / "proj_beta"
            t_b1 = proj_b / "01_other_project"
            (t_b1 / "state").mkdir(parents=True)
            (t_b1 / "01_spec.md").write_text("- BACKEND: local\n## 1. Goal\n另一个无关会话项目。\n", encoding="utf-8")

            tr_a = brain_dir / "conv-alpha" / ".system_generated" / "logs" / "transcript.jsonl"
            tr_a.parent.mkdir(parents=True)
            tr_a.write_text(
                json.dumps({"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": f"启动 {t_a1.as_posix()}"}) + "\n",
                encoding="utf-8",
            )
            tr_b = brain_dir / "conv-beta" / ".system_generated" / "logs" / "transcript.jsonl"
            tr_b.parent.mkdir(parents=True)
            tr_b.write_text(
                json.dumps({"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": f"启动 {t_b1.as_posix()}"}) + "\n",
                encoding="utf-8",
            )

            with mock.patch.dict(
                "os.environ",
                {
                    "LRW_BIO_TASK_REGISTRY": str(reg_file),
                    "LRW_BIO_AGENT_CONFIG": str(ag_cfg_file),
                    "LRW_BIO_BRAIN_DIR": str(brain_dir),
                    "ANTIGRAVITY_ROOT_CONVERSATION_ID": "",
                    "ANTIGRAVITY_CONVERSATION_ID": "",
                },
                clear=False,
            ):
                with mock.patch.dict("os.environ", {"ANTIGRAVITY_ROOT_CONVERSATION_ID": "conv-beta"}, clear=False):
                    state.save_watch_state(t_b1, {"phase": "COMPLETED", "attempt": 1})

                with mock.patch.dict("os.environ", {"ANTIGRAVITY_ROOT_CONVERSATION_ID": "conv-alpha"}, clear=False):
                    state.save_watch_state(t_a1, {"phase": "COMPLETED", "attempt": 1, "approved_sha256": "abc1234567890"})
                    state.save_watch_state(
                        t_a2,
                        {
                            "phase": "RUNNING",
                            "attempt": 1,
                            "target": {"backend": "lrw", "workspace": "clusterA"},
                            "receipt": {"backend": "lrw", "workspace_name": "clusterA", "job_id": "990123"},
                        },
                    )
                    state.save_watch_state(t_a4, {"phase": "CIRCUIT_BROKEN", "attempt": 3})

                srv = bio_panel_mcp.BioPanelMcpServer(data_dir=root / "pdata")

                # Strictly sorted by: 正在运行 -> 未启动 -> 已完成 -> 错误, and zero Beta leakage
                snap_a = srv.dispatch_tool_call("panel_list_tasks", {"conversation_id": "conv-alpha"})["structuredContent"]
                self.assertEqual(snap_a["conversation_id"], "conv-alpha")
                self.assertEqual(
                    [(x["name"], x["bucket_label"]) for x in snap_a["tasks"]],
                    [
                        ("02_deg_model", "正在运行"),
                        ("03_unstarted", "未启动"),
                        ("01_qc_curation", "已完成"),
                        ("04_broken", "错误"),
                    ],
                )
                # Project-level HTML belongs to overview, never miscounted onto unstarted sub-task 03_unstarted
                by_task_name = {x["name"]: x for x in snap_a["tasks"]}
                self.assertEqual(by_task_name["03_unstarted"]["present_html_count"], 0)
                self.assertEqual(by_task_name["01_qc_curation"]["present_html_count"], 1)
                self.assertEqual(snap_a["overview"]["present_html_files"][0]["label"], "final_present.html")

                # Overview 3-views focus strictly on currently running tasks (02_deg_model)
                self.assertTrue(snap_a["overview"]["views"]["is_running_only"])
                self.assertEqual(len(snap_a["overview"]["views"]["status_items"]), 1)
                self.assertEqual(snap_a["overview"]["views"]["status_items"][0]["name"], "02_deg_model")

                # Server activity has no task-name/job-id badge clutter
                self.assertTrue(snap_a["server_activity"]["is_running"])
                self.assertNotIn("badge", snap_a["server_activity"])

                # Penetrating wrapper commands.txt (`bash ./scripts/run.sh`) extracts real `hifiasm --primary ...` + custom script logic
                det_a1 = srv.dispatch_tool_call(
                    "panel_get_task",
                    {"conversation_id": "conv-alpha", "task_dir": str(t_a1)},
                )["structuredContent"]["selected"]
                eff_cmds_joined = "\n".join(det_a1["code_view"]["effective_commands"])
                self.assertIn("hifiasm --primary --hom-cov 39", eff_cmds_joined)
                self.assertNotIn("/usr/bin/bash ./scripts/run.sh", eff_cmds_joined)
                cs0 = det_a1["code_view"]["custom_scripts"][0]
                self.assertIn("过滤低质量组装片段", cs0["purpose"])
                self.assertIn("流式统计 contig 长度与 QV 分布", cs0["method"])
                self.assertIn("qc_summary.tsv", cs0["outputs"])
                self.assertEqual(det_a1["result_view"]["present_html_files"][0]["label"], "stage01_report.html")

                # Cross-session security: conv-beta cannot open conv-alpha's HTML report
                cross_html = srv.dispatch_tool_call(
                    "panel_open_html_report",
                    {"conversation_id": "conv-beta", "path": str(proj_a / "docs" / "final_present.html")},
                )
                self.assertTrue(cross_html.get("isError", False))

                # Querying conv-beta ONLY returns proj_beta's task
                snap_b = srv.dispatch_tool_call("panel_list_tasks", {"conversation_id": "conv-beta"})["structuredContent"]
                self.assertEqual([x["name"] for x in snap_b["tasks"]], ["01_other_project"])


if __name__ == "__main__":
    unittest.main()
