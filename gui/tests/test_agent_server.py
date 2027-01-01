from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

import httpx

from gui_app.agent import AgentRuntime
from gui_app.config import load_config
from gui_app.llm import LLMClient
from gui_app.server import WEB_DIR, LocalServer


def sse_openai(events: list[dict]) -> bytes:
    return "".join(f"data: {json.dumps(e, ensure_ascii=False)}\n\n" for e in events).encode("utf-8") + b"data: [DONE]\n\n"


class AgentAndServerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        cfg = load_config(env_path=Path(self.tmp.name) / ".env", environ={})
        cfg.data_dir = Path(self.tmp.name) / "data"
        cfg.data_dir.mkdir(parents=True, exist_ok=True)
        cfg.workspace_root = Path(self.tmp.name) / "ws"
        cfg.workspace_root.mkdir()
        cfg.env_path = Path(self.tmp.name) / ".env"
        cfg.api_key = "sk-test-agent"
        cfg.model = "mock-model"
        cfg.base_url = "https://mock.local/v1"
        cfg.provider = "openai"
        self.cfg = cfg

        self.requests: list[dict] = []
        self.responses_queue: list[bytes] = []

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            self.requests.append(body)
            payload = self.responses_queue.pop(0) if self.responses_queue else sse_openai([
                {"choices": [{"delta": {"content": "默认回复"}}]}
            ])
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=payload)

        self.mock_client = httpx.Client(transport=httpx.MockTransport(handler))
        self.rt = AgentRuntime(cfg, http_client=self.mock_client)

    def tearDown(self):
        self.rt.close()
        self.mock_client.close()
        self.tmp.cleanup()

    def _wait_idle(self, timeout: float = 8.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not self.rt.running and not self.rt.compacting and self.rt._title_pending == 0:
                return
            time.sleep(0.03)
        raise AssertionError("Agent 未在预期时间内空闲")

    def test_full_agent_loop_with_tools_thinking_and_history(self):
        # Round 1: thinking + tool call to write_file, Round 2: tool call to run readonly ls? Use read_file, Round 3: final text
        self.responses_queue.append(sse_openai([
            {"choices": [{"delta": {"reasoning_content": "需要先创建文件。"}}]},
            {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "tc1", "function": {"name": "write_file", "arguments": '{"path":"hello.py","content":"print(1)\\n"}'}}]}}]},
        ]))
        self.responses_queue.append(sse_openai([
            {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "tc2", "function": {"name": "read_file", "arguments": '{"path":"hello.py"}'}}]}}]},
        ]))
        self.responses_queue.append(sse_openai([
            {"choices": [{"delta": {"content": "文件已创建"}}]},
            {"choices": [{"delta": {"content": "并验证成功。"}}]},
        ]))

        self.rt.start_chat("创建 hello.py 并读取确认")
        self._wait_idle()

        self.assertTrue((self.cfg.workspace_root / "hello.py").is_file())
        texts = [m for m in self.rt.messages if m["role"] == "assistant"]
        tool_msgs = [m for m in self.rt.messages if m["role"] == "tool"]
        self.assertEqual(len(tool_msgs), 2)
        self.assertEqual(texts[-1]["content"], "文件已创建并验证成功。")

        # Verify UI history preserves order: user -> assistant(thinking) -> tool(write) -> tool(read) -> assistant(text)
        _, _, ui_items = self.rt.store.load(self.rt.session.session_id)
        kinds = [x["type"] for x in ui_items]
        self.assertEqual(kinds[0], "user")
        self.assertIn("assistant", kinds)
        self.assertIn("tool", kinds)
        last_assistant = [x for x in ui_items if x["type"] == "assistant"][-1]
        self.assertIn("验证成功", last_assistant["text"])
        # model_text for tools stays concise, ui contains rich diff_lines
        tool_cards = [x for x in ui_items if x["type"] == "tool"]
        self.assertIn("diff_lines", tool_cards[0]["ui"])
        self.assertNotIn("diff_lines", str(tool_msgs[0]["content"]))

    def test_max_steps_limit_triggers_final_summary(self):
        self.cfg.max_steps = 5
        for i in range(5):
            self.responses_queue.append(sse_openai([
                {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": f"c{i}", "function": {"name": "list_dir", "arguments": '{"path":"."}'}}]}}]},
            ]))
        self.responses_queue.append(sse_openai([
            {"choices": [{"delta": {"content": "总结：步数已达上限"}}]},
        ]))
        self.rt.start_chat("循环列目录")
        self._wait_idle(timeout=12)
        self.assertIn("已达上限", self.rt.messages[-1]["content"])
        self.assertIn("工具步数 5", " ".join(r.get("data", {}).get("text", "") for r in self.rt.events if r["type"] == "notice"))

    def test_approval_flow_blocking_deny_and_allow(self):
        # Deny flow via auto_decider
        self.rt.approvals.auto_decider = lambda info: "deny"
        self.responses_queue.append(sse_openai([
            {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "sh1", "function": {"name": "run_command", "arguments": '{"command":"Write-Output hacked > evil.txt"}'}}]}}]},
        ]))
        self.responses_queue.append(sse_openai([
            {"choices": [{"delta": {"content": "好的，用户拒绝了命令执行"}}]},
        ]))
        self.rt.start_chat("运行危险命令")
        self._wait_idle()
        self.assertFalse((self.cfg.workspace_root / "evil.txt").exists())
        tool_messages = [m for m in self.rt.messages if m["role"] == "tool"]
        self.assertIn("用户拒绝", tool_messages[0]["content"])

        # Real blocking approval resolved via approvals.resolve
        self.rt.approvals.auto_decider = None
        self.responses_queue.append(sse_openai([
            {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "sh2", "function": {"name": "run_command", "arguments": '{"command":"Set-Content -Path ok.txt -Value approved"}'}}]}}]},
        ]))
        self.responses_queue.append(sse_openai([
            {"choices": [{"delta": {"content": "命令已执行"}}]},
        ]))
        self.rt.start_chat("写文件 ok.txt")
        # Wait for approval request to appear
        deadline = time.monotonic() + 5
        ap_id = None
        while time.monotonic() < deadline:
            snap = self.rt.approvals.pending_snapshot()
            if snap:
                ap_id = snap["approval_id"]
                break
            time.sleep(0.05)
        self.assertIsNotNone(ap_id)
        self.rt.approvals.resolve(ap_id, "allow_once")
        self._wait_idle()
        self.assertTrue((self.cfg.workspace_root / "ok.txt").is_file())

    def test_compact_context(self):
        for i in range(5):
            self.rt.messages.append({"role": "user", "content": f"问题{i}"})
            self.rt.messages.append({"role": "assistant", "content": f"回答{i}"})
        self.responses_queue.append(httpx.Response(200, json={}) and sse_openai([]) or b"")
        # compact uses non-streaming JSON response: replace mock queue item with proper JSON response via custom transport
        nonstream_body = json.dumps({"choices": [{"message": {"role": "assistant", "content": "这是压缩后的摘要"}}]}).encode("utf-8")

        def handler_json(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, headers={"content-type": "application/json"}, content=nonstream_body)

        self.rt.llm.close()
        self.rt.llm = __import__("gui_app.llm", fromlist=["LLMClient"]).LLMClient(self.cfg, http_client=httpx.Client(transport=httpx.MockTransport(handler_json)))
        self.rt.compact_history()
        self._wait_idle()
        self.assertEqual(len(self.rt.messages), 5)  # 1 summary + last 4
        self.assertIn("这是压缩后的摘要", str(self.rt.messages[0]["content"]))

    def test_presets_save_apply_and_public_masking(self):
        self.rt.save_preset({"name": "Yuzu", "provider": "openai", "base_url": "https://yuzu.example/v1", "api_key": "sk-secret-123456", "model": "ds-v4"})
        pub = self.rt.list_public_presets()
        self.assertEqual(pub[0]["name"], "Yuzu")
        self.assertEqual(pub[0]["key_tail"], "****3456")
        self.assertNotIn("api_key", pub[0])
        st = self.rt.apply_preset("Yuzu")
        self.assertEqual(st["model"], "ds-v4")
        self.assertEqual(self.rt.config.api_key, "sk-secret-123456")
        self.rt.delete_preset("Yuzu")
        self.assertEqual(self.rt.list_public_presets(), [])

    def test_multi_model_presets_per_model_context_and_rename(self):
        self.rt.save_preset({"name": "P1", "provider": "openai", "base_url": "https://p1.example/v1", "api_key": "sk-abc-9999", "model": "m1", "context_window": 64000, "compact_threshold": 0.6})
        self.rt.add_preset_model("P1", "m2", context_window=256000, compact_threshold=0.75)
        pub = [x for x in self.rt.list_public_presets() if x["name"] == "P1"][0]
        self.assertEqual(pub["models"], ["m1", "m2"])
        self.assertEqual(pub["model_configs"]["m2"]["context_window"], 256000)

        st = self.rt.apply_preset("P1", "m2")
        self.assertEqual(st["model"], "m2")
        self.assertEqual(st["context_window"], 256000)
        self.assertAlmostEqual(st["compact_threshold"], 0.75)

        self.rt.rename_preset("P1", "P1-renamed", "https://p1-new.example/v1")
        pub2 = [x for x in self.rt.list_public_presets() if x["name"] == "P1-renamed"][0]
        self.assertEqual(pub2["key_tail"], "****9999")
        self.assertEqual(pub2["base_url"], "https://p1-new.example/v1")
        self.assertEqual(pub2["models"], ["m1", "m2"])
        self.rt.delete_preset("P1-renamed")

    def test_context_window_km_parsing_and_batch_models(self):
        from gui_app.config import parse_context_window
        self.assertEqual(parse_context_window("128k"), 128000)
        self.assertEqual(parse_context_window("1M"), 1000000)
        self.assertEqual(parse_context_window("1.5m"), 1500000)
        self.assertEqual(parse_context_window("200000"), 200000)
        with self.assertRaises(ValueError):
            parse_context_window("abc")
        st = self.rt.update_config({"context_window": "256k", "save_env": False})
        self.assertEqual(st["context_window"], 256000)
        self.rt.save_preset({"name": "BatchP", "base_url": "https://bp.example/v1", "api_key": "sk-bp-1111", "model": "m1"})
        self.rt.add_preset_models("BatchP", ["m2", "m3", "m1", "m4"])
        pub = [x for x in self.rt.list_public_presets() if x["name"] == "BatchP"][0]
        self.assertEqual(pub["models"], ["m1", "m2", "m3", "m4"])
        self.rt.delete_preset("BatchP")

    def test_http_server_auth_and_endpoints(self):
        server = LocalServer(self.rt)
        base = server.start()
        try:
            # Root page accessible and contains injected token
            html = urllib.request.urlopen(base + "/", timeout=5).read().decode("utf-8")
            self.assertIn(server.token, html)
            self.assertNotIn('"__GUI_TOKEN__"', html)

            # API without token rejected with 403
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(base + "/api/state", timeout=5)
            self.assertEqual(ctx.exception.code, 403)

            # With token works
            req = urllib.request.Request(base + "/api/state", headers={"X-GUI-Token": server.token})
            st = json.loads(urllib.request.urlopen(req, timeout=5).read().decode("utf-8"))
            self.assertTrue(st["ok"])
            self.assertEqual(st["state"]["model"], "mock-model")

            # Static resources served
            js = urllib.request.urlopen(base + "/static/app.js", timeout=5).read().decode("utf-8")
            self.assertIn("function", js)
        finally:
            server.stop()

    def test_anthropic_protocol_stream_and_tool_use(self):
        self.cfg.provider = "anthropic"
        self.cfg.base_url = "https://anthropic-mock.local"
        self.cfg.model = "claude-sonnet-4-5"
        seen_bodies: list[dict] = []

        def ant_handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            seen_bodies.append(body)
            self.assertIn("tools", body)
            self.assertIn("input_schema", body["tools"][0])
            self.assertIn("anthropic-version", dict(request.headers))
            if len(seen_bodies) == 1:
                evs = [
                    {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": "思考中"}},
                    {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "：先列目录"}},
                    {"type": "content_block_stop", "index": 0},
                    {"type": "content_block_start", "index": 1, "content_block": {"type": "tool_use", "id": "toolu_a1", "name": "list_dir", "input": {}}},
                    {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": '{"path":"."}'}},
                    {"type": "content_block_stop", "index": 1},
                ]
            else:
                # Tool result must be wrapped in a user message
                last_user = [m for m in body["messages"] if m["role"] == "user"][-1]
                self.assertEqual(last_user["content"][0]["type"], "tool_result")
                evs = [
                    {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
                    {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "目录看完了"}},
                    {"type": "message_stop"},
                ]
            raw = "".join(f"data: {json.dumps(e, ensure_ascii=False)}\n\n" for e in evs).encode("utf-8")
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=raw)

        self.rt.llm.close()
        self.rt.llm = LLMClient(self.cfg, http_client=httpx.Client(transport=httpx.MockTransport(ant_handler)))
        self.rt.approvals.permission_mode = self.cfg.permission_mode
        self.rt.start_chat("看看目录")
        self._wait_idle()
        self.assertEqual(self.rt.messages[-1]["content"], "目录看完了")
        # Verify thinking events were emitted for UI
        thinking_events = [e for e in self.rt.events if e["type"] == "thinking"]
        self.assertTrue(thinking_events)

    def test_tool_progress_events_emitted_for_large_tool_args(self):
        big_content = "x = 1\n" * 500
        args_json = json.dumps({"path": "big.txt", "content": big_content}, ensure_ascii=False)
        chunks = [
            {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "big1", "function": {"name": "write_file", "arguments": args_json[i:i+80]}}]}}]}
            for i in range(0, len(args_json), 80)
        ]
        self.responses_queue.append(sse_openai(chunks))
        self.responses_queue.append(sse_openai([{"choices": [{"delta": {"content": "写好了"}}]}]))
        self.rt.start_chat("写一个较大的文件")
        self._wait_idle()
        prog = [e for e in self.rt.events if e["type"] == "tool_progress"]
        self.assertTrue(len(prog) >= 1)
        self.assertEqual(prog[-1]["data"]["name"], "write_file")
        self.assertEqual(prog[-1]["data"]["chars"], len(args_json))
        # Ensure streaming progress events don't flood every 80-char chunk (throttled)
        self.assertLess(len(prog), 20)

    def test_auto_title_schedule_and_manual_rename(self):
        # Non-streaming complete_once returns title (<=10 chars)
        nonstream_body = json.dumps({"choices": [{"message": {"role": "assistant", "content": "鹈鹕骑车趣谈"}}]}).encode("utf-8")

        def mixed_handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            if body.get("stream") is False:
                return httpx.Response(200, headers={"content-type": "application/json"}, content=nonstream_body)
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse_openai([{"choices": [{"delta": {"content": "好"}}]}]))

        self.rt.llm.close()
        self.rt.llm = LLMClient(self.cfg, http_client=httpx.Client(transport=httpx.MockTransport(mixed_handler)))

        # Turn 1 -> should schedule auto title
        self.rt.start_chat("聊聊鹈鹕骑电动车的事")
        self._wait_idle()
        time.sleep(0.8)
        self.assertEqual(self.rt.session.title, "鹈鹕骑车趣谈")

        # Manual rename updates active & persistent meta
        self.rt.rename_session(self.rt.session.session_id, "我的自定义标题", auto=False)
        meta = self.rt.store.get_meta(self.rt.session.session_id)
        self.assertEqual(meta["title"], "我的自定义标题")

        # After 5 answers have completed (1st + next 4), the next answer (6th) is another 5-answer cycle -> triggers again
        self.rt.answers_since_title = 5
        self.rt.title_manual = False
        self.rt.start_chat("再来聊聊别的")
        self._wait_idle()
        time.sleep(0.8)
        self.assertEqual(self.rt.session.title, "鹈鹕骑车趣谈")  # overwritten by AI summary at 5th answer

    def test_static_assets_have_no_external_cdn(self):
        html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        css = (WEB_DIR / "style.css").read_text(encoding="utf-8")
        js = (WEB_DIR / "app.js").read_text(encoding="utf-8")
        for bad in ('<script src="http', '<link href="http', 'src="//', 'href="//', "@import url(http"):
            self.assertNotIn(bad, html)
            self.assertNotIn(bad, css)
        self.assertNotIn("https://cdn", js)
        # Key UI features present
        for marker in ["Welcome", "promptInput", "menuModel", "menuEffort", "menuPermission", "chipWorkspace", "inspector", "settingsModal"]:
            self.assertIn(marker, html)


class PlanGoalResumeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        cfg = load_config(env_path=Path(self.tmp.name) / ".env", environ={})
        cfg.data_dir = Path(self.tmp.name) / "data"
        cfg.data_dir.mkdir(parents=True, exist_ok=True)
        cfg.workspace_root = Path(self.tmp.name) / "ws"
        cfg.workspace_root.mkdir()
        cfg.env_path = Path(self.tmp.name) / ".env"
        cfg.save_env = lambda *a, **kw: None
        cfg.api_key = "sk-t"
        cfg.model = "m"
        cfg.enable_tools = True
        self.cfg = cfg
        self.requests = []
        self.queue = []
        test_ref = self

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            test_ref.requests.append(body)
            if test_ref.queue:
                item = test_ref.queue.pop(0)
                if callable(item):
                    return item(body)
                return item
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse_openai([{"choices": [{"delta": {"content": "默认"}}]}]))

        self.http_client = httpx.Client(transport=httpx.MockTransport(handler))
        self.rt = AgentRuntime(cfg, http_client=self.http_client)
        self.rt.approvals.auto_decider = lambda info: "allow_once"

    def tearDown(self):
        self.rt.close()
        self.http_client.close()
        self.tmp.cleanup()

    def _wait_idle(self, timeout=20):
        t0 = time.monotonic()
        while time.monotonic() - t0 < timeout:
            if not self.rt.running and self.rt._title_pending == 0:
                time.sleep(0.1)
                return
            time.sleep(0.03)
        raise AssertionError("not idle")

    def test_todo_tool_and_goal_injection(self):
        tc_todo = json.dumps({"action": "set", "items": ["整理文档", "核对链接", "汇总修改"]}, ensure_ascii=False)
        tc_goal = json.dumps({"action": "create", "goal": "完善项目文档"}, ensure_ascii=False)
        tc_upd = json.dumps({"action": "update", "id": 1, "status": "completed"}).encode("utf-8")

        self.queue.append(httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse_openai([
            {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "t1", "function": {"name": "to-do-items", "arguments": tc_todo}}]}}]},
        ])))
        self.queue.append(httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse_openai([
            {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "g1", "function": {"name": "goal", "arguments": tc_goal}}]}}]},
        ])))
        self.queue.append(httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse_openai([
            {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "u1", "function": {"name": "to-do-items", "arguments": json.dumps({"action": "update", "id": 1, "status": "completed"})}}]}}]},
        ])))
        self.queue.append(httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse_openai([{"choices": [{"delta": {"content": "已建立清单"}}]}])))

        self.rt.start_chat("列三步计划并创建目标")
        self._wait_idle()
        snap = self.rt.tools.plan_ui_snapshot()
        self.assertEqual((snap["done"], snap["total"]), (1, 3))
        self.assertEqual(self.rt.tools.goal["text"], "完善项目文档")
        self.rt.goal_mode = True
        inj = self.rt._context_injector()
        self.assertIn("整理文档", inj)
        self.assertIn("goal：完善项目文档", inj)

        # Verify injection in actual HTTP request body after todo tool used
        self.responses_queue_clear_and_push_text("完成")
        self.rt.start_chat("继续下一步")
        self._wait_idle()
        last_body_text = json.dumps(self.requests[-1], ensure_ascii=False)
        self.assertIn("整理文档", last_body_text)
        self.assertIn("goal：完善项目文档", last_body_text)

        # todo/goal tools unaffected by web search toggle
        self.rt.update_config({"enable_tools": False}, save_env=False)
        names = [sp["name"] for sp in self.rt.tools.active_tool_specs()]
        self.assertIn("to-do-items", names)
        self.assertIn("goal", names)
        self.assertNotIn("web_search", names)

    def responses_queue_clear_and_push_text(self, text):
        self.queue.clear()
        self.queue.append(httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse_openai([{"choices": [{"delta": {"content": text}}]}])))

    def test_goal_loop_hidden_requests_and_early_stop_and_cap(self):
        tc_goal = json.dumps({"action": "create", "goal": "修复测试并上线"})

        def first_resp(body):
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse_openai([
                {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "gc1", "function": {"name": "goal", "arguments": tc_goal}}]}}]},
            ]))

        self.queue.append(first_resp)
        self.queue.append(httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse_openai([{"choices": [{"delta": {"content": "开始推进"}}]}])))
        # Hidden round 1 -> still work; Hidden round 2 -> goal complete!
        self.queue.append(httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse_openai([{"choices": [{"delta": {"content": "第一步完成"}}]}])))
        self.queue.append(httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse_openai([
            {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "gdone", "function": {"name": "goal", "arguments": "{\"action\":\"complete\"}"}}]}}]},
        ])))
        self.queue.append(httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse_openai([{"choices": [{"delta": {"content": "目标全部完成"}}]}])))

        self.rt.goal_mode = True
        self.rt.start_chat("推进目标")
        self._wait_idle()

        # Only ONE user message visible in UI (hidden goal prompts are NOT user bubbles)
        ui_users = [x for x in self.rt.ui_backlog if x.get("type") == "user"]
        self.assertEqual(len(ui_users), 1)
        # UI has faint continuation lines ("已继续目标") instead
        conts = [x for x in self.rt.ui_backlog if x.get("type") == "continuation"]
        self.assertEqual(len(conts), 2)
        self.assertTrue(self.rt.tools.goal.get("completed"))
        # Model context DOES contain hidden prompt with exact wording
        self.assertTrue(any("目标未完成：" in str(m.get("content")) and "可用“goal”tool进行目标创建，修改和完成" in str(m.get("content")) for m in self.rt.messages if m["role"] == "user"))

        # Test 16-round hard cap
        self.rt.tools.goal = {"text": "永远完不成的目标", "completed": False}
        self.queue.clear()
        for _ in range(40):
            self.responses_queue_clear_and_push_text("仍在努力") if False else None
            self.queue.append(httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse_openai([{"choices": [{"delta": {"content": "仍在努力"}}]}])))
        self.rt.goal_mode = True
        self.rt.start_chat("继续跑")
        self._wait_idle(timeout=30)
        round_evs = [e for e in self.rt.events if e["type"] == "goal_loop_round"]
        last_runs = [e["data"]["round"] for e in round_evs[-16:]]
        self.assertEqual(last_runs, list(range(1, 17)))

    def test_resume_interrupted_task_and_plan_persistence(self):
        self.rt.todo_seed = None
        self.rt.tools._tool_to_do_items({"action": "set", "items": ["A", "B"]})
        # Simulate session reload preserves todos
        self.rt.tools.load_plan_state()
        self.assertEqual(len(self.rt.tools.todos), 2)

        self.responses_queue_clear_and_push_text("接着完成剩余工作")
        self.rt.can_resume = True
        self.rt.resume_task()
        self._wait_idle()
        self.assertFalse(self.rt.can_resume)
        self.assertEqual(len([x for x in self.rt.ui_backlog if x.get("type") == "user"]), 0)
        self.assertTrue(any(x.get("type") == "continuation" for x in self.rt.ui_backlog))


