from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from gui_app.config import load_config
from gui_app.permissions import ApprovalManager, is_within
from gui_app.tools import ToolExecutor, find_shell, is_readonly_command


def make_cfg(tmp: str):
    cfg = load_config(env_path=Path(tmp) / ".env", environ={})
    cfg.data_dir = Path(tmp) / "data"
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    cfg.workspace_root = Path(tmp) / "ws"
    cfg.workspace_root.mkdir(parents=True, exist_ok=True)
    cfg.env_path = Path(tmp) / ".env"
    cfg.enable_tools = True
    cfg.permission_mode = "workspace"
    return cfg


class PermissionAndToolsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = make_cfg(self.tmp.name)
        self.cancel = threading.Event()
        self.approvals = ApprovalManager(lambda t, d: None, self.cancel)
        self.approvals.permission_mode = "workspace"
        self.tools = ToolExecutor(self.cfg, self.approvals)
        self.tools.set_session("test_sess")

    def tearDown(self):
        self.tools.close()
        self.tmp.cleanup()

    def test_path_boundary_and_escapes(self):
        ws = self.cfg.workspace_root
        self.assertTrue(is_within(ws / "a" / "b.txt", ws))
        self.assertTrue(is_within(str(ws).lower().replace("/", "\\"), str(ws)))
        self.assertFalse(is_within(ws / ".." / "outside.txt", ws))
        self.assertFalse(is_within(Path(self.tmp.name) / "elsewhere.txt", ws))

    def test_outside_read_denied_and_session_allow(self):
        outside = Path(self.tmp.name) / "secret.txt"
        outside.write_text("outside secret", encoding="utf-8")
        calls = []

        def decider(info):
            calls.append(info["kind"])
            return "allow_session"

        self.approvals.auto_decider = decider
        r1 = self.tools.execute("read_file", {"path": str(outside)})
        self.assertIn("outside secret", r1.model_text)
        r2 = self.tools.execute("read_file", {"path": str(outside)})
        self.assertFalse(r1.is_error)
        self.assertEqual(calls, ["out_of_bounds_read"])  # second call cached by session grant

        self.approvals.reset_session_grants()
        self.approvals.auto_decider = lambda info: "deny"
        outside2 = Path(self.tmp.name) / "secret2.txt"
        outside2.write_text("nope", encoding="utf-8")
        r3 = self.tools.execute("read_file", {"path": str(outside2)})
        self.assertTrue(r3.is_error)
        self.assertIn("拒绝", r3.model_text)

        # Unrestricted mode skips approval entirely
        self.cfg.permission_mode = "unrestricted"
        self.approvals.permission_mode = "unrestricted"
        r4 = self.tools.execute("read_file", {"path": str(outside2)})
        self.assertFalse(r4.is_error)

    def test_write_edit_patch_and_restore_roundtrip(self):
        f = self.cfg.workspace_root / "notes" / "a.txt"
        w1 = self.tools.execute("write_file", {"path": "notes/a.txt", "content": "line1\nline2\nline3\n"})
        self.assertFalse(w1.is_error)
        self.assertEqual(w1.ui["kind"], "diff")
        self.assertEqual(w1.ui["added"], 3)

        e1 = self.tools.execute("edit_file", {"path": "notes/a.txt", "old_text": "line2", "new_text": "LINE2_CHANGED"})
        self.assertFalse(e1.is_error)
        self.assertIn("LINE2_CHANGED", f.read_text(encoding="utf-8"))

        # Ambiguous edit rejected
        e_amb = self.tools.execute("edit_file", {"path": "notes/a.txt", "old_text": "line", "new_text": "X"})
        self.assertTrue(e_amb.is_error)
        self.assertIn("不唯一", e_amb.model_text)

        # apply_patch create + update + delete
        doomed = self.cfg.workspace_root / "doomed.txt"
        doomed.write_text("bye", encoding="utf-8")
        res_patch = self.tools.execute("apply_patch", {"operations": [
            {"action": "create", "path": "b.md", "content": "# Hello\n"},
            {"action": "update", "path": "notes/a.txt", "old_text": "line3", "new_text": "LINE3"},
            {"action": "delete", "path": "doomed.txt"},
        ]})
        self.assertFalse(res_patch.is_error)
        self.assertTrue((self.cfg.workspace_root / "b.md").is_file())
        self.assertFalse(doomed.exists())

        # apply_patch atomic precheck failure modifies nothing
        r_fail = self.tools.execute("apply_patch", {"operations": [
            {"action": "update", "path": "notes/a.txt", "old_text": "line1", "new_text": "SHOULD_NOT_APPLY"},
            {"action": "update", "path": "nonexistent_file.txt", "old_text": "x", "new_text": "y"},
        ]})
        self.assertTrue(r_fail.is_error)
        self.assertNotIn("SHOULD_NOT_APPLY", f.read_text(encoding="utf-8"))

        # Diff summary and restore
        summary = self.tools.backups.summary_list()
        paths = [Path(s["path"]).name for s in summary]
        self.assertIn("a.txt", paths)
        self.assertIn("b.md", paths)
        self.assertIn("doomed.txt", paths)

        self.tools.backups.restore(f)
        # a.txt did not exist at session start -> deleted on restore, or content restored
        self.assertFalse(f.exists())
        restored_b = self.tools.backups.restore(self.cfg.workspace_root / "b.md")
        self.assertFalse((self.cfg.workspace_root / "b.md").exists())

    def test_restore_existing_file_to_exact_original(self):
        f = self.cfg.workspace_root / "orig.txt"
        original = "原始内容\n第二行\n"
        f.write_text(original, encoding="utf-8")
        self.tools.execute("edit_file", {"path": "orig.txt", "old_text": "原始内容", "new_text": "被改掉了"})
        self.tools.execute("write_file", {"path": "orig.txt", "content": "又被完全覆盖了\n"})
        d = self.tools.backups.diff_for_path(f)
        self.assertTrue(d["tracked"])
        self.assertGreater(d["removed"], 0)
        self.tools.backups.restore(f)
        self.assertEqual(f.read_text(encoding="utf-8"), original)

    def test_search_and_list_and_read_lines(self):
        d = self.cfg.workspace_root / "src"
        d.mkdir()
        (d / "x.py").write_text("def alpha():\n    pass\n\ndef beta():\n    pass\n", encoding="utf-8")
        (self.cfg.workspace_root / "node_modules").mkdir()
        (self.cfg.workspace_root / "node_modules" / "bad.py").write_text("def alpha():\n", encoding="utf-8")

        sr = self.tools.execute("search_files", {"query": "alpha", "glob": "*.py"})
        self.assertIn("x.py", sr.model_text)
        self.assertNotIn("node_modules", sr.model_text)

        lr = self.tools.execute("read_file", {"path": "src/x.py", "start_line": 4, "end_line": 5})
        self.assertIn("def beta", lr.model_text)
        self.assertNotIn("def alpha", lr.model_text)

        ld = self.tools.execute("list_dir", {"path": ".", "max_depth": 2})
        self.assertIn("src", ld.model_text)
        self.assertNotIn("node_modules", ld.model_text)

    def test_readonly_command_classifier(self):
        self.assertTrue(is_readonly_command("Get-ChildItem -Force"))
        self.assertTrue(is_readonly_command("Get-Content cli/README.md"))
        self.assertFalse(is_readonly_command("Get-Content a.txt > b.txt"))
        self.assertFalse(is_readonly_command("Remove-Item a.txt"))
        self.assertFalse(is_readonly_command("ls; Remove-Item x"))

    def test_shell_session_grant_cannot_bypass_outside_cwd(self):
        outside = Path(self.tmp.name) / "outside_cwd_dir"
        outside.mkdir(exist_ok=True)
        # Grant session-wide shell_exec first
        self.approvals.auto_decider = lambda info: "allow_session"
        in_ws = self.tools.execute("run_command", {"command": "Set-Content -Path local.txt -Value ok"})
        self.assertFalse(in_ws.is_error)
        self.assertTrue((self.cfg.workspace_root / "local.txt").exists())

        # Now try running in an out-of-bounds cwd; even though shell_exec is session-granted, cwd outside must be separately denied
        seen_grants = []
        self.approvals.auto_decider = lambda info: seen_grants.append(info["grant_key"]) or "deny"
        blocked = self.tools.execute("run_command", {"command": "Set-Content -Path injected.txt -Value bad", "cwd": str(outside)})
        self.assertTrue(blocked.is_error)
        self.assertIn("out_of_bounds_shell_cwd", seen_grants)
        self.assertFalse((outside / "injected.txt").exists())

    def test_shell_output_utf8_exit_code_and_timeout(self):
        shell = find_shell(self.cfg.pwsh_path)
        self.assertTrue(shell.lower().endswith(".exe"))

        self.tools.approvals.auto_decider = lambda info: "allow_once"
        res = self.tools.execute("run_command", {"command": "Write-Output '你好世界'; exit 3", "timeout_seconds": 15})
        self.assertEqual(res.ui["exit_code"], 3)
        self.assertIn("你好世界", res.ui["stdout"])
        self.assertTrue(res.is_error)

        t0 = time.monotonic()
        self.tools.approvals.auto_decider = lambda info: "allow_once"
        r_to = self.tools.execute("run_command", {"command": "Start-Sleep -Seconds 30", "timeout_seconds": 5})
        dur = time.monotonic() - t0
        self.assertTrue(r_to.ui["timed_out"])
        self.assertLess(dur, 15)

        # Cancel event kills command quickly
        cancel_ev = threading.Event()
        threading.Timer(0.6, cancel_ev.set).start()
        out = self.tools.run_shell("Start-Sleep -Seconds 20", self.cfg.workspace_root, 30, cancel_ev)
        self.assertTrue(out["cancelled"])
        self.assertLess(out["duration_ms"], 8000)


if __name__ == "__main__":
    unittest.main()

