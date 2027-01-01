"""Unit tests for core, mcp_bridge, env_probe, state, backends, and smoke_remote."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent
SKILL_DIR = SCRIPTS_DIR.parent
COPY_ROOT = SKILL_DIR.parent.parent
IS_PLUGIN_COPY = (COPY_ROOT / "plugin.json").is_file()

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from daemon_lib import backends, core, env_probe, mcp_bridge, smoke_remote, state  # noqa: E402


FAKE_MCP_SERVER_CODE = r"""
import json
import sys
import time

for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    req = json.loads(raw)
    rid = req.get("id")
    method = req.get("method")
    if method == "initialize":
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"serverInfo": {"name": "fake"}}}) + "\n")
        sys.stdout.flush()
    elif method == "tools/call":
        params = req.get("params") or {}
        tname = params.get("name")
        args = params.get("arguments") or {}
        if tname == "noisy_json":
            sys.stdout.write("BANNER: starting helper\n")
            sys.stdout.write("[1, 2, 3]\n")
            sys.stdout.write(json.dumps({
                "jsonrpc": "2.0",
                "id": rid,
                "result": {"content": [{"type": "text", "text": json.dumps({"ok": True})}]},
            }) + "\n")
            sys.stdout.flush()
        elif tname == "slow_tool":
            time.sleep(float(args.get("sleep", 0.2)))
            sys.stdout.write(json.dumps({
                "jsonrpc": "2.0",
                "id": rid,
                "result": {"content": [{"type": "text", "text": json.dumps({"done": True})}]},
            }) + "\n")
            sys.stdout.flush()
        elif tname == "list_tool":
            sys.stdout.write(json.dumps({
                "jsonrpc": "2.0",
                "id": rid,
                "result": {"content": [{"type": "text", "text": "[1, 2, 3]"}]},
            }) + "\n")
            sys.stdout.flush()
