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
from daemon_lib import commands, core, state, workflow, workflow_helpers  # noqa: E402


def _setup_minimal_prompts_and_servers(root: Path) -> tuple[Path, Path]:
    prompts_dir = root / "agents"
    servers_dir = root / "servers"
    prompts_dir.mkdir(parents=True, exist_ok=True)
    servers_dir.mkdir(parents=True, exist_ok=True)
    for fname in (
        "bio-architect.md",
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
                    if eng_round == 2:
                        p = tdir / "scripts" / "run.py"
                        p.write_text(p.read_text(encoding="utf-8").replace("V_5 = 5", "V_5 = 55"), encoding="utf-8")
                    return "ok"
                if role == "code_reviewer":
                    rev_calls.append(dict(kwargs))
                    out_f = kwargs["expected_output_file"]
                    assert isinstance(out_f, Path)
                    if len(rev_calls) == 1:
                        out_f.write_text("STATUS: REJECTED\nChange V_5 to 55\n", encoding="utf-8")
                        return "STATUS: REJECTED\n"
                    out_f.write_text("STATUS: APPROVED\n", encoding="utf-8")
                    return "STATUS: APPROVED\n"
                raise AssertionError(f"Unexpected role: {role}")

            with (
                mock.patch.object(workflow, "run_agy_agent", side_effect=_fake_agy),
                mock.patch.object(workflow, "check_engineer_smoke_test", return_value=("pass", None)),
            ):
                workflow.execute_workflow(tdir, args, is_resume=False)

            self.assertEqual(len(rev_calls), 2)
            # Round 1: full review (>=80 lines -> high, delta_instruction=None)
            self.assertIsNone(rev_calls[0]["delta_instruction"])
            self.assertEqual(rev_calls[0]["thinking"], "high")
            self.assertEqual(rev_calls[0]["session_key"], "code_reviewer")
            # Round 2: incremental review (small diff -> medium, delta_instruction carries diff & omits utils.py body)
            self.assertIsNotNone(rev_calls[1]["delta_instruction"])
            self.assertEqual(rev_calls[1]["thinking"], "medium")
            self.assertIn("+V_5 = 55", str(rev_calls[1]["delta_instruction"]))
            self.assertNotIn("K_40 = 40", str(rev_calls[1]["delta_instruction"]))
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
            ):
                workflow.execute_workflow(t_new, args_run, is_resume=False)
            self.assertEqual(rev_count, 1)


if __name__ == "__main__":
    unittest.main()
