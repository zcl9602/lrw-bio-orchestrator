"""Unit tests for gates, viz, and agy_client."""

from __future__ import annotations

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

from daemon_lib import agy_client, core, gates, viz  # noqa: E402


class TestGates(unittest.TestCase):
    def test_remote_entry_scripts_traps_and_smoke_exclusions(self) -> None:
        smoke_sh = gates.build_remote_smoke_entry_sh()
        self.assertIn("trap 'rm -f \"$TASK_ROOT/smoke_test/._run_smoke_lf.sh\"' EXIT", smoke_sh)

        daemon_sh = gates.build_remote_daemon_entry_sh({"run.sh": "abc"}, "#!/usr/bin/env bash\n")
        self.assertIn("trap 'rm -f \"$TASK_ROOT/scripts/._run_lf.sh\"' EXIT", daemon_sh)
        find_lines = [ln for ln in daemon_sh.splitlines() if ln.strip().startswith("find ")]
        self.assertEqual(len(find_lines), 3)
        for fln in find_lines:
            self.assertIn('-not -path "$TASK_ROOT/smoke_test*"', fln)

    def test_zero_token_pre_gate_todo_strings_except_and_verified_paths(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            scripts_dir = root / "scripts"
            scripts_dir.mkdir()
            server_doc = root / "hpc.md"
            server_doc.write_text(
                "# Server Profile: hpc\n- BACKEND: lrw\n\n"
                "## 已验证软件二进制绝对路径\n"
                "- samtools: /opt/bio/bin/samtools\n"
                "- badtool: [PROBED_NOT_FOUND（未安装）]\n",
                encoding="utf-8",
            )
            target = {"backend": "lrw", "lrw_route": "submit"}

            # 1. Catch TODO in comments, non-docstring banned strings, multiline/bare except, and PROBED_NOT_FOUND / relative _BIN
            (scripts_dir / "run.sh").write_text(
                "#!/usr/bin/env bash\n"
                "set -euo pipefail\n"
                "BAD_BIN='/opt/missing/badtool'\n"
                "REL_BIN='samtools'\n"
                "# TODO: finish later\n"
                "\"$BAD_BIN\" --version\n",
                encoding="utf-8",
            )
            (scripts_dir / "helper.py").write_text(
                '"""Docstring mentioning conda activate and 2>/dev/null and || true safely."""\n'
                "import subprocess\n"
                "def f():\n"
                '    """Another docstring with conda activate"""\n'
                "    # TODO: replace stub\n"
                "    try:\n"
                "        subprocess.run('conda activate env && ls 2>/dev/null || true', shell=True)\n"
                "    except (\n"
                "        ValueError,\n"
                "        TypeError,\n"
                "    ):\n"
                "        pass\n"
                "    try:\n"
                "        x = 1\n"
                "    except:\n"
                "        ...\n",
                encoding="utf-8",
            )
            errs = gates.zero_token_pre_gate(scripts_dir, server_doc, target)
            joined = "\n".join(errs)
            self.assertIn("TODO", joined)
            self.assertIn("conda activate", joined)
            self.assertIn("|| true", joined)
            self.assertIn("2>/dev/null", joined)
            self.assertIn("空 except 块", joined)
            self.assertIn("必须是以 '/' 开头的绝对路径", joined)

            # Even if a path appears on a [PROBED_NOT_FOUND] line, it must not be treated as verified
            server_doc.write_text(
                "# Server Profile: hpc\n- BACKEND: lrw\n\n"
                "## 已验证软件二进制绝对路径\n"
                "- samtools: /opt/bio/bin/samtools\n"
                "- ghost: [PROBED_NOT_FOUND /opt/ghost/bin/ghost]\n",
                encoding="utf-8",
            )
            (scripts_dir / "run.sh").write_text(
                "#!/usr/bin/env bash\n"
                "set -euo pipefail\n"
                "GHOST_BIN='/opt/ghost/bin/ghost'\n"
                "\"$GHOST_BIN\" --version\n",
                encoding="utf-8",
            )
            (scripts_dir / "helper.py").write_text(
                '"""Docstring with conda activate and || true and 2>/dev/null."""\n'
                "def ok():\n"
                "    try:\n"
                "        return 1\n"
                "    except ValueError as exc:\n"
                "        raise RuntimeError('fail') from exc\n",
                encoding="utf-8",
            )
            errs2 = gates.zero_token_pre_gate(scripts_dir, server_doc, target)
            self.assertTrue(any("GHOST_BIN" in e for e in errs2))
            self.assertFalse(any("helper.py" in e for e in errs2))

    def test_windows_msys_sandbox_bash_failure_is_skipped_not_syntax_error(self) -> None:
        smoke_entry = gates.build_remote_smoke_entry_sh()
        self.assertIn('for _sf in "$TASK_ROOT"/scripts/*.sh; do', smoke_entry)
        self.assertIn('bash -n "$_sf" || exit 78', smoke_entry)

        # 1. find_real_bash returns None when candidate fails MSYS sandbox startup probe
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

        # 2. Remote lrw gates must NEVER invoke local bash -n; local mode MUST strictly check in local env (never skip silently)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            scripts_dir = root / "scripts"
            smoke_dir = root / "state" / "smoke_test"
            scripts_dir.mkdir(parents=True)
            smoke_dir.mkdir(parents=True)
            server_doc = root / "hpc.md"
            server_doc.write_text("# hpc\n", encoding="utf-8")
            (scripts_dir / "run.sh").write_text("#!/usr/bin/env bash\nset -euo pipefail\necho ok\n", encoding="utf-8", newline="\n")
            (smoke_dir / "run_smoke.sh").write_text("#!/usr/bin/env bash\nset -euo pipefail\necho ok\n", encoding="utf-8", newline="\n")
            lrw_target = {"backend": "lrw", "lrw_route": "submit"}
            local_target = {"backend": "local"}

            with (
                mock.patch.object(gates, "find_real_bash", side_effect=AssertionError("lrw must not probe local bash")),
                mock.patch.object(gates.subprocess, "run", side_effect=AssertionError("lrw must not run local bash -n")),
            ):
                self.assertEqual(gates.zero_token_pre_gate(scripts_dir, server_doc, lrw_target), [])
                self.assertEqual(gates.zero_token_smoke_script_gate(smoke_dir, lrw_target), [])

            # In local mode, MSYS startup failure or missing local bash MUST fail the gate (never silently skip)
            with (
                mock.patch.object(gates, "find_real_bash", return_value=r"C:\Program Files\Git\bin\bash.exe"),
                mock.patch.object(gates.subprocess, "run", return_value=msys_err),
            ):
                msys_local_errs = gates.zero_token_pre_gate(scripts_dir, server_doc, local_target)
                self.assertTrue(any("无法启动 MSYS bash" in e for e in msys_local_errs), msg=str(msys_local_errs))

            with mock.patch.object(gates, "find_real_bash", return_value=None):
                no_bash_errs = gates.zero_token_pre_gate(scripts_dir, server_doc, local_target)
                self.assertTrue(any("未找到真实可用的 bash" in e for e in no_bash_errs), msg=str(no_bash_errs))

            # In local mode, real bash syntax errors are caught
            with (
                mock.patch.object(gates, "find_real_bash", return_value="/usr/bin/bash"),
                mock.patch.object(
                    gates.subprocess,
                    "run",
                    return_value=mock.MagicMock(returncode=2, stderr=b"bash: line 3: unexpected EOF\n"),
                ),
            ):
                pre_errs = gates.zero_token_pre_gate(scripts_dir, server_doc, local_target)
                self.assertTrue(any("Bash 语法错误" in e for e in pre_errs))

            # In local mode, PowerShell .ps1 scripts are syntax-checked in local PowerShell
            ps_dir = root / "scripts_ps"
            ps_dir.mkdir()
            (ps_dir / "run.ps1").write_text('$ErrorActionPreference = "Stop"\nWrite-Host "ok"\n', encoding="utf-8", newline="\n")
            with (
                mock.patch.object(gates.shutil, "which", return_value="powershell.exe"),
                mock.patch.object(gates.subprocess, "run", return_value=mock.MagicMock(returncode=0, stderr=b"", stdout=b"")),
            ):
                self.assertEqual(gates.zero_token_pre_gate(ps_dir, server_doc, local_target), [])
            with (
                mock.patch.object(gates.shutil, "which", return_value="powershell.exe"),
                mock.patch.object(gates.subprocess, "run", return_value=mock.MagicMock(returncode=1, stderr=b"Missing closing '}'\n", stdout=b"")),
            ):
                ps_errs = gates.zero_token_pre_gate(ps_dir, server_doc, local_target)
                self.assertTrue(any("PowerShell 语法错误" in e for e in ps_errs))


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


if __name__ == "__main__":
    unittest.main()