"""


def _make_fake_bridge_with_server(tmp_path: Path) -> mcp_bridge.LrwMcpBridge:
    srv = tmp_path / "fake_mcp.py"
    srv.write_text(FAKE_MCP_SERVER_CODE, encoding="utf-8")
    real_popen = mcp_bridge.subprocess.Popen

    def _fake_popen(cmd: list[str], **kwargs: object) -> object:
        return real_popen([sys.executable, "-u", str(srv)], **kwargs)

    with (
        mock.patch.object(mcp_bridge, "discover_lrw_mcp_config", return_value=(str(srv), {})),
        mock.patch.object(mcp_bridge.subprocess, "Popen", side_effect=_fake_popen),
    ):
        return mcp_bridge.LrwMcpBridge(str(srv))


class TestMcpBridge(unittest.TestCase):
    def _make_stub_bridge(self, statuses: list[str | None]) -> mcp_bridge.LrwMcpBridge:
        br = object.__new__(mcp_bridge.LrwMcpBridge)
        seq = list(statuses)

        def _fake_call(name: str, arguments: dict[str, object]) -> dict[str, object]:
            if name == "workspace_discover":
                return {
                    "workspaces": [{
                        "workspace_id": "ws-test-01",
                        "name": "hpc_test",
                        "remote_host": "cluster.example.org",
                        "authorized": True,
                        "node_execution_mode": "submit_only",
                        "authentication_ready": False,
                    }]
                }
            if name == "workspace_diagnose_list":
                return {"workspaces": [{"workspace_id": "ws-test-01", "scheduler": "slurm"}]}
            if name == "workspace_login":
                return {"request_id": "req-01"}
            if name == "workspace_login_status":
                return {"status": seq.pop(0)}
            raise AssertionError(f"Unexpected tool call: {name}")

        br.call_tool = _fake_call  # type: ignore[method-assign]
        return br

    def test_ensure_workspace_ready_accepts_connecting_and_fails_on_terminal(self) -> None:
        br = self._make_stub_bridge(["pending", "connecting", "authenticated"])
        with mock.patch.object(mcp_bridge.time, "sleep", return_value=None):
            ws = br.ensure_workspace_ready("hpc_test", allow_login_popup=True)
        self.assertTrue(ws["authentication_ready"])
        self.assertEqual(ws["scheduler"], "slurm")

        for term_status in ("failed", "cancelled", "canceled", "expired", "error", "logged_out"):
            with self.subTest(status=term_status):
                bad_br = self._make_stub_bridge(["connecting", term_status])
                with (
                    mock.patch.object(mcp_bridge.time, "sleep", return_value=None),
                    self.assertRaises(RuntimeError),
                ):
                    bad_br.ensure_workspace_ready("hpc_test", allow_login_popup=True)

    def test_rpc_ignores_non_json_supports_timeout_rejects_non_dict_and_closes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            br = _make_fake_bridge_with_server(Path(td))
            try:
                res = br.call_tool("noisy_json", {})
                self.assertEqual(res, {"ok": True})
                self.assertTrue(any("[non-json stdout]" in ln for ln in br._stderr_ring))
                self.assertTrue(any("[non-dict stdout]" in ln for ln in br._stderr_ring))

                with self.assertRaises(TimeoutError):
                    br._rpc("tools/call", {"name": "slow_tool", "arguments": {"sleep": 0.4}}, read_timeout_sec=0.05)

                # Wait slightly for the slow response to drain, then verify None timeout works cleanly
                res_slow = br.call_tool("slow_tool", {"sleep": 0.1})
                self.assertEqual(res_slow, {"done": True})

                with self.assertRaisesRegex(RuntimeError, "非 JSON 对象"):
                    br.call_tool("list_tool", {})
            finally:
                br.close()

    def test_close_terminates_and_kills_stuck_process(self) -> None:
        br = object.__new__(mcp_bridge.LrwMcpBridge)
        fake_proc = mock.MagicMock()
        fake_proc.poll.return_value = None
        fake_proc.stdin = mock.MagicMock()
        fake_proc.wait.side_effect = [RuntimeError("stdin wait fail"), RuntimeError("term wait fail"), 0]
        br.proc = fake_proc
        br.close()
        fake_proc.terminate.assert_called_once()
        fake_proc.kill.assert_called_once()
        self.assertEqual(fake_proc.wait.call_count, 3)


class TestEnvProbe(unittest.TestCase):
    def test_parse_workspace_env_snapshot_and_auto_probe_conditional_timestamp(self) -> None:
        found: dict[str, str] = {}
        snap = {
            "programs": [
                {"name": "samtools", "path": "/opt/bio/bin/samtools", "version": "1.19"},
                {"name": "awk", "path": "/usr/bin/awk"},
                {"name": "ControlPanel", "path": "/usr/bin/ControlPanel"},
                {"name": "ModemManager", "path": "/usr/sbin/ModemManager"},
                {"name": "mmls", "path": "/usr/lpp/mmfs/bin/mmls"},
                {"name": "badrel", "path": "bin/badrel"},
            ],
            "runtimes": [
                {"kind": "Python", "version": "3.11", "path": "/opt/pixi/bin/python3"},
            ],
            "tools": {"legacy_tool": "/usr/local/bin/legacy_tool"},
        }
        cnt = env_probe._parse_workspace_env_snapshot(snap, found)
        self.assertEqual(cnt, 4)
        self.assertEqual(found["samtools"], "/opt/bio/bin/samtools")
        self.assertEqual(found["awk"], "/usr/bin/awk")
        self.assertEqual(found["python3"], "/opt/pixi/bin/python3")
        self.assertEqual(found["legacy_tool"], "/usr/local/bin/legacy_tool")
        self.assertNotIn("badrel", found)
        self.assertNotIn("ControlPanel", found)
        self.assertNotIn("ModemManager", found)
        self.assertNotIn("mmls", found)

        # Verify extract_relevant_server_doc trims bloated server profiles to task-relevant entries
        with tempfile.TemporaryDirectory() as td_trim:
            bloated = Path(td_trim) / "huge.md"
            tool_lines = [f"- sysjunk_{i}: /usr/bin/sysjunk_{i}" for i in range(300)]
            tool_lines.extend([
                "- hyphy: /opt/bio/bin/hyphy",
                "- iqtree3: /opt/bio/bin/iqtree3",
                "- pixi: /opt/pixi/bin/pixi",
            ])
            bloated.write_text(
                "# Server Profile: huge\n- BACKEND: lrw\n- SCHEDULER: slurm\n\n"
                "## 已验证软件二进制绝对路径\n" + "\n".join(tool_lines) + "\n",
                encoding="utf-8",
            )
            trimmed = env_probe.extract_relevant_server_doc(bloated, "Run hyphy and iqtree3 on codons")
            self.assertIn("- hyphy: /opt/bio/bin/hyphy", trimmed)
            self.assertIn("- iqtree3: /opt/bio/bin/iqtree3", trimmed)
            self.assertIn("- pixi: /opt/pixi/bin/pixi", trimmed)
            self.assertNotIn("sysjunk_42", trimmed)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws_info = {
                "workspace_id": "ws-test-01",
                "name": "hpc_a",
                "remote_host": "hpc.example.org",
                "remote_work_dir": "/work/user_a",
                "node_execution_mode": "submit_only",
            }

            # Case 1: workspace_env succeeds
            doc_ok = root / "hpc_a.md"
            bridge_ok = mock.MagicMock()
            bridge_ok.call_tool.side_effect = [
                {"scheduler": "slurm", "partitions": [], "nodes": []},
                {
                    "programs": [{"name": "samtools", "path": "/opt/bin/samtools"}],
                    "runtimes": [{"kind": "R", "path": "/opt/bin/Rscript"}],
                },
            ]
            env_probe.auto_probe_lrw_environment(bridge_ok, ws_info, doc_ok, extra_tools=["missing_tool"])
            txt_ok = doc_ok.read_text(encoding="utf-8")
            self.assertIn("AUTO_PROBED_AT:", txt_ok)
            self.assertIn("- samtools: /opt/bin/samtools", txt_ok)
            self.assertIn("- Rscript: /opt/bin/Rscript", txt_ok)
            self.assertIn("- missing_tool: [PROBED_NOT_FOUND", txt_ok)
            self.assertFalse(env_probe.server_doc_needs_bootstrap(doc_ok))

            # Case 2: workspace_env fails -> AUTO_PROBED_AT must be omitted
            doc_fail = root / "hpc_fail.md"
            bridge_fail = mock.MagicMock()
            bridge_fail.call_tool.side_effect = [
                {"scheduler": "slurm", "partitions": [], "nodes": []},
                RuntimeError("rpc error"),
            ]
            env_probe.auto_probe_lrw_environment(bridge_fail, ws_info, doc_fail)
            txt_fail = doc_fail.read_text(encoding="utf-8")
            self.assertNotIn("AUTO_PROBED_AT:", txt_fail)
            self.assertTrue(env_probe.server_doc_needs_bootstrap(doc_fail))

    def test_harvest_engineer_env_updates_direct_merge_and_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            scripts_dir = root / "scripts"
            scripts_dir.mkdir()
            (scripts_dir / "run.sh").write_text(
                "#!/usr/bin/env bash\n"
                "set -euo pipefail\n"
                "NEWTOOL_BIN='/opt/custom/bin/newtool'\n"
                "RELTOOL_BIN='relative/badtool'\n",
                encoding="utf-8",
            )
            doc_path = root / "hpc.md"
            doc_path.write_text(
                "# Server Profile: hpc\n- BACKEND: lrw\n\n"
                "## 已验证软件二进制绝对路径（由守护进程自动探测维护，脚本前 25 行直接引用）\n"
                "- bash: /bin/bash\n",
                encoding="utf-8",
            )
            target = {"backend": "lrw"}
            with mock.patch.object(env_probe, "auto_probe_lrw_environment") as mocked_probe:
                env_probe.harvest_engineer_env_updates(scripts_dir, doc_path, target, bridge=None, ws_info=None)
                mocked_probe.assert_not_called()
            merged = doc_path.read_text(encoding="utf-8")
            self.assertIn("- newtool: /opt/custom/bin/newtool", merged)
            self.assertNotIn("badtool", merged)

            # Fallback when server_doc is missing or has empty header
            missing_doc = root / "missing.md"
            bridge = mock.MagicMock()
            ws_info = {"workspace_id": "ws-test-01", "name": "hpc"}
            with mock.patch.object(env_probe, "auto_probe_lrw_environment") as mocked_probe:
                env_probe.harvest_engineer_env_updates(scripts_dir, missing_doc, target, bridge=bridge, ws_info=ws_info)
                mocked_probe.assert_called_once()

            empty_hdr_doc = root / "empty_hdr.md"
            empty_hdr_doc.write_text("## 已验证软件\n- bash: /bin/bash\n", encoding="utf-8")
            with mock.patch.object(env_probe, "auto_probe_lrw_environment") as mocked_probe:
                env_probe.harvest_engineer_env_updates(scripts_dir, empty_hdr_doc, target, bridge=bridge, ws_info=ws_info)
                mocked_probe.assert_called_once()


class TestCoreAndState(unittest.TestCase):
    def test_core_config_priority_and_removed_symbol(self) -> None:
        self.assertFalse(hasattr(core, "parse_agy_stream_json"))
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_home = root / "home"
            fake_cwd = root / "cwd"
            (fake_home / ".agent").mkdir(parents=True)
            fake_cwd.mkdir(parents=True)

            global_bin = root / "global_mcp"
            local_bin = root / "local_mcp"
            global_bin.write_text("g", encoding="utf-8")
            local_bin.write_text("l", encoding="utf-8")

            (fake_home / ".agent" / "mcp.json").write_text(
                json.dumps({
                    "mcpServers": {
                        "lrw-bio-orchestrator_lrworkspace": {
                            "command": str(global_bin),
                            "env": {"LRW_TEST_ENV": "from_global"},
                        }
                    }
                }),
                encoding="utf-8",
            )
            (fake_cwd / "mcp_config.json").write_text(
                json.dumps({
                    "mcpServers": {
                        "lrworkspace": {"command": str(local_bin), "env": {"LRW_TEST_ENV": "from_cwd"}}
                    }
                }),
                encoding="utf-8",
            )
            env_clean = {k: v for k, v in os.environ.items() if k not in ("LRWORKSPACE_MCP_BIN", "LRW_TEST_ENV")}
            env_clean["USERNAME"] = ""
            with (
                mock.patch.dict(os.environ, env_clean, clear=True),
                mock.patch.object(core.Path, "home", return_value=fake_home),
                mock.patch.object(core, "_iter_candidate_roots", return_value=[fake_cwd]),
            ):
                resolved, extra = core.discover_lrw_mcp_config()
            self.assertEqual(Path(resolved).resolve(), global_bin.resolve())
            self.assertEqual(extra.get("LRW_TEST_ENV"), "from_global")

    def test_state_parse_spec_header_and_save_watch_state_atomic(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            spec = tdir / "01_spec.md"
            spec.write_text(
                "- **BACKEND**: `lrw`\n"
                "* *LRW_ROUTE*: `submit`\n"
                "- WORKSPACE: `cluster_a`\n"
                "## 1. Goal\n",
                encoding="utf-8",
            )
            meta = state.parse_spec_header(spec)
            self.assertEqual(meta["BACKEND"], "lrw")
            self.assertEqual(meta["LRW_ROUTE"], "submit")
            self.assertEqual(meta["WORKSPACE"], "cluster_a")

            state.save_watch_state(tdir, {"phase": "INIT", "attempt": 1})
            self.assertTrue((tdir / "state" / "job_watch.json").is_file())
            self.assertEqual(list((tdir / "state").glob("job_watch.*.tmp")), [])

            with (
                mock.patch.object(Path, "replace", side_effect=OSError("replace failed")),
                self.assertRaises(OSError),
            ):
                state.save_watch_state(tdir, {"phase": "RUNNING", "attempt": 1})
            self.assertEqual(list((tdir / "state").glob("job_watch.*.tmp")), [])

            # denoise_log_text handles max_lines <= 20 cleanly without slice inversion/duplication
            many = "\n".join(f"log_line_{i:03d}" for i in range(60))
            out15 = state.denoise_log_text(many, max_lines=15)
            out_lines = out15.splitlines()
            self.assertLessEqual(len(out_lines), 16)
            self.assertEqual(out_lines[0], "log_line_000")
            self.assertEqual(out_lines[-1], "log_line_059")
            self.assertEqual(out15.count("log_line_010"), 0)

            # TaskProcessLock blocks live foreign PID and reclaims dead PID
            lock_f = tdir / "state" / "daemon.lock"
            lock_f.write_text(json.dumps({"pid": 999999, "acquired_at": "2026-01-01T00:00:00Z"}), encoding="utf-8")
            with (
                mock.patch.object(state, "is_local_pid_alive", return_value=True),
                self.assertRaisesRegex(RuntimeError, "已拒绝双开"),
            ):
                with state.TaskProcessLock(tdir):
                    pass
            with mock.patch.object(state, "is_local_pid_alive", return_value=False):
                with state.TaskProcessLock(tdir):
                    self.assertTrue(lock_f.is_file())
            self.assertFalse(lock_f.exists())


class TestBackendsAndSmokeRemote(unittest.TestCase):
    def test_launch_lrw_job_submit_only_auto_and_unknown_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            (tdir / "scripts").mkdir()
            (tdir / "scripts" / "run.sh").write_text("#!/usr/bin/env bash\nset -euo pipefail\necho ok\n", encoding="utf-8")

            ws_info = {
                "workspace_id": "ws-test-01",
                "name": "hpc_sub",
                "remote_host": "hpc.example.org",
                "remote_work_dir": "/work/proj",
                "node_execution_mode": "submit_only",
                "scheduler": "slurm",
            }
            target = {
                "backend": "lrw",
                "work_subdir": "tasks/demo",
                "lrw_route": "auto",
                "batch": {},
            }

            # 1. submit_only + auto -> execution_path="submit" with default jobname
            bridge_sub = mock.MagicMock()
            bridge_sub.call_tool.side_effect = [
                {"ok": True},
                {"ok": True},
                {"job_id": "12345", "batch": {"cpu": 1}},
            ]
            rec = backends.launch_lrw_job(bridge_sub, ws_info, tdir, target, {"run.sh": "abc"})
            self.assertEqual(rec["job_id"], "12345")
            run_call_args = bridge_sub.call_tool.call_args_list[2][0][1]
            self.assertEqual(run_call_args["execution_path"], "submit")
            self.assertTrue(run_call_args["batch"]["jobname"])

            # 2. unknown task startup persists receipt & UNKNOWN_NEEDS_CHECK
            bridge_unk = mock.MagicMock()
            bridge_unk.call_tool.side_effect = [
                {"ok": True},
                {"ok": True},
                {"task_id": "tsk-99", "status": "unknown", "start_error": "ssh timeout"},
            ]
            watch: dict[str, object] = {"task_dir": str(tdir), "phase": "APPROVED", "attempt": 1}
            with self.assertRaises(RuntimeError):
                backends.launch_lrw_job(bridge_unk, ws_info, tdir, target, {"run.sh": "abc"}, watch=watch)
            saved = state.load_watch_state(tdir)
            self.assertEqual(saved["phase"], "UNKNOWN_NEEDS_CHECK")
            self.assertEqual(saved["receipt"]["task_id"], "tsk-99")

    def test_smoke_remote_cancel_ssh_node_and_mem_parity(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            (tdir / "scripts").mkdir()
            (tdir / "scripts" / "run.sh").write_text("#!/usr/bin/env bash\nset -euo pipefail\necho ok\n", encoding="utf-8")
            (tdir / "state" / "smoke_test").mkdir(parents=True)
            (tdir / "state" / "smoke_test" / "run_smoke.sh").write_text("#!/usr/bin/env bash\nset -euo pipefail\necho ok\n", encoding="utf-8")
            smoke_file = tdir / "state" / "smoke_test.md"

            # 1. Timeout cancels scheduler_job and warns cleanly if cancel fails
            ws_submit = {
                "workspace_id": "ws-test-01",
                "name": "hpc_sub",
                "remote_host": "hpc.example.org",
                "remote_work_dir": "/work/proj",
                "node_execution_mode": "submit_only",
                "scheduler": "slurm",
            }
            target_sub = {"backend": "lrw", "workspace": "hpc_sub", "work_subdir": "tasks/demo", "lrw_route": "submit", "batch": {"cpu": 2, "mem": "16GB"}}
            bridge_to = mock.MagicMock()

            def _to_calls(name: str, args: dict[str, object]) -> dict[str, object]:
                if name == "workspace_write_file":
                    return {"ok": True}
                if name == "workspace_run":
                    return {"job_id": "777"}
                if name == "workspace_diagnose_job":
                    return {"state": "PENDING"}
                if name == "workspace_slurm_cancel":
                    raise RuntimeError("cancel rpc down")
                raise AssertionError(name)

            bridge_to.call_tool.side_effect = _to_calls
            with self.assertRaisesRegex(RuntimeError, "等待超过"):
                smoke_remote.run_remote_smoke_test(bridge_to, ws_submit, tdir, target_sub, smoke_file, poll_sec=1, max_wait_sec=0)
            cancel_calls = [c for c in bridge_to.call_tool.call_args_list if c[0][0] == "workspace_slurm_cancel"]
            self.assertEqual(len(cancel_calls), 1)
            self.assertEqual(cancel_calls[0][0][1]["job_id"], "777")

            # 2. SSH branch passes compute_node; verify mem policy per copy
            ws_ssh = {**ws_submit, "node_execution_mode": "compute_ssh"}
            target_ssh = {"backend": "lrw", "workspace": "hpc_sub", "work_subdir": "tasks/demo", "lrw_route": "auto", "compute_node": "cn07", "batch": {"cpu": 2, "mem": "16GB"}}
            bridge_ssh = mock.MagicMock()

            def _ssh_calls(name: str, args: dict[str, object]) -> dict[str, object]:
                if name == "workspace_write_file":
                    return {"ok": True}
                if name == "workspace_run":
                    return {"compute_node": "cn07", "result": {"exit_code": 0, "stdout": "ok", "stderr": ""}}
                raise AssertionError(name)

            bridge_ssh.call_tool.side_effect = _ssh_calls
            ok, _ = smoke_remote.run_remote_smoke_test(bridge_ssh, ws_ssh, tdir, target_ssh, smoke_file)
            self.assertTrue(ok)
            ssh_run_args = [c[0][1] for c in bridge_ssh.call_tool.call_args_list if c[0][0] == "workspace_run"][0]
            self.assertEqual(ssh_run_args["compute_node"], "cn07")

            # Verify unified global mem/time policy: default omitted when unspecified; normalized when explicitly provided
            captured_batches: list[dict[str, object]] = []
            bridge_mem = mock.MagicMock()

            def _mem_calls(name: str, args: dict[str, object]) -> dict[str, object]:
                if name == "workspace_write_file":
                    return {"ok": True}
                if name == "workspace_run":
                    captured_batches.append(dict(args.get("batch") or {}))
                    return {"result": {"exit_code": 0, "stdout": "ok", "stderr": ""}}
                raise AssertionError(name)

            bridge_mem.call_tool.side_effect = _mem_calls
            target_default = {"backend": "lrw", "workspace": "hpc_sub", "work_subdir": "tasks/demo", "lrw_route": "submit", "batch": {"cpu": 2}}
            smoke_remote.run_remote_smoke_test(bridge_mem, ws_submit, tdir, target_default, smoke_file)
            self.assertNotIn("mem", captured_batches[0])
            self.assertNotIn("time", captured_batches[0])

            target_mem = {"backend": "lrw", "workspace": "hpc_sub", "work_subdir": "tasks/demo", "lrw_route": "submit", "batch": {"cpu": 2, "mem": "16GB"}}
            smoke_remote.run_remote_smoke_test(bridge_mem, ws_submit, tdir, target_mem, smoke_file)
            self.assertEqual(captured_batches[1].get("mem"), "16G")
            self.assertNotIn("time", captured_batches[1])


class TestProbeAndEnvHarvestImprovements(unittest.TestCase):
    def test_local_probe_prioritizes_top_level_excludes_tmp_and_previews_large_md(self) -> None:
        from daemon_lib import workflow_helpers

        with tempfile.TemporaryDirectory() as td:
            work_dir = Path(td)
            res_dir = work_dir / "results"
            tmp_dir = res_dir / "tmp" / "errkmer"
            tmp_dir.mkdir(parents=True)
            for i in range(50):
                (tmp_dir / f"chunk_{i:03d}.done").write_text("ok\n", encoding="utf-8")
            (tmp_dir / "huge_tmp.tsv").write_text("col\n" + "x\n" * 200, encoding="utf-8")

            # Small top-level table (<=40 lines) -> full preview
            (res_dir / "07_summary.tsv").write_text("gene\tval\nG1\t10\nG2\t20\n", encoding="utf-8")
            # Larger top-level table (>40 lines) -> HEAD 8 + TAIL 2
            big_rows = ["id\tscore"] + [f"row_{i}\t{i}" for i in range(1, 61)]
            (res_dir / "08_scores.tsv").write_text("\n".join(big_rows) + "\n", encoding="utf-8")
            # Large markdown report (>4KB and >50 lines) -> first 50 lines + truncation marker
            md_lines = [f"# Diagnostic Report Line {i} " + ("x" * 90) for i in range(1, 71)]
            (res_dir / "stage1B_diagnostic_report.md").write_text("\n".join(md_lines) + "\n", encoding="utf-8")

            probe_out = work_dir / "probe_summary.txt"
            workflow_helpers.collect_local_probe(work_dir, probe_out)
            txt = probe_out.read_text(encoding="utf-8")

            self.assertIn("[顶层正式交付文件 results/ (maxdepth 1)]", txt)
            self.assertIn("results/07_summary.tsv", txt)
            self.assertIn("results/08_scores.tsv", txt)
            self.assertIn("results/stage1B_diagnostic_report.md", txt)
            self.assertIn("[临时/中间目录磁盘占用汇总 (不逐文件展开)]", txt)
            self.assertIn("files=51 | results/tmp", txt)
            self.assertNotIn("chunk_000.done", txt)
            self.assertNotIn("huge_tmp.tsv", txt)
            self.assertIn("[FULL TABLE]:", txt)
            self.assertIn("G2\t20", txt)
            self.assertIn("[HEAD 8]:", txt)
            self.assertIn("row_60\t60", txt)
            self.assertIn("# Diagnostic Report Line 1 ", txt)
            self.assertIn("# Diagnostic Report Line 50 ", txt)
            self.assertIn("... [truncated: total 70 lines,", txt)

    def test_remote_probe_wrapper_excludes_tmp_and_previews_top_level_and_md(self) -> None:
        from daemon_lib import backends

        wrapper = backends.build_remote_daemon_entry_sh({}, "#!/usr/bin/env bash\necho ok\n")
        self.assertIn("[顶层正式交付文件 results/ (maxdepth 1)]", wrapper)
        self.assertIn("[临时/中间目录磁盘占用汇总 (不逐文件展开)]", wrapper)
        self.assertIn("du -sh", wrapper)
        self.assertIn("[顶层正式表格逐表预览 results/* (maxdepth 1, 最多 25 张)]", wrapper)
        self.assertIn("TOP-LEVEL TABLE:", wrapper)
        self.assertIn("head -n 50", wrapper)
        self.assertNotIn("-le 4096", wrapper)

    def test_harvest_engineer_env_updates_writes_project_pixi_bins(self) -> None:
        from daemon_lib import env_probe

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            scripts_dir = root / "scripts"
            scripts_dir.mkdir()
            (scripts_dir / "run.sh").write_text(
                "#!/usr/bin/env bash\n"
                "set -euo pipefail\n"
                'SAMTOOLS_BIN="/share/project/software/genome_assembly/.pixi/envs/core/bin/samtools"\n'
                'MINIMAP2_EXEC="/share/project/software/genome_assembly/.pixi/envs/qc/bin/minimap2"\n',
                encoding="utf-8",
            )
            server_doc = root / "hpc_cluster.md"
            server_doc.write_text(
                "# Server Profile: hpc_cluster\n- BACKEND: lrw\n- AUTO_PROBED_AT: 2026-12-30T00:00:00Z\n\n"
                "## 已验证软件二进制绝对路径\n- bash: /bin/bash\n",
                encoding="utf-8",
            )
            env_probe.harvest_engineer_env_updates(
                scripts_dir, server_doc, {"backend": "lrw"}, bridge=None, ws_info=None
            )
            updated = server_doc.read_text(encoding="utf-8")
            self.assertIn("samtools: /share/project/software/genome_assembly/.pixi/envs/core/bin/samtools", updated)
            self.assertIn("minimap2: /share/project/software/genome_assembly/.pixi/envs/qc/bin/minimap2", updated)


if __name__ == "__main__":
    unittest.main()
