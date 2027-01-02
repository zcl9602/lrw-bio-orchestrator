"""Unit tests for daemon_runner CLI, workflow, workflow_helpers, and commands."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import daemon_runner  # noqa: E402
from daemon_lib import co_pi, commands, core, state, updater, workflow, workflow_helpers  # noqa: E402


def _setup_minimal_prompts_and_servers(root: Path) -> tuple[Path, Path]:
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


class TestDaemonRunnerCli(unittest.TestCase):
    def test_parent_flags_not_clobbered_and_subcommand_flags_override(self) -> None:
        parser = daemon_runner.build_arg_parser()

        args1 = parser.parse_args([
            "--agy-bin", "/custom/agy",
            "--allow-carbon-rescue",
            "--architect-model", "custom-arch",
            "run", "tasks/demo",
        ])
        self.assertEqual(args1.agy_bin, "/custom/agy")
        self.assertTrue(args1.allow_carbon_rescue)
        self.assertEqual(args1.architect_model, "custom-arch")

        args2 = parser.parse_args([
            "--agy-bin", "/before/agy",
            "run", "tasks/demo",
            "--agy-bin", "/after/agy",
        ])
        self.assertEqual(args2.agy_bin, "/after/agy")
        self.assertFalse(args2.allow_carbon_rescue)

        args3 = parser.parse_args(["workspaces"])
        self.assertEqual(args3.agy_bin, "agy")
        self.assertFalse(args3.allow_carbon_rescue)

        args4 = parser.parse_args([
            "--co-pi-model", "helium",
            "run", "tasks/demo",
            "--no-co-pi",
            "--max-co-pi-rounds", "2",
        ])
        self.assertEqual(args4.co_pi_model, "helium")
        self.assertTrue(args4.no_co_pi)
        self.assertEqual(args4.max_co_pi_rounds, 2)

        args5 = parser.parse_args(["run", "tasks/demo"])
        self.assertEqual(args5.co_pi_model, "helium")
        self.assertFalse(args5.no_co_pi)
        self.assertEqual(args5.max_co_pi_rounds, 3)


class TestWorkflowAndHelpers(unittest.TestCase):
    def test_poll_active_job_loop_restores_running_from_unknown_needs_check(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            watch = {
                "task_dir": str(tdir),
                "phase": "UNKNOWN_NEEDS_CHECK",
                "attempt": 1,
                "receipt": {"backend": "local", "handle_type": "local_pid", "pid": 999},
            }
            state.save_watch_state(tdir, watch)
            snaps = [
                {"done": False, "unknown": False, "status": "running", "stdout_tail": "", "stderr_tail": ""},
                {"done": True, "unknown": False, "status": "succeeded", "exit_code": 0, "stdout_tail": "ok", "stderr_tail": ""},
            ]
            seen_phases: list[str] = []

            def _record_save(d: Path, w: dict[str, object]) -> None:
                seen_phases.append(str(w.get("phase")))
                state.save_watch_state(d, w)

            with (
                mock.patch.object(workflow_helpers, "query_local_job_once", side_effect=[RuntimeError("transient glitch"), *snaps]),
                mock.patch.object(workflow_helpers, "save_watch_state", side_effect=_record_save),
                mock.patch.object(workflow_helpers.time, "sleep", return_value=None),
            ):
                rc, _ = workflow_helpers.poll_active_job_loop(tdir, watch, bridge=None, poll_sec=1)
            self.assertEqual(rc, 0)
            self.assertEqual(seen_phases[0], "RUNNING")
            self.assertEqual(watch["phase"], "RUNNING")

    def test_resume_unknown_needs_check_attaches_receipt_without_resubmit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prompts_dir, servers_dir = _setup_minimal_prompts_and_servers(root)
            tdir = root / "task_resume"
            tdir.mkdir()
            (tdir / "01_spec.md").write_text("- BACKEND: local\n## 1. Goal\n", encoding="utf-8")
            state.save_watch_state(tdir, {
                "task_dir": str(tdir),
                "phase": "UNKNOWN_NEEDS_CHECK",
                "attempt": 1,
                "receipt": {"backend": "local", "handle_type": "local_pid", "pid": 123, "work_dir": str(tdir / "workspace")},
            })

            parser = daemon_runner.build_arg_parser()
            args = parser.parse_args([
                "--prompts-dir", str(prompts_dir),
                "--servers-dir", str(servers_dir),
                "resume", str(tdir),
            ])
            with (
                mock.patch.object(workflow, "poll_active_job_loop", return_value=(0, "ok")) as mocked_poll,
                mock.patch.object(workflow, "harvest_and_audit", return_value="STATUS: PASS") as mocked_audit,
                mock.patch.object(workflow, "harvest_engineer_env_updates"),
                mock.patch.object(workflow, "launch_local_job") as mocked_launch,
            ):
                workflow.execute_workflow(tdir, args, is_resume=True)
            mocked_poll.assert_called_once()
            mocked_audit.assert_called_once()
            mocked_launch.assert_not_called()

    def test_need_env_probe_max_rounds_ambiguous_ws_and_post_debate_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prompts_dir, servers_dir = _setup_minimal_prompts_and_servers(root)

            # 1. Still NEED_ENV_PROBE after max 3 rounds -> unlink 01_spec.md & raise
            t1 = root / "t_max_probe"
            t1.mkdir()
            (t1 / "00_request.md").write_text("Test local request\n", encoding="utf-8")
            args1 = daemon_runner.build_arg_parser().parse_args([
                "--prompts-dir", str(prompts_dir),
                "--servers-dir", str(servers_dir),
                "run", str(t1), "--backend", "local",
            ])

            def _emit_probe(**kwargs: object) -> str:
                out_f = kwargs["expected_output_file"]
                assert isinstance(out_f, Path)
                out_f.write_text("NEED_ENV_PROBE:\nTOOLS: samtools\n", encoding="utf-8")
                return "NEED_ENV_PROBE:\nTOOLS: samtools\n"

            with (
                mock.patch.object(workflow, "run_agy_agent", side_effect=_emit_probe),
                mock.patch.object(workflow, "auto_probe_local_environment"),
                self.assertRaisesRegex(RuntimeError, "连续 3 轮"),
            ):
                workflow.execute_workflow(t1, args1, is_resume=False)
            self.assertFalse((t1 / "01_spec.md").exists())

            # 2. Ambiguous multi-workspace on NEED_ENV_PROBE -> unlink 01_spec.md & raise immediately
            t2 = root / "t_ambig_ws"
            t2.mkdir()
            (t2 / "00_request.md").write_text("请在 lrw(hpc_x) 运行\n", encoding="utf-8")
            args2 = daemon_runner.build_arg_parser().parse_args([
                "--prompts-dir", str(prompts_dir),
                "--servers-dir", str(servers_dir),
                "run", str(t2),
            ])
            # Re-simulate lrw request without explicit --workspace where multiple workspaces exist
            (t2 / "00_request.md").write_text("Run on lrw cluster\n", encoding="utf-8")
            fake_bridge = mock.MagicMock()
            fake_bridge.list_workspaces_detailed.return_value = [
                {"workspace_id": "ws-1", "name": "hpc_a"},
                {"workspace_id": "ws-2", "name": "hpc_b"},
            ]
            # Trigger eff_probe_backend='lrw' via explicit --backend lrw
            args2_lrw = daemon_runner.build_arg_parser().parse_args([
                "--prompts-dir", str(prompts_dir),
                "--servers-dir", str(servers_dir),
                "run", str(t2), "--backend", "lrw",
            ])
            with (
                mock.patch.object(workflow, "discover_lrw_mcp_binary", return_value="/bin/lrw-mcp"),
                mock.patch.object(workflow, "LrwMcpBridge", return_value=fake_bridge),
                mock.patch.object(workflow, "run_agy_agent", side_effect=_emit_probe),
                self.assertRaisesRegex(RuntimeError, "检测到多个远程工作区"),
            ):
                workflow.execute_workflow(t2, args2_lrw, is_resume=False)
            self.assertFalse((t2 / "01_spec.md").exists())

            # 3. NEED_ENV_PROBE remaining after debate loop -> unlink 01_spec.md & raise
            t3 = root / "t_post_debate"
            t3.mkdir()
            (t3 / "00_request.md").write_text("Test\n", encoding="utf-8")
            (t3 / "01_spec.md").write_text("STATUS: DEBATE\nNeed info\n", encoding="utf-8")
            args3 = daemon_runner.build_arg_parser().parse_args([
                "--prompts-dir", str(prompts_dir),
                "--servers-dir", str(servers_dir),
                "run", str(t3), "--backend", "local", "-i",
            ])
            with (
                mock.patch.object(workflow, "discover_lrw_mcp_binary", return_value=None),
                mock.patch.object(workflow, "interactive_select_target", return_value={"backend": "local", "workspace": "local"}),
                mock.patch.object(workflow.sys.stdin, "isatty", return_value=True),
                mock.patch("builtins.input", return_value="my reply"),
                mock.patch.object(workflow, "run_agy_agent", side_effect=_emit_probe),
                self.assertRaisesRegex(RuntimeError, "NEED_ENV_PROBE"),
            ):
                workflow.execute_workflow(t3, args3, is_resume=False)
            self.assertFalse((t3 / "01_spec.md").exists())

    def test_circuit_broken_diagnosis_includes_audit_and_probe(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prompts_dir, servers_dir = _setup_minimal_prompts_and_servers(root)
            tdir = root / "t_circuit"
            tdir.mkdir()
            (tdir / "scripts").mkdir()
            (tdir / "state").mkdir()
            (tdir / "01_spec.md").write_text("- BACKEND: local\n## 1. Goal\n", encoding="utf-8")
            (tdir / "scripts" / "run.py").write_text("print('ok')\n", encoding="utf-8")
            (tdir / "state" / "smoke_test.md").write_text("STATUS: PASS\n", encoding="utf-8")
            (tdir / "02_audit_result.md").write_text("STATUS: RETRY_CODE\nBad counts\n", encoding="utf-8")
            (tdir / "state" / "probe_summary.txt").write_text("=== 1. Files ===\nresults/out.tsv\n", encoding="utf-8")

            args = daemon_runner.build_arg_parser().parse_args([
                "--prompts-dir", str(prompts_dir),
                "--servers-dir", str(servers_dir),
                "run", str(tdir), "--backend", "local", "--max-exec-retries", "1",
            ])

            captured_diag_instructions: list[str] = []

            def _fake_agy(**kwargs: object) -> str:
                role = kwargs["role"]
                if role == "code_reviewer":
                    out_f = kwargs["expected_output_file"]
                    assert isinstance(out_f, Path)
                    out_f.write_text("STATUS: APPROVED\n", encoding="utf-8")
                    return "STATUS: APPROVED\n"
                if role == "architect_diagnose":
                    captured_diag_instructions.append(str(kwargs["instruction"]))
                    out_f = kwargs["expected_output_file"]
                    assert isinstance(out_f, Path)
                    out_f.write_text("diagnosis\n", encoding="utf-8")
                    return "diagnosis\n"
                return "ok"

            with (
                mock.patch.object(workflow, "run_agy_agent", side_effect=_fake_agy),
                mock.patch.object(workflow, "check_engineer_smoke_test", return_value=("pass", None)),
                mock.patch.object(workflow, "confirm_engineer_walkthrough", return_value=("approved", "auto")),
                mock.patch.object(workflow, "launch_local_job", return_value={"backend": "local", "handle_type": "local_pid", "pid": 1, "work_dir": str(tdir / "workspace")}),
                mock.patch.object(workflow, "poll_active_job_loop", return_value=(0, "done")),
                mock.patch.object(workflow, "harvest_and_audit", return_value="STATUS: RETRY_CODE"),
                self.assertRaises(SystemExit),
            ):
                workflow.execute_workflow(tdir, args, is_resume=False)

            self.assertEqual(len(captured_diag_instructions), 1)
            self.assertIn("=== 02_audit_result.md ===", captured_diag_instructions[0])
            self.assertIn("Bad counts", captured_diag_instructions[0])
            self.assertIn("=== state/probe_summary.txt ===", captured_diag_instructions[0])
            self.assertIn("results/out.tsv", captured_diag_instructions[0])

    def test_harvest_and_audit_retries_auditor_and_emits_audit_error_not_retry_code(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prompts_dir, _ = _setup_minimal_prompts_and_servers(root)
            tdir = root / "t_audit_err"
            (tdir / "state").mkdir(parents=True)
            (tdir / "scripts").mkdir(parents=True)
            (tdir / "01_spec.md").write_text("- BACKEND: local\n## 1. Goal\n", encoding="utf-8")
            (tdir / "scripts" / "run.py").write_text("print('ok')\n", encoding="utf-8")
            (tdir / "state" / "probe_summary.txt").write_text("=== 1. Files ===\nresults/a.tsv\n", encoding="utf-8")
            watch = {
                "task_dir": str(tdir),
                "phase": "RUNNING",
                "attempt": 1,
                "approved_sha256": "abc123",
                "receipt": {"backend": "local", "handle_type": "local_pid", "pid": 1, "work_dir": str(tdir / "workspace")},
            }
            target = {"backend": "local", "workspace": "local"}

            # 1. Auditor fails twice (empty output) -> returns STATUS: AUDIT_ERROR, never RETRY_CODE
            with mock.patch.object(workflow_helpers, "run_agy_agent", side_effect=["", ""]) as mocked_aud:
                verdict = workflow_helpers.harvest_and_audit(
                    task_dir=tdir,
                    watch=watch,
                    target=target,
                    bridge=None,
                    prompts_dir=prompts_dir,
                    agy_bin="agy",
                    agy_mode="stdin",
                    reuse_probe=True,
                )
            self.assertEqual(mocked_aud.call_count, 2)
            self.assertEqual(verdict, "STATUS: AUDIT_ERROR")
            self.assertEqual(watch["phase"], "AUDIT_ERROR")
            self.assertTrue((tdir / "02_audit_result.md").read_text(encoding="utf-8").startswith("STATUS: AUDIT_ERROR"))

            # 2. Auditor fails try 1 then succeeds try 2 -> STATUS: PASS & README generated
            def _retry_pass(**kwargs: object) -> str:
                out_f = kwargs["expected_output_file"]
                assert isinstance(out_f, Path)
                if "格式重试提醒" not in str(kwargs["instruction"]):
                    return ""
                text = "STATUS: PASS\nAll checks passed.\n\n=== ARCHIVE_NOTES ===\nDone.\n"
                out_f.write_text(text, encoding="utf-8")
                return text

            with mock.patch.object(workflow_helpers, "run_agy_agent", side_effect=_retry_pass) as mocked_aud2:
                verdict2 = workflow_helpers.harvest_and_audit(
                    task_dir=tdir,
                    watch=watch,
                    target=target,
                    bridge=None,
                    prompts_dir=prompts_dir,
                    agy_bin="agy",
                    agy_mode="stdin",
                    reuse_probe=True,
                )
            self.assertEqual(mocked_aud2.call_count, 2)
            self.assertEqual(verdict2, "STATUS: PASS")
            self.assertEqual(watch["phase"], "COMPLETED")
            self.assertTrue((tdir / "README.md").is_file())

    def test_workflow_audit_error_stops_without_engineer_rework_and_resume_reuses_probe(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prompts_dir, servers_dir = _setup_minimal_prompts_and_servers(root)
            tdir = root / "t_no_rework"
            (tdir / "scripts").mkdir(parents=True)
            (tdir / "state").mkdir(parents=True)
            (tdir / "01_spec.md").write_text("- BACKEND: local\n## 1. Goal\n", encoding="utf-8")
            (tdir / "scripts" / "run.py").write_text("print('ok')\n", encoding="utf-8")
            (tdir / "state" / "smoke_test.md").write_text("STATUS: PASS\n", encoding="utf-8")

            args = daemon_runner.build_arg_parser().parse_args([
                "--prompts-dir", str(prompts_dir),
                "--servers-dir", str(servers_dir),
                "run", str(tdir), "--backend", "local", "--max-exec-retries", "3",
            ])

            eng_calls = 0

            def _fake_agy(**kwargs: object) -> str:
                nonlocal eng_calls
                role = kwargs["role"]
                if role == "engineer":
                    eng_calls += 1
                    return "ok"
                if role == "code_reviewer":
                    out_f = kwargs["expected_output_file"]
                    assert isinstance(out_f, Path)
                    out_f.write_text("STATUS: APPROVED\n", encoding="utf-8")
                    return "STATUS: APPROVED\n"
                raise AssertionError(f"Unexpected role during AUDIT_ERROR abort: {role}")

            with (
                mock.patch.object(workflow, "run_agy_agent", side_effect=_fake_agy),
                mock.patch.object(workflow, "check_engineer_smoke_test", return_value=("pass", None)),
                mock.patch.object(workflow, "confirm_engineer_walkthrough", return_value=("approved", "auto")),
                mock.patch.object(workflow, "launch_local_job", return_value={"backend": "local", "handle_type": "local_pid", "pid": 1, "work_dir": str(tdir / "workspace")}),
                mock.patch.object(workflow, "poll_active_job_loop", return_value=(0, "done")),
                mock.patch.object(workflow, "harvest_and_audit", return_value="STATUS: AUDIT_ERROR"),
                self.assertRaises(SystemExit),
            ):
                workflow.execute_workflow(tdir, args, is_resume=False)

            self.assertEqual(eng_calls, 1)
            self.assertEqual(state.load_watch_state(tdir)["phase"], "AUDIT_ERROR")

            # Resume from AUDIT_ERROR reuses probe directly without polling, launching, or waking engineer
            res_args = daemon_runner.build_arg_parser().parse_args([
                "--prompts-dir", str(prompts_dir),
                "--servers-dir", str(servers_dir),
                "resume", str(tdir),
            ])
            with (
                mock.patch.object(workflow, "harvest_and_audit", return_value="STATUS: PASS") as mocked_audit,
                mock.patch.object(workflow, "poll_active_job_loop") as mocked_poll,
                mock.patch.object(workflow, "launch_local_job") as mocked_launch,
                mock.patch.object(workflow, "run_agy_agent") as mocked_agent,
                mock.patch.object(workflow, "harvest_engineer_env_updates"),
            ):
                workflow.execute_workflow(tdir, res_args, is_resume=True)
            mocked_audit.assert_called_once()
            self.assertTrue(mocked_audit.call_args.kwargs.get("reuse_probe"))
            mocked_poll.assert_not_called()
            mocked_launch.assert_not_called()
            mocked_agent.assert_not_called()

    def test_incremental_code_review_round1_full_round2_delta(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prompts_dir, servers_dir = _setup_minimal_prompts_and_servers(root)
            tdir = root / "t_inc_rev"
            (tdir / "scripts").mkdir(parents=True)
            (tdir / "state").mkdir(parents=True)
            (tdir / "01_spec.md").write_text("- BACKEND: local\n## 1. Goal\n", encoding="utf-8")
            (tdir / "scripts" / "utils.py").write_text("\n".join(f"K_{i} = {i}" for i in range(60)) + "\n", encoding="utf-8")
            (tdir / "scripts" / "run.py").write_text("\n".join(f"V_{i} = {i}" for i in range(40)) + "\n", encoding="utf-8")
            (tdir / "state" / "smoke_test.md").write_text("STATUS: PASS\n", encoding="utf-8")

            args = daemon_runner.build_arg_parser().parse_args([
                "--prompts-dir", str(prompts_dir),
                "--servers-dir", str(servers_dir),
                "run", str(tdir), "--backend", "local", "--dry-run",
            ])

            rev_calls: list[dict[str, object]] = []
            eng_round = 0

            def _fake_agy(**kwargs: object) -> str:
                nonlocal eng_round
                role = kwargs["role"]
                if role == "engineer":
                    eng_round += 1
                    p = tdir / "scripts" / "run.py"
                    if eng_round == 2:
                        p.write_text(p.read_text(encoding="utf-8").replace("V_5 = 5", "V_5 = 55"), encoding="utf-8")
                    elif eng_round == 3:
                        p.write_text(p.read_text(encoding="utf-8").replace("V_6 = 6", "V_6 = 66"), encoding="utf-8")
                    return "ok"
                if role == "code_reviewer":
                    rev_calls.append(dict(kwargs))
                    out_f = kwargs["expected_output_file"]
                    assert isinstance(out_f, Path)
                    if len(rev_calls) in (1, 2):
                        out_f.write_text("STATUS: REJECTED\nFix next item\n", encoding="utf-8")
                        return "STATUS: REJECTED\n"
                    out_f.write_text("STATUS: APPROVED\n", encoding="utf-8")
                    return "STATUS: APPROVED\n"
                raise AssertionError(f"Unexpected role: {role}")

            with (
                mock.patch.object(workflow, "run_agy_agent", side_effect=_fake_agy),
                mock.patch.object(workflow, "check_engineer_smoke_test", return_value=("pass", None)),
                mock.patch.object(workflow, "confirm_engineer_walkthrough", return_value=("approved", "auto")),
            ):
                workflow.execute_workflow(tdir, args, is_resume=False)

            self.assertEqual(len(rev_calls), 3)
            # Round 1: full review defaults to medium even when >=80 lines (delta_instruction=None)
            self.assertIsNone(rev_calls[0]["delta_instruction"])
            self.assertEqual(rev_calls[0]["thinking"], "medium")
            self.assertEqual(rev_calls[0]["session_key"], "code_reviewer")
            # Round 2: incremental review stays medium (small diff, delta_instruction carries diff & omits utils.py body)
            self.assertIsNotNone(rev_calls[1]["delta_instruction"])
            self.assertEqual(rev_calls[1]["thinking"], "medium")
            self.assertIn("+V_5 = 55", str(rev_calls[1]["delta_instruction"]))
            self.assertNotIn("K_40 = 40", str(rev_calls[1]["delta_instruction"]))
            # Round 3: rev_round >= 3 escalates automatically to high while keeping warm session delta
            self.assertIsNotNone(rev_calls[2]["delta_instruction"])
            self.assertEqual(rev_calls[2]["thinking"], "high")
            self.assertIn("+V_6 = 66", str(rev_calls[2]["delta_instruction"]))
            self.assertTrue((tdir / "state" / "review_baseline.json").is_file())


class TestCommands(unittest.TestCase):
    def test_cmd_debate_rejects_need_env_probe_and_merges_cli_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prompts_dir, servers_dir = _setup_minimal_prompts_and_servers(root)
            tdir = root / "t_deb"
            tdir.mkdir()
            (tdir / "00_request.md").write_text("Req\n", encoding="utf-8")
            state.save_watch_state(tdir, {
                "phase": "DEBATING",
                "target": {"backend": "lrw", "workspace": "old_ws", "lrw_route": "auto"},
            })
            args = daemon_runner.build_arg_parser().parse_args([
                "--prompts-dir", str(prompts_dir),
                "--servers-dir", str(servers_dir),
                "debate", str(tdir),
                "-m", "use new workspace",
                "--workspace", "new_ws",
                "--lrw-route", "submit",
                "--cpu", "8",
            ])

            captured_instructions: list[str] = []

            def _emit_probe(**kwargs: object) -> str:
                captured_instructions.append(str(kwargs["instruction"]))
                out_f = kwargs["expected_output_file"]
                assert isinstance(out_f, Path)
                out_f.write_text("NEED_ENV_PROBE:\nTOOLS: bwa\n", encoding="utf-8")
                return "NEED_ENV_PROBE:\n"

            with (
                mock.patch.object(commands, "run_agy_agent", side_effect=_emit_probe),
                self.assertRaisesRegex(RuntimeError, "NEED_ENV_PROBE"),
            ):
                commands.cmd_debate(args)

            self.assertFalse((tdir / "01_spec.md").exists())
            self.assertNotEqual(state.load_watch_state(tdir)["phase"], "SPEC_READY")
            self.assertIn("WORKSPACE: new_ws", captured_instructions[0])
            self.assertIn("LRW_ROUTE: submit", captured_instructions[0])
            self.assertIn("CPU: 8", captured_instructions[0])

    def test_cmd_watch_array_overrides_prompts_dir_and_plugin_feedback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prompts_dir, servers_dir = _setup_minimal_prompts_and_servers(root)
            tdir = root / "t_arr"
            tdir.mkdir()
            (tdir / "01_spec.md").write_text("- BACKEND: lrw\n- WORKSPACE: old_ws\n## 1. Goal\n", encoding="utf-8")
            state.save_watch_state(tdir, {
                "phase": "APPROVED",
                "target": {
                    "backend": "lrw",
                    "workspace": "old_ws",
                    "work_subdir": "tasks/old_dir",
                    "lrw_route": "submit",
                    "batch": {"cpu": 2, "partition": "old_part"},
                },
            })

            args = daemon_runner.build_arg_parser().parse_args([
                "--prompts-dir", str(prompts_dir),
                "--servers-dir", str(servers_dir),
                "watch-array", str(tdir),
                "--job-id", "555",
                "--workspace", "new_ws",
                "--work-subdir", "tasks/new_dir",
                "--lrw-route", "array",
                "--cpu", "4",
                "--partition", "fat",
                "--post-action", "audit",
            ])

            fake_bridge = mock.MagicMock()
            fake_bridge.__enter__.return_value = fake_bridge
            fake_bridge.__exit__.return_value = None
            fake_bridge.ensure_workspace_ready.return_value = {
                "workspace_id": "ws-test-01",
                "name": "new_ws",
                "remote_host": "hpc.example.org",
            }

            def _fake_harvest(**kwargs: object) -> str:
                (tdir / "02_audit_result.md").write_text(
                    "STATUS: PASS\n\n[PLUGIN_ISSUE] gates.py: example feedback\n",
                    encoding="utf-8",
                )
                return "STATUS: PASS"

            with (
                mock.patch.object(commands, "resolve_dir_default", wraps=core.resolve_dir_default) as mocked_res,
                mock.patch.object(commands, "LrwMcpBridge", return_value=fake_bridge),
                mock.patch.object(commands, "query_lrw_job_once", return_value={"status": "RUNNING", "done": False}),
                mock.patch.object(commands, "poll_active_job_loop", return_value=(0, "ok")),
                mock.patch.object(commands, "harvest_and_audit", side_effect=_fake_harvest),
                mock.patch.object(commands, "harvest_engineer_env_updates"),
                mock.patch.object(commands, "print_plugin_feedback_reminder") as mocked_remind,
            ):
                commands.cmd_watch_array(args)

            mocked_res.assert_any_call(str(prompts_dir), "prompts")
            saved = state.load_watch_state(tdir)
            self.assertEqual(saved["target"]["workspace"], "new_ws")
            self.assertEqual(saved["target"]["work_subdir"], "tasks/new_dir")
            self.assertEqual(saved["target"]["lrw_route"], "array")
            self.assertEqual(saved["target"]["batch"]["cpu"], 4)
            self.assertEqual(saved["target"]["batch"]["partition"], "fat")
            self.assertTrue((tdir / "state" / "plugin_feedback.md").is_file())
            mocked_remind.assert_called_once_with(tdir)

    def test_cmd_init_optional_task_dir_and_smoke_retry_budget_separation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prompts_dir, servers_dir = _setup_minimal_prompts_and_servers(root)
            (root / "PROJECT_MAP.md").write_text("# 项目全局地图\n- Stage 01 done\n", encoding="utf-8")

            # 1. init without task_dir is read-only and does not create any task folder
            args_ro = daemon_runner.build_arg_parser().parse_args([
                "--servers-dir", str(servers_dir),
                "init", "--backend", "local", "--project-dir", str(root),
            ])
            commands.cmd_init(args_ro)
            self.assertFalse((root / "scripts").exists())

            # 2. init with task_dir creates scripts/ & state/
            t_new = root / "tasks" / "stage02"
            args_dir = daemon_runner.build_arg_parser().parse_args([
                "--servers-dir", str(servers_dir),
                "init", str(t_new), "--backend", "local",
            ])
            commands.cmd_init(args_dir)
            self.assertTrue((t_new / "scripts").is_dir())
            self.assertTrue((t_new / "state").is_dir())

            # 3. Smoke retries do not burn code_reviewer review rounds
            (t_new / "01_spec.md").write_text("- BACKEND: local\n## 1. Goal\n", encoding="utf-8")
            (t_new / "scripts" / "run.py").write_text("print('ok')\n", encoding="utf-8")
            (t_new / "state" / "smoke_test.md").write_text("STATUS: PASS\n", encoding="utf-8")
            args_run = daemon_runner.build_arg_parser().parse_args([
                "--prompts-dir", str(prompts_dir),
                "--servers-dir", str(servers_dir),
                "run", str(t_new), "--backend", "local", "--dry-run", "--max-static-reviews", "2",
            ])
            smoke_seq = [("fail", "fix typo 1"), ("fail", "fix typo 2"), ("pass", None)]
            rev_count = 0

            def _fake_agy(**kwargs: object) -> str:
                nonlocal rev_count
                if kwargs["role"] == "code_reviewer":
                    rev_count += 1
                    out_f = kwargs["expected_output_file"]
                    assert isinstance(out_f, Path)
                    out_f.write_text("STATUS: APPROVED\n", encoding="utf-8")
                    return "STATUS: APPROVED\n"
                return "ok"

            with (
                mock.patch.object(workflow, "run_agy_agent", side_effect=_fake_agy),
                mock.patch.object(workflow, "check_engineer_smoke_test", side_effect=smoke_seq),
                mock.patch.object(workflow, "confirm_engineer_walkthrough", return_value=("approved", "auto")),
            ):
                workflow.execute_workflow(t_new, args_run, is_resume=False)
            self.assertEqual(rev_count, 1)


class TestCoPiReviewLoop(unittest.TestCase):
    def test_stage2_detection_and_verdict_parser(self) -> None:
        self.assertFalse(
            co_pi.is_stage2_method_draft(
                "STATUS: DEBATE [阶段一：工作内容与前提确认]\n输入/输出 与 关键参数 先对齐范围"
            )
        )
        self.assertTrue(
            co_pi.is_stage2_method_draft("STATUS: DEBATE [阶段二：方法细节确认]\n## 1. 科学目的")
        )
        self.assertEqual(co_pi.parse_co_pi_verdict("### **STATUS: APPROVED**\n- ok"), "STATUS: APPROVED")
        self.assertEqual(co_pi.parse_co_pi_verdict("> STATUS: REVISE\n- fix"), "STATUS: REVISE")

    def test_co_pi_round1_early_stop_zero_extra_architect_calls(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prompts_dir, _ = _setup_minimal_prompts_and_servers(root)
            tdir = root / "t_copi_r1"
            tdir.mkdir()
            watch: dict[str, object] = {"phase": "DEBATING"}
            calls: list[dict[str, object]] = []

            def _fake_agy(**kwargs: object) -> str:
                calls.append(dict(kwargs))
                return (
                    "STATUS: APPROVED\n\n"
                    "### BLOCKER（必须修改的硬伤）\n- 无\n\n"
                    "### UNREASONABLE（不合理设计与改进建议）\n- 无\n\n"
                    "### QUESTION（需研究者拍板或核实的未决前提）\n- 确认外群物种版本\n"
                )

            with mock.patch.object(co_pi, "run_agy_agent", side_effect=_fake_agy):
                final_draft, meta = co_pi.run_co_pi_blueprint_review(
                    task_dir=tdir,
                    draft_text="STATUS: DEBATE [阶段二：方法细节确认]\n## Step 1\n",
                    req_text="Test req",
                    debate_text="Stage 1 aligned",
                    docs_text="env",
                    hint_block="local",
                    pm_block="",
                    prompts_dir=prompts_dir,
                    watch=watch,
                )

            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0]["role"], "co_pi")
            self.assertEqual(calls[0]["model"], "helium")
            self.assertEqual(calls[0]["thinking"], "xhigh")
            self.assertEqual(meta["rounds"], 1)
            self.assertEqual(meta["verdict"], "APPROVED")
            self.assertTrue(final_draft.startswith("STATUS: DEBATE [阶段二：方法细节确认]"))
            self.assertIn("确认外群物种版本", final_draft)
            self.assertTrue((tdir / "state" / "co_pi_review.md").is_file())

    def test_co_pi_multi_round_delta_only_and_max_rounds_dispute(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prompts_dir, _ = _setup_minimal_prompts_and_servers(root)

            # Case A: Round 1 REVISE -> Architect DELTA -> Round 2 APPROVED -> Consolidate
            t1 = root / "t_copi_r2"
            t1.mkdir()
            watch1: dict[str, object] = {"phase": "DEBATING"}
            calls1: list[dict[str, object]] = []

            def _fake_r2(**kwargs: object) -> str:
                calls1.append(dict(kwargs))
                role = kwargs["role"]
                if role == "co_pi" and len([c for c in calls1 if c["role"] == "co_pi"]) == 1:
                    return "STATUS: REVISE\n### BLOCKER\n1. Missing batch correction\n"
                if role == "architect_co_pi_delta":
                    return "MODE: CO_PI_DELTA\n1. [采纳修改] Add combat batch correction in Step 2.\n"
                if role == "co_pi":
                    return "STATUS: APPROVED\n### ROUND_SUMMARY\n- [已解决] batch correction added\n"
                if role == "architect_co_pi_consolidate":
                    # Intentionally omit leading STATUS line to test header preservation guard
                    return "## 1. Consolidated Method Blueprint\n### Co-PI 异构预审结论与残留分歧\n- 2 rounds converged\n"
                raise AssertionError(f"Unexpected role: {role}")

            with mock.patch.object(co_pi, "run_agy_agent", side_effect=_fake_r2):
                out1, meta1 = co_pi.run_co_pi_blueprint_review(
                    task_dir=t1,
                    draft_text="STATUS: DEBATE [阶段二：方法细节确认]\n## Draft\n",
                    req_text="Req",
                    debate_text="Stage 1",
                    docs_text="env",
                    hint_block="local",
                    pm_block="",
                    prompts_dir=prompts_dir,
                    watch=watch1,
                )

            self.assertEqual([c["role"] for c in calls1], ["co_pi", "architect_co_pi_delta", "co_pi", "architect_co_pi_consolidate"])
            self.assertIn("严禁重写全文", str(calls1[1]["delta_instruction"]))
            self.assertIn("Add combat batch correction", str(calls1[2]["delta_instruction"]))
            self.assertTrue(out1.startswith("STATUS: DEBATE [阶段二：方法细节确认]"))
            self.assertEqual(meta1["rounds"], 2)
            self.assertEqual(meta1["verdict"], "APPROVED")

            # Case B: Max 3 rounds cap with residual disagreement
            t2 = root / "t_copi_r3"
            t2.mkdir()
            watch2: dict[str, object] = {"phase": "DEBATING"}
            calls2: list[dict[str, object]] = []

            def _fake_r3(**kwargs: object) -> str:
                calls2.append(dict(kwargs))
                role = kwargs["role"]
                if role == "co_pi":
                    return "STATUS: REVISE\n### UNREASONABLE\n1. Prefer array over single node\n"
                if role == "architect_co_pi_delta":
                    return "MODE: CO_PI_DELTA\n1. [有据反驳] Small dataset fits single node.\n"
                if role == "architect_co_pi_consolidate":
                    return "STATUS: DEBATE [阶段二：方法细节确认]\n## Final\n### Co-PI 异构预审结论与残留分歧\n- 保留分歧给用户拍板\n"
                raise AssertionError(f"Unexpected role: {role}")

            with mock.patch.object(co_pi, "run_agy_agent", side_effect=_fake_r3):
                out2, meta2 = co_pi.run_co_pi_blueprint_review(
                    task_dir=t2,
                    draft_text="STATUS: DEBATE [阶段二：方法细节确认]\n## Draft\n",
                    req_text="Req",
                    debate_text="Stage 1",
                    docs_text="env",
                    hint_block="local",
                    pm_block="",
                    prompts_dir=prompts_dir,
                    watch=watch2,
                    max_rounds=3,
                )

            self.assertEqual(
                [c["role"] for c in calls2],
                ["co_pi", "architect_co_pi_delta", "co_pi", "architect_co_pi_delta", "co_pi", "architect_co_pi_consolidate"],
            )
            self.assertEqual(meta2["rounds"], 3)
            self.assertEqual(meta2["verdict"], "DISPUTED_MAX_ROUNDS")
            self.assertIn("保留分歧给用户拍板", out2)

    def test_cmd_debate_triggers_co_pi_once_on_stage2_and_honors_no_co_pi(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prompts_dir, servers_dir = _setup_minimal_prompts_and_servers(root)
            tdir = root / "t_deb_copi"
            tdir.mkdir()
            (tdir / "00_request.md").write_text("Compare orthologous splicing\n", encoding="utf-8")

            stage2_body = (
                "STATUS: DEBATE [阶段二：方法细节确认]\n"
                "## 1. 科学目的\n## 2. 输入/输出\n## 3. Step 1 预期命令\n## 4. 关键参数\n"
            )

            def _emit_stage2(**kwargs: object) -> str:
                out_f = kwargs["expected_output_file"]
                assert isinstance(out_f, Path)
                out_f.write_text(stage2_body, encoding="utf-8")
                return stage2_body

            # 1. With --no-co-pi: Co-PI is skipped
            args_skip = daemon_runner.build_arg_parser().parse_args([
                "--prompts-dir", str(prompts_dir),
                "--servers-dir", str(servers_dir),
                "debate", str(tdir), "-m", "Stage 1 confirmed", "--no-co-pi",
            ])
            with (
                mock.patch.object(commands, "run_agy_agent", side_effect=_emit_stage2),
                mock.patch.object(commands, "run_co_pi_blueprint_review") as mocked_copi_skip,
            ):
                commands.cmd_debate(args_skip)
            mocked_copi_skip.assert_not_called()

            # 2. Default ON: Co-PI runs on Stage 2 draft and sets watch["co_pi_review"]["completed"]=True
            args_on = daemon_runner.build_arg_parser().parse_args([
                "--prompts-dir", str(prompts_dir),
                "--servers-dir", str(servers_dir),
                "debate", str(tdir), "-m", "Proceed to Stage 2",
            ])

            def _fake_copi(**kwargs: object) -> tuple[str, dict[str, object]]:
                w = kwargs["watch"]
                assert isinstance(w, dict)
                meta = {"completed": True, "rounds": 1, "verdict": "APPROVED"}
                w["co_pi_review"] = meta
                state.save_watch_state(tdir, w)
                return stage2_body + "\n### Co-PI 异构预审结论\n- ok\n", meta

            with (
                mock.patch.object(commands, "run_agy_agent", side_effect=_emit_stage2),
                mock.patch.object(commands, "run_co_pi_blueprint_review", side_effect=_fake_copi) as mocked_copi_on,
            ):
                commands.cmd_debate(args_on)
            mocked_copi_on.assert_called_once()
            self.assertIn("Co-PI 异构预审结论", (tdir / "01_method_draft.md").read_text(encoding="utf-8"))

            # 3. Follow-up user tweak on Stage 2 does NOT re-trigger Co-PI once completed
            with (
                mock.patch.object(commands, "run_agy_agent", side_effect=_emit_stage2),
                mock.patch.object(commands, "run_co_pi_blueprint_review") as mocked_copi_again,
            ):
                commands.cmd_debate(args_on)
            mocked_copi_again.assert_not_called()

    def test_co_pi_invalid_output_retries_once_then_skips_and_local_probe_section4(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prompts_dir, _ = _setup_minimal_prompts_and_servers(root)
            tdir = root / "t_copi_bad"
            tdir.mkdir()
            watch: dict[str, object] = {"phase": "DEBATING"}
            draft = "STATUS: DEBATE [阶段二：方法细节确认]\n## Original\n"
            with mock.patch.object(co_pi, "run_agy_agent", side_effect=["", "no status header"]) as mocked:
                out, meta = co_pi.run_co_pi_blueprint_review(
                    task_dir=tdir,
                    draft_text=draft,
                    req_text="Req",
                    debate_text="Stage 1",
                    docs_text="env",
                    hint_block="local",
                    pm_block="",
                    prompts_dir=prompts_dir,
                    watch=watch,
                )
            self.assertEqual(mocked.call_count, 2)
            self.assertEqual(out, draft)
            self.assertTrue(meta["skipped"])
            self.assertEqual(meta["verdict"], "INVALID_OUTPUT")

            # Verify collect_local_probe includes Section 4 non-tabular deliverables & small JSON excerpt
            wdir = root / "local_ws"
            (wdir / "results").mkdir(parents=True)
            (wdir / "results" / "summary.json").write_text('{"pass": true, "n": 12}\n', encoding="utf-8")
            (wdir / "results" / "fig1.pdf").write_bytes(b"%PDF-1.4\n")
            probe_out = root / "probe_summary.txt"
            workflow_helpers.collect_local_probe(wdir, probe_out)
            ptxt = probe_out.read_text(encoding="utf-8")
            self.assertIn("=== 4. 关键非表格交付文件抽检", ptxt)
            self.assertIn("[DELIVERABLE] results/summary.json", ptxt)
            self.assertIn('"n": 12', ptxt)
            self.assertIn("[DELIVERABLE] results/fig1.pdf", ptxt)


class TestUpdater(unittest.TestCase):
    def test_update_check_cache_ttl_ancestor_guard_and_zip_mode(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cache_f = root / "cache.json"
            p_zip = root / "plug_zip"
            p_zip.mkdir()
            (p_zip / "plugin.json").write_text(
                json.dumps({"name": "lrw-bio-orchestrator", "version": "1.0.1", "repository": "https://github.com/zcl9602/lrw-bio-orchestrator"}),
                encoding="utf-8",
            )
            env_patch = {"LRW_BIO_UPDATE_CACHE": str(cache_f)}
            with (
                mock.patch.dict("os.environ", env_patch, clear=False),
                mock.patch.object(updater, "fetch_remote_latest", return_value={"mode": "zip", "remote_version": "1.2.0"}) as m_fetch,
            ):
                info1 = updater.check_plugin_update(force=False, plugin_root=p_zip)
                assert info1 is not None
                self.assertTrue(info1["has_update"])
                self.assertFalse(info1["from_cache"])
                self.assertIn("v1.0.1 → GitHub 最新 v1.2.0", updater.format_update_notice(info1))

                # Second call inside 24h TTL hits cache without network call
                info2 = updater.check_plugin_update(force=False, plugin_root=p_zip)
                assert info2 is not None
                self.assertTrue(info2["has_update"])
                self.assertTrue(info2["from_cache"])
                self.assertEqual(m_fetch.call_count, 1)

            # Git mode: when remote_sha is ancestor of local HEAD (developer ahead), has_update must be False
            p_git = root / "plug_git"
            (p_git / ".git").mkdir(parents=True)
            (p_git / "plugin.json").write_text(
                json.dumps({"name": "lrw-bio-orchestrator", "version": "1.0.1"}),
                encoding="utf-8",
            )
            cache_git = root / "cache_git.json"
            with (
                mock.patch.dict("os.environ", {"LRW_BIO_UPDATE_CACHE": str(cache_git)}, clear=False),
                mock.patch.object(
                    updater,
                    "get_local_plugin_info",
                    return_value={
                        "plugin_root": str(p_git),
                        "version": "1.0.1",
                        "repo_url": "https://github.com/zcl9602/lrw-bio-orchestrator",
                        "repo_slug": "zcl9602/lrw-bio-orchestrator",
                        "is_git": True,
                        "local_sha": "bbbbbbb1111111",
                        "branch": "main",
                    },
                ),
                mock.patch.object(
                    updater,
                    "fetch_remote_latest",
                    return_value={"mode": "git", "remote_sha": "aaaaaaa0000000", "remote_date": "2027-01-01", "remote_message": "old"},
                ),
                mock.patch.object(updater, "_is_remote_ancestor_of_head", return_value=True),
            ):
                info_ahead = updater.check_plugin_update(force=True, plugin_root=p_git)
                assert info_ahead is not None
                self.assertFalse(info_ahead["has_update"])

    def test_cmd_update_refuses_dirty_tree_and_fast_forwards_clean_repo(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            p_git = root / "plug"
            (p_git / ".git").mkdir(parents=True)
            (p_git / "plugin.json").write_text(json.dumps({"name": "lrw-bio-orchestrator", "version": "1.0.1"}), encoding="utf-8")
            args = daemon_runner.build_arg_parser().parse_args(["update"])

            base_info = {
                "plugin_root": str(p_git),
                "version": "1.0.1",
                "repo_url": "https://github.com/zcl9602/lrw-bio-orchestrator",
                "repo_slug": "zcl9602/lrw-bio-orchestrator",
                "is_git": True,
                "local_sha": "1111111",
                "remote_sha": "2222222",
                "branch": "main",
                "has_update": True,
            }
            # 1. Dirty worktree is refused
            with (
                mock.patch.object(updater, "find_plugin_root", return_value=p_git),
                mock.patch.object(updater, "check_plugin_update", return_value=base_info),
                mock.patch.object(updater, "_run_git", return_value=(0, " M README.md", "")),
                self.assertRaisesRegex(RuntimeError, "未提交本地改动"),
            ):
                updater.cmd_update(args)

            # 2. Clean main repo fast-forwards cleanly
            with (
                mock.patch.dict("os.environ", {"LRW_BIO_UPDATE_CACHE": str(root / "u_cache.json")}, clear=False),
                mock.patch.object(updater, "find_plugin_root", return_value=p_git),
                mock.patch.object(updater, "check_plugin_update", return_value=base_info),
                mock.patch.object(updater, "_run_git", side_effect=[(0, "", ""), (0, "Fast-forward", "")]) as m_git,
                mock.patch.object(updater, "get_local_plugin_info", return_value={**base_info, "local_sha": "2222222"}),
            ):
                updater.cmd_update(args)
            self.assertEqual(m_git.call_count, 2)
            self.assertEqual(m_git.call_args_list[1].args[1], ["pull", "--ff-only", "origin", "main"])


if __name__ == "__main__":
    unittest.main()
