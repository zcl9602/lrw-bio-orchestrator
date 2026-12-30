"""Repository parity, formatting/AST hygiene, prompt rules, installer, and privacy checks."""

from __future__ import annotations

import ast
import importlib.util
import io
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

TESTS_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = TESTS_DIR.parent
SKILL_DIR = SCRIPTS_DIR.parent
COPY_ROOT = SKILL_DIR.parent.parent

SKIP_PY_DIRS = {".git", "lrworkspace", "__pycache__", "tasks", "state", "results", "bin", "dist"}
SYMLINK_FORCE_RX = re.compile(r"\bln\b[^\n]*(?:-sf|-s\s+-f|--force)")


def _find_plugin_root() -> Path | None:
    if (COPY_ROOT / "plugin.json").is_file():
        return COPY_ROOT
    cand = Path.home() / ".gemini" / "antigravity" / "scratch" / "lrw-bio-orchestrator"
    if (cand / "plugin.json").is_file():
        return cand.resolve()
    return None


def _find_local_privacy_script() -> Path | None:
    cand = Path.home() / ".agent" / "scripts" / "check_privacy.py"
    if cand.is_file():
        return cand.resolve()
    return None


class TestRepoHygieneAndPrompts(unittest.TestCase):
    def test_all_python_files_syntax_size_encoding_lf_and_no_force_symlink(self) -> None:
        checked = 0
        for fp in sorted(COPY_ROOT.rglob("*.py")):
            rel_parts = fp.relative_to(COPY_ROOT).parts
            if any(part in SKIP_PY_DIRS for part in rel_parts):
                continue
            with self.subTest(file=str(fp.relative_to(COPY_ROOT))):
                raw = fp.read_bytes()
                self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "UTF-8 BOM is forbidden")
                self.assertNotIn(b"\r\n", raw, "CRLF line endings are forbidden")
                self.assertNotIn(b"\r", raw, "CR characters are forbidden")
                text = raw.decode("utf-8")
                lines = text.splitlines()
                self.assertLessEqual(len(lines), 1000, f"Line count {len(lines)} exceeds 1000")
                ast.parse(text, filename=str(fp))
                self.assertIsNone(SYMLINK_FORCE_RX.search(text), "Force symlink flag is forbidden")
            checked += 1
        self.assertGreater(checked, 0)

    def test_agent_prompt_rules_for_array_and_plugin_issue(self) -> None:
        agents_dir = COPY_ROOT / "agents"
        arch = (agents_dir / "bio-architect.md").read_text(encoding="utf-8")
        eng = (agents_dir / "bio-engineer.md").read_text(encoding="utf-8")
        rev = (agents_dir / "bio-code-reviewer.md").read_text(encoding="utf-8")

        for name, txt in (("bio-architect.md", arch), ("bio-engineer.md", eng), ("bio-code-reviewer.md", rev)):
            with self.subTest(agent=name):
                self.assertIn("array", txt)
                self.assertIn("[PLUGIN_ISSUE]", txt)

        self.assertIn("LRW_ROUTE:", arch)
        self.assertIn("plugin_feedback.md", arch)
        self.assertIn("LRW_ROUTE: array", eng)
        self.assertIn("commands.txt", eng)
        self.assertIn("LRW_ROUTE: array", rev)
        self.assertIn("commands.txt", rev)


