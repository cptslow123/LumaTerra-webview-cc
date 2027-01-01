from __future__ import annotations

import argparse
import logging
import shutil
import subprocess
import sys
import time
import traceback
from pathlib import Path

from .agent import AgentRuntime
from .config import GUI_ROOT, load_config
from .server import LocalServer

LOG_DIR = GUI_ROOT / "data" / "logs"
LOG_FILE = LOG_DIR / "gui.log"


def _setup_logging() -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        filename=str(LOG_FILE),
        filemode="a",
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        encoding="utf-8",
    )
    logging.info("=== GUI Agent starting (pid=%s) ===", __import__("os").getpid())


def _show_error_dialog(title: str, message: str) -> None:
    """Only popup native dialog on fatal errors (no console window needed)."""
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(
            0,
            f"{message}\n\n日志位置：{LOG_FILE}",
            title,
            0x10 | 0x0,  # MB_ICONERROR
        )
    except Exception:
        pass



def _set_native_window_icon_and_appid() -> None:
    """Set icon.ico on our native window (titlebar + taskbar) via Win32, works for both pywebview & Edge --app."""
    import ctypes
    from ctypes import wintypes
    import threading

    def worker() -> None:
        ico_path = str(GUI_ROOT / "icon.ico")
        if not Path(ico_path).is_file():
            return
        user32 = ctypes.windll.user32
        shell32 = ctypes.windll.shell32
        try:
            shell32.SetCurrentProcessExplicitAppUserModelID("LumaTerra.Desktop")
        except Exception:
            pass

        hwnds: list[int] = []
        EnumWindowsProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        user32.LoadImageW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT, ctypes.c_int, ctypes.c_int, wintypes.UINT]
        user32.LoadImageW.restype = wintypes.HANDLE
        user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]

        hicon_small = user32.LoadImageW(None, ico_path, 1, 16, 16, 0x10)
        hicon_big = user32.LoadImageW(None, ico_path, 1, 64, 64, 0x10)

        deadline = time.time() + 30
        applied = set()
        while time.time() < deadline:
            found: list[int] = []

            def cb(hwnd, lparam):
                if user32.IsWindowVisible(hwnd):
                    buf = ctypes.create_unicode_buffer(256)
                    user32.GetWindowTextW(hwnd, buf, 256)
                    if buf.value.strip() == "LumaTerra":
                        found.append(int(hwnd))
                return True

            user32.EnumWindows(EnumWindowsProc(cb), 0)
            for hwnd in found:
                if hwnd not in applied:
                    if hicon_small:
                        user32.SendMessageW(hwnd, 0x0080, 0, hicon_small)
                    if hicon_big:
                        user32.SendMessageW(hwnd, 0x0080, 1, hicon_big)
                    user32.SetWindowPos(hwnd, None, 0, 0, 0, 0, 0x0027)
                    applied.add(hwnd)
            time.sleep(0.8)

    threading.Thread(target=worker, daemon=True).start()

def _find_edge_app() -> str | None:
    candidates = [
        Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
        Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
    ]
    for p in candidates:
        if p.is_file():
            return str(p)
    return shutil.which("msedge")


def main(argv: list[str] | None = None) -> None:
    _setup_logging()
    parser = argparse.ArgumentParser(description="GUI Agent Desktop (Claude-style)")
    parser.add_argument("--no-webview", action="store_true", help="只用 Edge --app 窗口")
    parser.add_argument("--server-only", action="store_true", help="只启动本地服务并打印 URL（自动测试用）")
    parser.add_argument("--env", default=None, help="指定 .env 文件路径")
    args = parser.parse_args(argv)

    cfg = load_config(env_path=Path(args.env) if args.env else None)
    runtime = AgentRuntime(cfg)
    server = LocalServer(runtime)
    url = server.start()
    _set_native_window_icon_and_appid()
    logging.info("Local server started: %s", url)
    if sys.stdout is not None:
        try:
            print(f"GUI Agent local server: {url}", flush=True)
        except Exception:
            pass

    closed = {"flag": False}

    def cleanup() -> None:
        if closed["flag"]:
            return
        closed["flag"] = True
        logging.info("Shutting down GUI Agent...")
        runtime.close()
        server.stop()

    try:
        if args.server_only:
            while True:
                time.sleep(1)
        elif not args.no_webview:
            try:
                import webview
                window = webview.create_window(
                    title="LumaTerra",
                    url=url,
                    width=1280,
                    height=860,
                    min_size=(900, 620),
                    background_color="#FAF9F5" if cfg.theme == "light" else "#1F1E1B",
                )
                window.events.closed += cleanup
                webview.start(debug=False)
            except Exception as exc:
                logging.warning("pywebview failed, falling back to Edge --app: %s", exc)
                if _find_edge_app():
                    _run_edge_app(url, cleanup)
                else:
                    raise RuntimeError(f"原生窗口启动失败且无可用 Edge 兜底：{exc}") from exc
        else:
            _run_edge_app(url, cleanup)
    except KeyboardInterrupt:
        logging.info("Interrupted by user")
    except Exception as exc:
        logging.error("Fatal error: %s\n%s", exc, traceback.format_exc())
        cleanup()
        _show_error_dialog("LumaTerra 运行错误", f"程序遇到错误已停止：\n{exc}")
        sys.exit(1)
    finally:
        cleanup()


def _run_edge_app(url: str, cleanup) -> None:
    edge = _find_edge_app()
    if not edge:
        raise RuntimeError("未找到 Edge，无法打开桌面窗口。日志：" + str(LOG_FILE))
    profile_dir = str(GUI_ROOT / "data" / "edge_profile")
    proc = subprocess.Popen(
        [edge, f"--app={url}", "--window-size=1280,860", "--no-first-run", "--no-default-browser-check", "--disable-background-mode", f"--user-data-dir={profile_dir}"],
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    try:
        while proc.poll() is None:
            time.sleep(0.5)
    finally:
        cleanup()
