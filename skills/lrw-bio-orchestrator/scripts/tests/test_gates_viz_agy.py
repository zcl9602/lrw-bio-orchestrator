"""Unit tests for runtime entry builders, viz, and agy_client."""

from __future__ import annotations

import datetime as dt
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from daemon_lib import agy_client, backends, core, smoke_remote, state, viz  # noqa: E402


class TestRuntimeEntryScripts(unittest.TestCase):
    def test_remote_entry_scripts_traps_and_smoke_exclusions(self) -> None:
        smoke_sh = smoke_remote.build_remote_smoke_entry_sh()
        self.assertIn("trap 'rm -f \"$TASK_ROOT/smoke_test/._run_smoke_lf.sh\"' EXIT", smoke_sh)
        self.assertIn('find "$TASK_ROOT/scripts" -type f -name \'*.sh\'', smoke_sh)
        self.assertIn('bash -n "$_sf" || exit 78', smoke_sh)
        self.assertIn('python3 -m py_compile "$_pf" || exit 78', smoke_sh)

        daemon_sh = backends.build_remote_daemon_entry_sh({"run.sh": "abc"}, "#!/usr/bin/env bash\n")
        self.assertIn("trap 'rm -f \"$TASK_ROOT/scripts/._run_lf.sh\"' EXIT", daemon_sh)
        self.assertIn("关键非表格交付文件抽检", daemon_sh)
        find_lines = [ln for ln in daemon_sh.splitlines() if ln.strip().startswith("find ")]
        self.assertGreaterEqual(len(find_lines), 4)
        for fln in find_lines:
            self.assertIn('-not -path "$TASK_ROOT/smoke_test*"', fln)

    def test_find_real_bash_skips_unusable_msys_sandbox_binary(self) -> None:
        msys_err = mock.MagicMock(
            returncode=1,
            stderr=b"0 [main] bash (123) NtCreateDirectoryObject: 0xC0000022\n",
        )
        with (
            mock.patch.dict(core._BASH_RUNNABLE_CACHE, {}, clear=True),
            mock.patch.object(core.shutil, "which", return_value=r"C:\Program Files\Git\bin\bash.exe"),
            mock.patch.object(core.subprocess, "run", return_value=msys_err),
        ):
            self.assertIsNone(core.find_real_bash())