class TestInstallLrw(unittest.TestCase):
    def test_check_existing_bin_dir_and_atomic_write_cleanup(self) -> None:
        plugin_root = _find_plugin_root()
        if plugin_root is None or not (plugin_root / "scripts" / "install_lrw.py").is_file():
            self.skipTest("Plugin repository install_lrw.py not available")

        inst_path = plugin_root / "scripts" / "install_lrw.py"
        spec = importlib.util.spec_from_file_location("install_lrw_mod", inst_path)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        # Verify subprocess.run uses encoding="utf-8", errors="replace" and _check_existing honors bin_dir
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            custom_bin = root / "custom_bin"
            custom_bin.mkdir()
            exe_name = f"lrworkspace-mcp{mod.EXE_EXT}"
            target_exe = custom_bin / exe_name
            target_exe.write_text("dummy", encoding="utf-8")

            run_calls: list[dict[str, object]] = []

            def _fake_run(cmd: list[str], **kwargs: object) -> mock.MagicMock:
                run_calls.append({"cmd": cmd, "kwargs": kwargs})
                return mock.MagicMock(stdout="lrworkspace-mcp 0.6.7\n", stderr="", returncode=0)

            empty_home = root / "empty_home"
            empty_home.mkdir()
            with (
                mock.patch.object(mod.shutil, "which", return_value=None),
                mock.patch.object(mod.Path, "home", return_value=empty_home),
                mock.patch.object(mod.subprocess, "run", side_effect=_fake_run),
            ):
                found = mod._check_existing(custom_bin)

            self.assertEqual(len(found), 1)
            self.assertEqual(found[0][0], "lrworkspace-mcp")
            self.assertEqual(Path(found[0][1]).resolve(), target_exe.resolve())
            self.assertEqual(run_calls[0]["kwargs"].get("encoding"), "utf-8")
            self.assertEqual(run_calls[0]["kwargs"].get("errors"), "replace")

            # Verify atomic stream write & copy clean up .tmp on PermissionError
            dst = root / "bin_out" / "rw.bin"
            dst.parent.mkdir()
            mod._write_stream_atomic(io.BytesIO(b"hello"), dst, executable=False)
            self.assertEqual(dst.read_bytes(), b"hello")
            self.assertEqual(list(dst.parent.glob("*.tmp")), [])

            with (
                mock.patch.object(mod.os, "replace", side_effect=PermissionError("busy")),
                self.assertRaisesRegex(RuntimeError, "PermissionError|正在运行被占用"),
            ):
                mod._write_stream_atomic(io.BytesIO(b"new"), dst, executable=False)
            self.assertEqual(list(dst.parent.glob("*.tmp")), [])

            src_file = root / "src_rw.bin"
            src_file.write_bytes(b"copied")
            mod._copy_file_atomic(src_file, dst, executable=False)
            self.assertEqual(dst.read_bytes(), b"copied")

            with (
                mock.patch.object(mod.os, "replace", side_effect=PermissionError("busy")),
                self.assertRaisesRegex(RuntimeError, "正在运行被占用"),
            ):
                mod._copy_file_atomic(src_file, dst, executable=False)
            self.assertEqual(list(dst.parent.glob("*.tmp")), [])


class TestCheckPrivacy(unittest.TestCase):
    def test_privacy_script_absent_from_plugin_detectors_and_passes_plugin_repo(self) -> None:
        plugin_root = _find_plugin_root()
        if plugin_root is not None:
            self.assertFalse((plugin_root / "scripts" / "check_privacy.py").exists())

        priv_script = _find_local_privacy_script()
        if priv_script is None:
            self.skipTest("Local check_privacy.py not present")

        # Test windows_user_fwd_path and macos_user_path using dynamically constructed paths
        with tempfile.TemporaryDirectory() as td:
            bad_root = Path(td)
            win_fwd = "/".join(["C:", "Users", "demo_user", "data.txt"])
            mac_usr = "/".join(["", "Users", "demo_user", "Desktop", "run.sh"])
            (bad_root / "leak.md").write_text(
                f"Path A: {win_fwd}\nPath B: {mac_usr}\n",
                encoding="utf-8",
            )
            res_bad = subprocess.run(
                [sys.executable, str(priv_script), "--root", str(bad_root)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            self.assertNotEqual(res_bad.returncode, 0)
            self.assertIn("windows_user_fwd_path", res_bad.stdout)
            self.assertIn("macos_user_path", res_bad.stdout)

        if plugin_root is not None:
            res_ok = subprocess.run(
                [sys.executable, str(priv_script), "--root", str(plugin_root)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            self.assertEqual(res_ok.returncode, 0, msg=res_ok.stdout + "\n" + res_ok.stderr)
            self.assertIn("PRIVACY_AUDIT_PASSED", res_ok.stdout)


if __name__ == "__main__":
    unittest.main()
