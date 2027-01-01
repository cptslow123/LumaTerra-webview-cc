from __future__ import annotations

import json
import secrets
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .agent import AgentRuntime

WEB_DIR = Path(__file__).resolve().parent / "web"
GUI_ICON_ICO = Path(__file__).resolve().parent.parent / "icon.ico"


class LocalServer:
    def __init__(self, runtime: AgentRuntime) -> None:
        self.runtime = runtime
        self.token = secrets.token_urlsafe(24)
        self.httpd: ThreadingHTTPServer | None = None
        self.port = 0
        self.thread: threading.Thread | None = None

    def start(self) -> str:
        runtime = self.runtime
        token = self.token

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:
                return

            def _send(self, status: int, body: bytes, content_type: str = "application/json; charset=utf-8") -> None:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Referrer-Policy", "no-referrer")
                self.end_headers()
                try:
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def _json(self, status: int, obj: Any) -> None:
                body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self._send(status, body)

            def _read_json(self) -> dict[str, Any]:
                length = int(self.headers.get("Content-Length") or 0)
                if length <= 0:
                    return {}
                if length > 40 * 1024 * 1024:
                    raise ValueError("请求体过大")
                raw = self.rfile.read(length)
                try:
                    obj = json.loads(raw.decode("utf-8"))
                except ValueError as exc:
                    raise ValueError("JSON 格式错误") from exc
                if not isinstance(obj, dict):
                    raise ValueError("请求体必须是 JSON 对象")
                return obj

            def _authorized(self) -> bool:
                host = (self.headers.get("Host") or "").split(":")[0].strip().lower()
                if host not in ("127.0.0.1", "localhost"):
                    self._json(403, {"ok": False, "error": "Forbidden Host"})
                    return False
                if self.headers.get("X-GUI-Token") != token:
                    self._json(403, {"ok": False, "error": "Unauthorized token"})
                    return False
                return True

            def do_GET(self) -> None:
                parsed = urllib.parse.urlparse(self.path)
                path = parsed.path
                qs = urllib.parse.parse_qs(parsed.query)
                try:
                    if path in ("/", "/index.html"):
                        html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
                        html = html.replace('"__GUI_TOKEN__"', json.dumps(token))
                        self._send(200, html.encode("utf-8"), "text/html; charset=utf-8")
                        return
                    if path == "/favicon.ico":
                        ico_path = GUI_ICON_ICO
                        if ico_path.is_file():
                            self._send(200, ico_path.read_bytes(), "image/x-icon")
                        else:
                            self._json(404, {"error": "icon not found"})
                        return
                    if path.startswith("/assets/"):
                        fp = WEB_DIR / "assets" / Path(path).name
                        if fp.is_file() and fp.suffix.lower() == ".png":
                            self._send(200, fp.read_bytes(), "image/png")
                        else:
                            self._json(404, {"error": "asset not found"})
                        return
                    if path in ("/static/app.js", "/static/style.css"):
                        fp = WEB_DIR / Path(path).name
                        if not fp.is_file():
                            self._json(404, {"error": "not found"})
                            return
                        ctype = "application/javascript; charset=utf-8" if fp.suffix == ".js" else "text/css; charset=utf-8"
                        self._send(200, fp.read_bytes(), ctype)
                        return

                    if not self._authorized():
                        return

                    if path == "/api/state":
                        self._json(200, {"ok": True, "state": runtime.state(), "next_seq": runtime.get_events(10**12)["next_seq"]})
                        return
                    if path == "/api/events":
                        since = int((qs.get("since") or ["0"])[0])
                        data = runtime.get_events(since)
                        data["ok"] = True
                        self._json(200, data)
                        return
                    if path == "/api/diff":
                        p = (qs.get("path") or [""])[0]
                        info = runtime.tools.backups.diff_for_path(Path(p).resolve())
                        self._json(200, {"ok": True, "diff": info})
                        return
                    if path == "/api/file":
                        p = (qs.get("path") or [""])[0]
                        info = runtime.read_file_for_viewer(p)
                        self._json(200, {"ok": True, **info})
                        return
                    if path == "/api/session/ui":
                        sid = (qs.get("id") or [""])[0]
                        if not sid:
                            data = {"meta": {"session_id": runtime.session.session_id, "title": runtime.session.title}, "ui_items": runtime.ui_backlog, "state": runtime.state()}
                        else:
                            meta, _, ui_items = runtime.store.load(sid)
                            data = {"meta": meta, "ui_items": ui_items, "state": runtime.state()}
                        self._json(200, {"ok": True, **data})
                        return
                    if path == "/api/presets":
                        self._json(200, {"ok": True, "presets": runtime.list_public_presets()})
                        return
                    self._json(404, {"ok": False, "error": "Not found"})
                except Exception as exc:
                    self._json(400, {"ok": False, "error": str(exc)})

            def do_POST(self) -> None:
                if not self._authorized():
                    return
                path = urllib.parse.urlparse(self.path).path
                try:
                    body = self._read_json()
                    if path == "/api/chat":
                        runtime.start_chat(str(body.get("text") or ""), body.get("attachments") or [])
                        self._json(200, {"ok": True})
                    elif path == "/api/plan/update":
                        plan = runtime.update_plan_from_ui(body.get("todos"), body.get("goal"))
                        self._json(200, {"ok": True, "plan": plan})
                    elif path == "/api/resume":
                        self._json(200, runtime.resume_task())
                    elif path == "/api/stop":
                        self._json(200, runtime.stop())
                    elif path == "/api/approve":
                        ok = runtime.approvals.resolve(str(body.get("approval_id") or ""), str(body.get("decision") or "deny"))
                        self._json(200, {"ok": ok})
                    elif path == "/api/config":
                        updates = dict(body)
                        save_env = bool(updates.pop("save_env", True))
                        state = runtime.update_config(updates, save_env=save_env)
                        self._json(200, {"ok": True, "state": state})
                    elif path == "/api/project/add":
                        state = runtime.add_project(str(body.get("path") or ""))
                        self._json(200, {"ok": True, "state": state})
                    elif path == "/api/session/new":
                        state = runtime.new_session(body.get("workspace_root"), kind=str(body.get("kind") or "workspace"), project_label=body.get("project_label"))
                        self._json(200, {"ok": True, "state": state})
                    elif path == "/api/session/load":
                        sid = str(body.get("session_id") or "")
                        if runtime.running or runtime.compacting:
                            meta, _, ui_items = runtime.store.load(sid)
                            self._json(200, {"ok": True, "readonly": True, "meta": meta, "ui_items": ui_items, "state": runtime.state()})
                        else:
                            res = runtime.load_session(sid)
                            self._json(200, {"ok": True, "readonly": False, **res})
                    elif path == "/api/session/rename":
                        res = runtime.rename_session(str(body.get("session_id") or runtime.session.session_id), str(body.get("title") or ""), auto=False)
                        # Persist rename by updating file meta directly (already writes full file in rename_session)
                        self._json(200, {"ok": True, **res, "state": runtime.state()})
                    elif path == "/api/session/delete":
                        runtime.delete_session(str(body.get("session_id") or ""))
                        self._json(200, {"ok": True, "state": runtime.state()})
                    elif path == "/api/compact":
                        self._json(200, runtime.compact_history())
                    elif path == "/api/models":
                        try:
                            b_url = str(body.get("base_url") or "").strip() or None
                            b_key_raw = body.get("api_key")
                            b_key = "".join(str(b_key_raw or "").split()) or None
                            b_prov = str(body.get("provider") or "").strip() or None
                            preset_name = str(body.get("preset_name") or "").strip()
                            if preset_name:
                                found = next((x for x in runtime.list_presets() if x.get("name") == preset_name), None)
                                if found:
                                    b_url = found.get("base_url") or b_url
                                    b_key = found.get("api_key") or None
                                    b_prov = found.get("provider") or b_prov
                            models = runtime.llm.fetch_models(base_url=b_url, api_key=b_key, provider=b_prov)
                            self._json(200, {"ok": True, "models": models})
                        except Exception as exc:
                            self._json(200, {"ok": False, "error": str(exc)[:300]})
                    elif path == "/api/test_connection":
                        self._json(200, runtime.test_connection(body))
                    elif path == "/api/diff/restore":
                        p = str(body.get("path") or "")
                        info = runtime.tools.backups.restore(Path(p).resolve())
                        self._json(200, {"ok": True, "result": info, "modified_files": runtime.tools.backups.summary_list()})
                    elif path == "/api/shell/manual":
                        ui = runtime.run_manual_command(str(body.get("command") or ""), body.get("cwd"))
                        self._json(200, {"ok": True, "result": ui})
                    elif path == "/api/presets":
                        action = str(body.get("action") or "save")
                        if action == "delete":
                            presets = runtime.delete_preset(str(body.get("name") or ""))
                            self._json(200, {"ok": True, "presets": presets})
                        elif action == "apply":
                            state = runtime.apply_preset(str(body.get("name") or ""), str(body.get("model") or "").strip() or None)
                            self._json(200, {"ok": True, "state": state, "presets": runtime.list_public_presets()})
                        elif action == "add_model":
                            presets = runtime.add_preset_model(str(body.get("name") or ""), str(body.get("model") or ""), body.get("context_window"), body.get("compact_threshold"))
                            self._json(200, {"ok": True, "presets": presets})
                        elif action == "add_models_batch":
                            presets = runtime.add_preset_models(str(body.get("name") or ""), body.get("models") or [])
                            self._json(200, {"ok": True, "presets": presets})
                        elif action == "remove_model":
                            presets = runtime.remove_preset_model(str(body.get("name") or ""), str(body.get("model") or ""))
                            self._json(200, {"ok": True, "presets": presets})
                        elif action == "rename":
                            presets = runtime.rename_preset(str(body.get("name") or ""), str(body.get("new_name") or ""), str(body.get("base_url") or ""), str(body.get("provider") or ""))
                            self._json(200, {"ok": True, "presets": presets})
                        else:
                            presets = runtime.save_preset(body)
                            self._json(200, {"ok": True, "presets": presets})
                    elif path == "/api/shutdown":
                        self._json(200, {"ok": True})
                        threading.Thread(target=self.server.shutdown, daemon=True).start()
                    else:
                        self._json(404, {"ok": False, "error": "Not found"})
                except RuntimeError as exc:
                    self._json(409, {"ok": False, "error": str(exc)})
                except Exception as exc:
                    self._json(400, {"ok": False, "error": str(exc)})

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        return f"http://127.0.0.1:{self.port}"

    def stop(self) -> None:
        if self.httpd is not None:
            try:
                self.httpd.shutdown()
            except Exception:
                pass
            try:
                self.httpd.server_close()
            except Exception:
                pass
            self.httpd = None