class TestViz(unittest.TestCase):
    def _make_args(self, prompts_dir: Path, servers_dir: Path) -> mock.MagicMock:
        args = mock.MagicMock()
        args.prompts_dir = str(prompts_dir)
        args.servers_dir = str(servers_dir)
        args.viz_model = "helium"
        args.feedback = ""
        args.agy_bin = "agy"
        args.agy_mode = "stdin"
        args.mcp_bin = None
        return args

    def test_remote_viz_atomic_download_manifest_batch_and_helpers(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prompts_dir = root / "agents"
            servers_dir = root / "servers"
            prompts_dir.mkdir()
            servers_dir.mkdir()
            (prompts_dir / "bio-visual-designer.md").write_text("# designer\n", encoding="utf-8")
            (servers_dir / "hpc_a.md").write_text("# hpc_a\n", encoding="utf-8")

            tdir = root / "task_01"
            (tdir / "scripts").mkdir(parents=True)
            (tdir / "scripts" / "run.sh").write_text("#!/usr/bin/env bash\necho main\n", encoding="utf-8")
            (tdir / "scripts" / "viz_run.sh").write_text("#!/usr/bin/env bash\necho viz\n", encoding="utf-8")
            (tdir / "scripts" / "viz_helpers.py").write_text("X = 1\n", encoding="utf-8")
            (tdir / "scripts" / "plot_theme.R").write_text("theme_cns <- function() {}\n", encoding="utf-8")
            (tdir / "01_spec.md").write_text(
                "- BACKEND: lrw\n"
                "- WORKSPACE: hpc_a\n"
                "- LRW_ROUTE: submit\n"
                "- BATCH_PARTITION: fat\n"
                "- BATCH_QUEUE: normal\n"
                "- PBS_FLAVOR: pbs-pro\n"
                "## 1. Goal\n",
                encoding="utf-8",
            )

            # Pre-create stale temp file to verify unlink(missing_ok=True) before download
            fig_dst = tdir / "figures" / "sub" / "fig1.pdf"
            fig_dst.parent.mkdir(parents=True, exist_ok=True)
            stale_tmp = fig_dst.with_name(f".{fig_dst.name}.{os.getpid()}.tmp")
            stale_tmp.write_bytes(b"STALE_BYTES")

            uploaded_rel_paths: list[str] = []
            run_batches: list[dict[str, object]] = []
            downloaded_rel_paths: list[str] = []

            def _fake_bridge_call(name: str, call_args: dict[str, object]) -> dict[str, object]:
                if name == "workspace_write_file":
                    uploaded_rel_paths.append(str(call_args["relative_path"]))
                    return {"ok": True}
                if name == "workspace_run":
                    run_batches.append(dict(call_args.get("batch") or {}))
                    cmd_str = str(call_args["command"])
                    self.assertIn("._fig_manifest.txt", cmd_str)
                    return {"result": {"exit_code": 0, "stdout": "", "stderr": ""}}
                if name == "workspace_read_file":
                    self.assertTrue(str(call_args["relative_path"]).endswith("results/figures/._fig_manifest.txt"))
                    return {"content": "results/figures/._fig_manifest.txt\nresults/figures/sub/fig1.pdf\n"}
                if name == "workspace_download_file":
                    downloaded_rel_paths.append(str(call_args["relative_path"]))
                    lp = Path(str(call_args["local_path"]))
                    self.assertFalse(lp.exists(), "Pre-existing tmp_dst must be unlinked before download")
                    lp.write_bytes(b"%PDF-1.4\n")
                    return {"ok": True}
                raise AssertionError(f"Unexpected tool: {name}")

            bridge = mock.MagicMock()
            bridge.call_tool.side_effect = _fake_bridge_call
            ws_info = {
                "workspace_id": "ws-test-01",
                "name": "hpc_a",
                "node_execution_mode": "submit_only",
                "remote_work_dir": "/work/u",
                "scheduler": "slurm",
            }
            args = self._make_args(prompts_dir, servers_dir)

            with (
                mock.patch.object(viz, "run_agy_agent", return_value="=== VISUAL_RATIONALE ===\nok\n"),
                mock.patch.object(viz, "resolve_visual_memory_dir", return_value=root / "vm"),
            ):
                (root / "vm").mkdir()
                (root / "vm" / "cns_style_playbook.md").write_text("# pb\n", encoding="utf-8")
                (root / "vm" / "design_archive_log.md").write_text("# log\n", encoding="utf-8")
                viz.run_visual_designer_workflow(task_dir=tdir, args=args, bridge=bridge, ws_info=ws_info)

            self.assertIn("tasks/task_01/scripts/viz_run.sh", uploaded_rel_paths)
            self.assertIn("tasks/task_01/scripts/viz_helpers.py", uploaded_rel_paths)
            self.assertIn("tasks/task_01/scripts/plot_theme.R", uploaded_rel_paths)
            self.assertNotIn("tasks/task_01/scripts/run.sh", uploaded_rel_paths)

            self.assertEqual(run_batches[0].get("partition"), "fat")
            self.assertEqual(run_batches[0].get("queue"), "normal")
            self.assertEqual(run_batches[0].get("pbs_flavor"), "pbs-pro")

            self.assertEqual(downloaded_rel_paths, ["tasks/task_01/results/figures/sub/fig1.pdf"])
            self.assertEqual(fig_dst.read_bytes(), b"%PDF-1.4\n")
            self.assertFalse(stale_tmp.exists())

            # Test non-zero v_rc skips manifest read, and download failure cleans temp file
            bridge_fail = mock.MagicMock()
            bridge_fail.call_tool.side_effect = [
                {"ok": True},
                {"ok": True},
                {"ok": True},
                {"result": {"exit_code": 1, "stdout": "", "stderr": "boom"}},
            ]
            with (
                mock.patch.object(viz, "run_agy_agent", return_value="notes"),
                mock.patch.object(viz, "resolve_visual_memory_dir", return_value=root / "vm"),
            ):
                viz.run_visual_designer_workflow(task_dir=tdir, args=args, bridge=bridge_fail, ws_info=ws_info)
            called_tools = [c[0][0] for c in bridge_fail.call_tool.call_args_list]
            self.assertNotIn("workspace_read_file", called_tools)

            # Missing manifest is handled gracefully without crash
            bridge_missing_mf = mock.MagicMock()
            bridge_missing_mf.call_tool.side_effect = [
                {"ok": True},
                {"ok": True},
                {"ok": True},
                {"result": {"exit_code": 0, "stdout": "", "stderr": ""}},
                RuntimeError("file not found"),
            ]
            with (
                mock.patch.object(viz, "run_agy_agent", return_value="notes"),
                mock.patch.object(viz, "resolve_visual_memory_dir", return_value=root / "vm"),
            ):
                viz.run_visual_designer_workflow(task_dir=tdir, args=args, bridge=bridge_missing_mf, ws_info=ws_info)

            # Download exception cleans temp file
            bridge_dl_err = mock.MagicMock()

            def _dl_err_call(name: str, call_args: dict[str, object]) -> dict[str, object]:
                if name == "workspace_write_file":
                    return {"ok": True}
                if name == "workspace_run":
                    return {"result": {"exit_code": 0}}
                if name == "workspace_read_file":
                    return {"content": "results/figures/sub/fig2.pdf\n"}
                if name == "workspace_download_file":
                    Path(str(call_args["local_path"])).write_bytes(b"PARTIAL")
                    raise RuntimeError("network drop")
                raise AssertionError(name)

            bridge_dl_err.call_tool.side_effect = _dl_err_call
            with (
                mock.patch.object(viz, "run_agy_agent", return_value="notes"),
                mock.patch.object(viz, "resolve_visual_memory_dir", return_value=root / "vm"),
                self.assertRaisesRegex(RuntimeError, "network drop"),
            ):
                viz.run_visual_designer_workflow(task_dir=tdir, args=args, bridge=bridge_dl_err, ws_info=ws_info)
            fig2_dst = tdir / "figures" / "sub" / "fig2.pdf"
            self.assertFalse(fig2_dst.exists())
            self.assertEqual(list(fig2_dst.parent.glob("*.tmp")), [])

    def test_local_viz_preserves_subdirectories(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prompts_dir = root / "agents"
            servers_dir = root / "servers"
            prompts_dir.mkdir()
            servers_dir.mkdir()
            (prompts_dir / "bio-visual-designer.md").write_text("# designer\n", encoding="utf-8")
            (servers_dir / "local.md").write_text("# local\n", encoding="utf-8")

            tdir = root / "task_local"
            (tdir / "scripts").mkdir(parents=True)
            (tdir / "scripts" / "viz_run.py").write_text(
                "from pathlib import Path\n"
                "p = Path('results/figures/panel_a/fig1.pdf')\n"
                "p.parent.mkdir(parents=True, exist_ok=True)\n"
                "p.write_text('pdf', encoding='utf-8')\n"
                "Path('results/figures/._fig_manifest.txt').write_text('ignore', encoding='utf-8')\n",
                encoding="utf-8",
            )
            (tdir / "01_spec.md").write_text("- BACKEND: local\n## 1. Goal\n", encoding="utf-8")
            (root / "vm").mkdir()
            (root / "vm" / "cns_style_playbook.md").write_text("# pb\n", encoding="utf-8")
            (root / "vm" / "design_archive_log.md").write_text("# log\n", encoding="utf-8")
            args = self._make_args(prompts_dir, servers_dir)

            with (
                mock.patch.object(viz, "run_agy_agent", return_value="notes"),
                mock.patch.object(viz, "resolve_visual_memory_dir", return_value=root / "vm"),
            ):
                viz.run_visual_designer_workflow(task_dir=tdir, args=args)

            self.assertTrue((tdir / "figures" / "panel_a" / "fig1.pdf").is_file())
            self.assertFalse((tdir / "figures" / "._fig_manifest.txt").exists())


class TestAgyClient(unittest.TestCase):
    def test_stream_json_keeps_deltas_when_final_response_empty(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            events = [
                json.dumps({"event": "step_update", "step_update": {"step_type": "agent_response", "text_delta": "hello "}}),
                json.dumps({"event": "step_update", "step_update": {"step_type": "agent_response", "text_delta": "world"}}),
                json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "   "}}),
            ]
            code = "import sys\nfor ln in " + repr(events) + ":\n    print(ln, flush=True)\n"
            rc, parsed_text, _, final_res = agy_client._run_agy_stream_json_live(
                cmd=[sys.executable, "-c", code],
                stdin_bytes=b"",
                cwd=Path(td),
                role="engineer",
            )
            self.assertEqual(rc, 0)
            self.assertEqual(parsed_text, "hello world")
            self.assertIsNotNone(final_res)

    def test_fallback_clears_stale_cid_in_stream_and_arg_modes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            prompt_file = tdir / "bio-engineer.md"
            prompt_file.write_text("# engineer\n", encoding="utf-8")

            # 1. stream-json fallback without conversation_id clears stale cid
            watch_stream = {
                "task_dir": str(tdir),
                "phase": "CODE_WRITING",
                "conversations": {"engineer": {"id": "old-cid-1234", "model": "gemini-helium-xhigh"}},
            }
            with (
                mock.patch.dict(os.environ, {k: v for k, v in os.environ.items() if k != "AGY_CMD_TEMPLATE"}, clear=True),
                mock.patch.object(
                    agy_client,
                    "_run_agy_stream_json_live",
                    side_effect=[
                        (1, "", "expired session", {"status": "ERROR", "error": "expired"}),
                        (0, "fresh output", "", {"status": "SUCCESS", "response": "fresh output"}),
                    ],
                ),
            ):
                out = agy_client.run_agy_agent(
                    role="engineer",
                    model="helium",
                    thinking="xhigh",
                    system_prompt_file=prompt_file,
                    instruction="full",
                    delta_instruction="delta",
                    session_key="engineer",
                    watch=watch_stream,
                    task_dir=tdir,
                    agy_bin="agy",
                    agy_mode="stdin",
                )
            self.assertEqual(out, "fresh output")
            self.assertNotIn("engineer", watch_stream["conversations"])

            # 2. non-stream-json (--print) fallback clears stale cid
            watch_arg = {
                "task_dir": str(tdir),
                "phase": "CODE_WRITING",
                "conversations": {"engineer": {"id": "old-cid-5678", "model": "gemini-helium-xhigh"}},
            }
            fail_res = mock.MagicMock(returncode=1, stdout=b"", stderr=b"invalid conv")
            ok_res = mock.MagicMock(returncode=0, stdout=b"ok arg output", stderr=b"")
            with (
                mock.patch.dict(os.environ, {k: v for k, v in os.environ.items() if k != "AGY_CMD_TEMPLATE"}, clear=True),
                mock.patch.object(agy_client.subprocess, "run", side_effect=[fail_res, ok_res]),
            ):
                out_arg = agy_client.run_agy_agent(
                    role="engineer",
                    model="helium",
                    thinking="xhigh",
                    system_prompt_file=prompt_file,
                    instruction="full",
                    delta_instruction="delta",
                    session_key="engineer",
                    watch=watch_arg,
                    task_dir=tdir,
                    agy_bin="agy",
                    agy_mode="arg",
                )
            self.assertEqual(out_arg, "ok arg output")
            self.assertNotIn("engineer", watch_arg["conversations"])

    def test_read_first_status_line_handles_markdown_prefixes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "status.md"
            p.write_text("### **STATUS: PASS**\nbody\n", encoding="utf-8")
            self.assertEqual(agy_client.read_first_status_line(p), "STATUS: PASS")
            p.write_text("> - `STATUS: RETRY_CODE`\n", encoding="utf-8")
            self.assertEqual(agy_client.read_first_status_line(p), "STATUS: RETRY_CODE")

    def test_incremental_review_pack_small_diff_and_major_rewrite(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            scripts_dir = root / "scripts"
            state_dir = root / "state"
            scripts_dir.mkdir()
            state_dir.mkdir()
            spec_file = root / "01_spec.md"
            spec_file.write_text("- BACKEND: local\n## 1. Goal\n", encoding="utf-8")
            server_doc = root / "local.md"
            server_doc.write_text("# local\n- python3: /usr/bin/python3\n", encoding="utf-8")

            unchanged_src = "\n".join(f"U_{i} = {i}" for i in range(60)) + "\n"
            main_v1 = "\n".join(f"M_{i} = {i}" for i in range(60)) + "\n"
            (scripts_dir / "utils.py").write_text(unchanged_src, encoding="utf-8")
            (scripts_dir / "run.py").write_text(main_v1, encoding="utf-8")
            agy_client.save_review_baseline(state_dir, scripts_dir, sha256="sha1", attempt=1, rev_round=1)

            baseline = agy_client.load_review_baseline(state_dir)
            assert baseline is not None

            # Small edit: 1 line changed -> incremental review enabled
            main_v2 = main_v1.replace("M_10 = 10", "M_10 = 999")
            (scripts_dir / "run.py").write_text(main_v2, encoding="utf-8")
            pack = agy_client.build_incremental_review_pack(
                spec_file=spec_file,
                scripts_dir=scripts_dir,
                baseline_files=baseline["files"],
                prev_review_text="STATUS: REJECTED\nFix M_10",
                smoke_context="STATUS: PASS",
                server_doc=server_doc,
                target_backend="local",
                attempt=1,
                rev_round=2,
            )
            self.assertTrue(pack["use_incremental"])
            self.assertEqual(pack["unchanged_files"], ["utils.py"])
            self.assertEqual(pack["changed_files"], ["run.py"])
            self.assertLess(pack["changed_lines"], 10)
            self.assertIn("【增量复审", pack["delta_instruction"])
            self.assertIn("-M_10 = 10", pack["delta_instruction"])
            self.assertIn("+M_10 = 999", pack["delta_instruction"])
            self.assertNotIn("U_45 = 45", pack["delta_instruction"])
            self.assertNotIn("U_45 = 45", pack["fallback_instruction"])
            self.assertIn("Fix M_10", pack["fallback_instruction"])

            # Major rewrite (>35% and >=80 changed lines) -> falls back to full review
            rewritten = "\n".join(f"NEW_LINE_{i} = {i}" for i in range(100)) + "\n"
            (scripts_dir / "run.py").write_text(rewritten, encoding="utf-8")
            pack_big = agy_client.build_incremental_review_pack(
                spec_file=spec_file,
                scripts_dir=scripts_dir,
                baseline_files=baseline["files"],
                prev_review_text="STATUS: REJECTED",
                smoke_context="STATUS: PASS",
                server_doc=server_doc,
                target_backend="local",
                attempt=1,
                rev_round=2,
            )
            self.assertFalse(pack_big["use_incremental"])

    def test_cross_tier_session_reuse_and_idle_ttl_rollover(self) -> None:
        self.assertEqual(core.model_family_base("gemini-4-neon-high"), "gemini-4-neon")
        self.assertEqual(core.model_family_base("gemini-4-neon-medium"), "gemini-4-neon")
        self.assertNotEqual(core.model_family_base("gemini-4-neon-high"), core.model_family_base("gemini-helium-xhigh"))

        now_utc = dt.datetime.now(dt.timezone.utc)
        fresh_ts = (now_utc - dt.timedelta(minutes=5)).isoformat(timespec="seconds")
        stale_ts = (now_utc - dt.timedelta(minutes=120)).isoformat(timespec="seconds")

        # 1. Warm session across neon high -> neon medium reuses the same conversation_id
        watch_warm = {
            "conversations": {
                "code_reviewer": {"id": "rev-warm-001", "model": "gemini-4-neon-high", "updated_at": fresh_ts}
            }
        }
        warm_cid, exp_cid, idle_s = state.get_saved_conversation_state(watch_warm, "code_reviewer", "gemini-4-neon-medium")
        self.assertEqual(warm_cid, "rev-warm-001")
        self.assertIsNone(exp_cid)
        self.assertIsNotNone(idle_s)
        # Different model family must not match
        self.assertEqual(
            state.get_saved_conversation_state(watch_warm, "code_reviewer", "gemini-helium-xhigh"),
            (None, None, None),
        )

        # 2. Idle-expired session (>55 min) returns expired_cid instead of warm_cid
        watch_stale = {
            "conversations": {
                "engineer": {"id": "eng-stale-999", "model": "gemini-helium-xhigh", "updated_at": stale_ts}
            }
        }
        warm_cid2, exp_cid2, idle_s2 = state.get_saved_conversation_state(watch_stale, "engineer", "gemini-helium-xhigh")
        self.assertIsNone(warm_cid2)
        self.assertEqual(exp_cid2, "eng-stale-999")
        self.assertIsNotNone(idle_s2)
        assert idle_s2 is not None
        self.assertGreater(idle_s2, 3300)

        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            rev_prompt = tdir / "bio-code-reviewer.md"
            rev_prompt.write_text("# reviewer\n", encoding="utf-8")
            eng_prompt = tdir / "bio-engineer.md"
            eng_prompt.write_text("# engineer\n", encoding="utf-8")

            # Verify run_agy_agent resumes rev-warm-001 when tier drops high -> medium
            seen_cmds: list[list[str]] = []
            seen_prompts: list[str] = []

            def _fake_stream(*, cmd: list[str], stdin_bytes: bytes, cwd: Path, role: str):
                seen_cmds.append(cmd)
                payload = json.loads(stdin_bytes.decode("utf-8"))
                seen_prompts.append(payload["message"]["content"])
                return 0, "STATUS: APPROVED\n- ok", "", {"status": "SUCCESS", "response": "STATUS: APPROVED\n- ok", "conversation_id": "rev-warm-001"}

            with (
                mock.patch.dict(os.environ, {k: v for k, v in os.environ.items() if k != "AGY_CMD_TEMPLATE"}, clear=True),
                mock.patch.object(agy_client, "_run_agy_stream_json_live", side_effect=_fake_stream),
            ):
                agy_client.run_agy_agent(
                    role="code_reviewer",
                    model="neon",
                    thinking="medium",
                    system_prompt_file=rev_prompt,
                    instruction="FULL_FALLBACK",
                    delta_instruction="DELTA_REVIEW",
                    session_key="code_reviewer",
                    watch=watch_warm,
                    task_dir=tdir,
                    agy_bin="agy",
                    agy_mode="stdin",
                )
            self.assertEqual(len(seen_cmds), 1)
            self.assertIn("--conversation", seen_cmds[0])
            self.assertIn("rev-warm-001", seen_cmds[0])
            self.assertIn("gemini-4-neon-medium", seen_cmds[0])
            self.assertIn("DELTA_REVIEW", seen_prompts[0])
            self.assertNotIn("FULL_FALLBACK", seen_prompts[0])

            # Verify run_agy_agent opens fresh session with @[conversation:eng-stale-999] on idle expiry
            seen_cmds.clear()
            seen_prompts.clear()

            def _fake_stream_fresh(*, cmd: list[str], stdin_bytes: bytes, cwd: Path, role: str):
                seen_cmds.append(cmd)
                payload = json.loads(stdin_bytes.decode("utf-8"))
                seen_prompts.append(payload["message"]["content"])
                return 0, "fixed", "", {"status": "SUCCESS", "response": "fixed", "conversation_id": "eng-fresh-002"}

            with (
                mock.patch.dict(os.environ, {k: v for k, v in os.environ.items() if k != "AGY_CMD_TEMPLATE"}, clear=True),
                mock.patch.object(agy_client, "_run_agy_stream_json_live", side_effect=_fake_stream_fresh),
            ):
                agy_client.run_agy_agent(
                    role="engineer",
                    model="helium",
                    thinking="xhigh",
                    system_prompt_file=eng_prompt,
                    instruction="FRESH_SPEC_AND_ERROR",
                    delta_instruction="STALE_DELTA",
                    session_key="engineer",
                    watch=watch_stale,
                    task_dir=tdir,
                    agy_bin="agy",
                    agy_mode="stdin",
                )
            self.assertEqual(len(seen_cmds), 1)
            self.assertNotIn("--conversation", seen_cmds[0])
            self.assertIn("--print-timeout", seen_cmds[0])
            self.assertIn("--settings", seen_cmds[0])
            self.assertIn("@[conversation:eng-stale-999]", seen_prompts[0])
            self.assertIn("严禁调用任何 lrworkspace MCP 工具", seen_prompts[0])
            self.assertIn("FRESH_SPEC_AND_ERROR", seen_prompts[0])
            self.assertEqual(watch_stale["conversations"]["engineer"]["id"], "eng-fresh-002")

            # Verify max_turns triggers rollover even inside the warm cache window, and subagent summary section is stripped
            stripped = core.strip_subagent_summary_section("Body line\n\n## 向主界面同步摘要协议\nSubagent only text\n")
            self.assertEqual(stripped, "Body line")
            watch_many_turns = {
                "conversations": {
                    "engineer": {"id": "eng-long-777", "model": "gemini-helium-xhigh", "turns": 6, "updated_at": fresh_ts}
                }
            }
            w_cid, e_cid, _ = state.get_saved_conversation_state(watch_many_turns, "engineer", "gemini-helium-xhigh")
            self.assertIsNone(w_cid)
            self.assertEqual(e_cid, "eng-long-777")


if __name__ == "__main__":
    unittest.main()
