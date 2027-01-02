"""测试侧边栏架构图双按钮与各 Agent 产出提取、无连线文字正交箭头、非交互 Live 状态栏与会话自动探测隔离。"""

from __future__ import annotations

import json
import os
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
from daemon_lib import core, state


class TestPanelSessionAndAgentOutputs(unittest.TestCase):
    def test_bundled_ui_static_live_clean_arrows_and_dual_agent_buttons(self) -> None:
        client_js = (_SCRIPTS_DIR.parent / "ui" / "bio_panel_client.js").read_text(encoding="utf-8")
        bundled_html = (_SCRIPTS_DIR.parent / "ui" / "bio_panel.html").read_text(encoding="utf-8")

        # 1. Top-right Live indicator is purely static display (no #btn-live button)
        self.assertNotIn('id="btn-live"', client_js)
        self.assertNotIn('id="btn-live"', bundled_html)
        self.assertIn('class="live-indicator"', client_js)
        self.assertIn("pointer-events: none", bundled_html)

        # 2. Zero short text labels on flow arrows; corrected directions:
        #    Engineer (x=140) -> Server (x=140): M 140 228 L 140 266
        #    Briefer (x=378) -> Server (x=262): M 378 310 L 262 310
        self.assertNotIn("renderSvgEdgeLabel", client_js)
        self.assertNotIn("实时探查总结", client_js)
        self.assertNotIn("锁 SHA256 提交", client_js)
        self.assertIn("M 140 228 L 140 266", client_js)
        self.assertIn("M 378 310 L 262 310", client_js)

        # 3. Every Agent card renders two buttons: model control & output viewer
        self.assertIn('data-agent-pane="model"', client_js)
        self.assertIn('data-agent-pane="output"', client_js)
        self.assertIn('data-set-agent-pane="model"', client_js)
        self.assertIn('data-set-agent-pane="output"', client_js)

    def test_auto_session_discovery_ignores_empty_chat_and_extracts_all_agent_outputs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            reg_file = root / "registry.json"
            ag_cfg_file = root / "agents_cfg.json"
            brain_dir = root / "brain"

            # Shared lrw_tasks parent directory holding two separate projects/sessions
            shared_ws = root / "shared_workspace"
            shared_ws.mkdir(parents=True)
            core.write_text_utf8_lf(shared_ws / "PROJECT_MAP.md", "# Shared Workspace\n## 1. 目标\n测试同目录多会话严格前缀隔离。\n")
            lrw_tasks = shared_ws / "lrw_tasks"

            t_t2t = lrw_tasks / "20270101_t2t_01a_hifiasm"
            (t_t2t / "scripts").mkdir(parents=True)
            (t_t2t / "state").mkdir(parents=True)
            (t_t2t / "figures").mkdir(parents=True)
            core.write_text_utf8_lf(t_t2t / "01_spec.md", "# 01_spec\n- BACKEND: lrw\n- WORKSPACE: T2T\nhifiasm 组装立项规格书。\n")
            core.write_text_utf8_lf(t_t2t / "01b_code_walkthrough.md", "# 走查摘要\n核心执行 `hifiasm -l0 --hom-cov 39`。\n")
            core.write_text_utf8_lf(t_t2t / "scripts" / "commands.txt", "/usr/bin/bash ./scripts/run.sh hPG\n")
            core.write_text_utf8_lf(
                t_t2t / "scripts" / "run.sh",
                '#!/usr/bin/env bash\nset -euo pipefail\nHIFIASM_BIN="/opt/bin/hifiasm"\n"$HIFIASM_BIN" -l0 --hom-cov 39 -t 64 -o hPG reads.fq.gz\n',
            )
            core.write_text_utf8_lf(t_t2t / "state" / "review_code.md", "STATUS: APPROVED\n- 代码与 01_spec.md 需求完全一致。\n")
            core.write_text_utf8_lf(t_t2t / "state" / "latest_brief.md", "## 状态总结\n节点 cpu64 正在组装中。\n")
            core.write_text_utf8_lf(t_t2t / "02_audit_result.md", "STATUS: PASS\n- 物理完整性与 N50 指标全部闭合。\n")
            core.write_text_utf8_lf(t_t2t / "README.md", "# 阶段归档\n成功获得高连续性单倍型组装。\n")
            core.write_text_utf8_lf(t_t2t / "figures" / "VISUAL_DESIGN_NOTES.md", "=== VISUAL_RATIONALE ===\n采用双栏 N50 连续性对比图。\n")
            # Simulate live daemon PID (current test process PID is alive)
            core.write_text_utf8_lf(t_t2t / "state" / "daemon.lock", json.dumps({"pid": os.getpid()}))

            # Another unrelated session's task in the exact same lrw_tasks folder
            t_deg = lrw_tasks / "20261230_hm_deg_01_core_deg"
            (t_deg / "state").mkdir(parents=True)
            core.write_text_utf8_lf(t_deg / "01_spec.md", "# DEG spec\n跨物种差异表达规格书。\n")

            # Conversation 1: Running T2T session (double-JSON-escaped Windows path in run_command)
            c_bio = brain_dir / "conv-running-bio" / ".system_generated" / "logs"
            c_bio.mkdir(parents=True)
            escaped_path = str(t_t2t.resolve()).replace("\\", "\\\\\\\\")
            core.write_text_utf8_lf(
                c_bio / "transcript.jsonl",
                json.dumps({"step_index": 0, "source": "USER_EXPLICIT", "content": "跑组装"}) + "\n"
                + json.dumps({"step_index": 1, "source": "MODEL", "status": "RUNNING", "content": f'CommandLine: "daemon_runner.py run \\"{escaped_path}\\""'}) + "\n",
            )
            # Subagent bio-co-pi review transcript in conv-running-bio
            sa_dir = brain_dir / "conv-running-bio" / ".system_generated" / "subagents"
            sa_dir.mkdir(parents=True)
            core.write_text_utf8_lf(
                sa_dir / "sub-copi-1.json",
                json.dumps({"spec": {"typeName": "bio-co-pi", "role": "Co-PI Red Team"}}),
            )
            sub_tr_dir = brain_dir / "sub-copi-1" / ".system_generated" / "logs"
            sub_tr_dir.mkdir(parents=True)
            core.write_text_utf8_lf(
                sub_tr_dir / "transcript.jsonl",
                json.dumps({"step_index": 0, "source": "SYSTEM", "content": "审稿"}) + "\n"
                + json.dumps({"step_index": 1, "source": "MODEL", "content": "### Co-PI 红队意见\n必须显式锁定 `--hom-cov 39` 防止杂合峰误切。"}) + "\n",
            )

            # Conversation 2: Newer non-bio conversation (0 tasks!) - must NOT hijack open_bio_panel({})!
            time.sleep(0.05)
            c_empty = brain_dir / "conv-newer-unrelated" / ".system_generated" / "logs"
            c_empty.mkdir(parents=True)
            core.write_text_utf8_lf(
                c_empty / "transcript.jsonl",
                json.dumps({"step_index": 0, "source": "USER_EXPLICIT", "content": "讨论一张普通插图排版"}) + "\n",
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
                # Unparameterized launch (`{}` from side-pane '+' menu) must pick conv-running-bio, NOT conv-newer-unrelated!
                snap = srv.dispatch_tool_call("open_bio_panel", {})["structuredContent"]
                self.assertEqual(snap["conversation_id"], "conv-running-bio")
                self.assertFalse(snap["cid_confirmed"])
                # Series-prefix isolation: ONLY 20270101_t2t_01a_hifiasm, NOT 20261230_hm_deg_01_core_deg!
                self.assertEqual([t["name"] for t in snap["tasks"]], ["20270101_t2t_01a_hifiasm"])

                ao = snap["selected"]["agent_outputs"]
                self.assertTrue(ao["architect"]["has_output"])
                self.assertIn("hifiasm 组装立项规格书", ao["architect"]["sections"][0]["content"])
                self.assertTrue(ao["co_pi"]["has_output"])
                self.assertIn("--hom-cov 39", ao["co_pi"]["sections"][0]["content"])
                self.assertTrue(ao["engineer"]["has_output"])
                self.assertIn("hifiasm -l0 --hom-cov 39", ao["engineer"]["sections"][0]["content"])
                self.assertTrue(ao["code_reviewer"]["has_output"])
                self.assertEqual(ao["code_reviewer"]["status_badge"], "APPROVED")
                self.assertTrue(ao["briefer"]["has_output"])
                self.assertTrue(ao["result_auditor"]["has_output"])
                self.assertTrue(ao["visual_designer"]["has_output"])


if __name__ == "__main__":
    unittest.main()