class RetryBackoffTests(unittest.TestCase):
    def test_429_retries_up_to_5_times_with_raw_error_and_401_not_retried(self):
        from gui_app.llm import LLMClient, make_user_message
        from gui_app.config import AppConfig
        attempts = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            attempts["n"] += 1
            if attempts["n"] <= 5:
                return httpx.Response(429, json={"error": {"message": "Rate limit exceeded: maximum 4 requests"}})
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse_openai([{"choices": [{"delta": {"content": "重试后成功"}}]}]))

        cfg = AppConfig(provider="openai", base_url="https://mock.local/v1", api_key="sk", model="m")
        client = LLMClient(cfg, http_client=httpx.Client(transport=httpx.MockTransport(handler)))
        # Patch sleep to zero to make test fast
        client._interruptible_sleep = staticmethod(lambda s, ev: False)
        retries = []
        client.on_retry = lambda a, m, d, r: retries.append((a, m, r))
        msgs = client.run_agent_turn([make_user_message("hi")], [], lambda n, a: "", max_steps=1)
        self.assertEqual(msgs[-1]["content"], "重试后成功")
        self.assertEqual(attempts["n"], 6)
        self.assertEqual(len(retries), 5)
        self.assertEqual(retries[-1][1], 5)
        self.assertIn("Rate limit exceeded", retries[-1][2])

        # 401 is NEVER retried
        attempts401 = {"n": 0}
        def handler401(request: httpx.Request) -> httpx.Response:
            attempts401["n"] += 1
            return httpx.Response(401, json={"error": {"message": "invalid api key"}})
        client2 = LLMClient(cfg, http_client=httpx.Client(transport=httpx.MockTransport(handler401)))
        with self.assertRaises(Exception):
            client2.run_agent_turn([make_user_message("hi")], [], lambda n, a: "", max_steps=1)
        self.assertEqual(attempts401["n"], 1)
        client.close(); client2.close()


if __name__ == "__main__":
    unittest.main()
