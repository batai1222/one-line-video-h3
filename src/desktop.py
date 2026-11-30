"""Windows desktop window, single-instance focus, smart downloads, and lifecycle (v2)."""

import argparse
import ctypes
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
from ctypes import wintypes
from http.server import ThreadingHTTPServer
from pathlib import Path

import webview

from server import H3App, Handler, make_readable_filename, write_atomic


TITLE = "一句成片 · MiniMax-H3"


class FLASHWINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("hwnd", wintypes.HWND),
        ("dwFlags", wintypes.DWORD),
        ("uCount", wintypes.UINT),
        ("dwTimeout", wintypes.DWORD),
    ]


def message(text):
    ctypes.windll.user32.MessageBoxW(None, text, TITLE, 0x10)


def known_folder(folder_id, fallback):
    folder = ctypes.create_unicode_buffer(260)
    result = ctypes.windll.shell32.SHGetFolderPathW(None, folder_id, None, 0, folder)
    return Path(folder.value) if result == 0 and folder.value else Path.home() / fallback


def focus_existing_window():
    """Find an already-open 一句成片 window and bring it to the foreground."""
    if os.name != "nt":
        return False
    user32 = ctypes.windll.user32
    hwnd = user32.FindWindowW(None, TITLE)
    if not hwnd:
        return False
    SW_RESTORE = 9
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, SW_RESTORE)
    else:
        user32.ShowWindow(hwnd, 5)  # SW_SHOW
    user32.SetForegroundWindow(hwnd)
    return True


def notify_window_completion():
    """Flash taskbar button and play a gentle chime when a video completes in background."""
    if os.name != "nt":
        return
    try:
        user32 = ctypes.windll.user32
        hwnd = user32.FindWindowW(None, TITLE)
        if hwnd and user32.GetForegroundWindow() != hwnd:
            info = FLASHWINFO(
                cbSize=ctypes.sizeof(FLASHWINFO),
                hwnd=hwnd,
                dwFlags=0x00000003 | 0x0000000C,  # FLASHW_ALL | FLASHW_TIMERNOFG
                uCount=3,
                dwTimeout=0,
            )
            user32.FlashWindowEx(ctypes.byref(info))
            user32.MessageBeep(0x00000040)  # MB_ICONASTERISK
    except Exception:
        pass


class DownloadControls:
    def __init__(self, app):
        self._app = app
        self._window = None
        self._settings = app.state_dir / "download-folder.json"
        self._folder = known_folder(0x0010, "Desktop")
        try:
            saved = Path(json.loads(self._settings.read_text(encoding="utf-8")))
            if saved.is_absolute():
                self._folder = saved
        except (OSError, ValueError, TypeError):
            pass

    def _bind(self, window):
        self._window = window

    def get_folder(self):
        return str(self._folder)

    def choose_download_folder(self):
        chosen = self._window.create_file_dialog(
            webview.FileDialog.FOLDER,
            directory=str(self._folder) if self._folder.is_dir() else "",
        )
        if not chosen:
            return {}
        folder = Path(chosen[0])
        try:
            write_atomic(self._settings, json.dumps(str(folder), ensure_ascii=False).encode("utf-8"))
        except OSError:
            return {"error": "无法记住下载位置，请重试。"}
        self._folder = folder
        return {"folder": str(folder)}

    def open_file_location(self, job_id):
        if not isinstance(job_id, str) or not re.fullmatch(r"[0-9a-f]{32}", job_id):
            return {"error": "无效的任务编号。"}
        source = self._app.video_path(job_id)
        if not source.is_file():
            return {"error": "本地视频文件不存在或尚未保存。"}
        try:
            subprocess.Popen(["explorer.exe", f"/select,{str(source)}"])
            return {"ok": True}
        except OSError:
            return {"error": "无法打开文件资源管理器。"}

    def download_video(self, job_id):
        if not isinstance(job_id, str) or not re.fullmatch(r"[0-9a-f]{32}", job_id):
            return {"error": "请先选择一个已完成的视频。"}
        source = self._app.video_path(job_id)
        if not source.is_file():
            return {"error": "这条视频尚未保存到本机。"}

        # Ensure destination directory exists (handle removed folder gracefully)
        target_dir = self._folder
        try:
            target_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            return {"error": f"无法访问下载位置 {target_dir}。请点击「更改位置」重新选择文件夹。"}

        # Give even legacy v1 videos a clean readable filename when copied to Desktop
        with self._app.lock:
            state = self._app.jobs.get(job_id) or {}
        if state.get("savedName"):
            dest_name = state["savedName"]
        elif state.get("prompt"):
            dest_name = make_readable_filename(job_id, state["prompt"], state.get("submitted", 0))
        else:
            dest_name = source.name

        destination = target_dir / dest_name
        if destination.is_file():
            return {"path": str(destination), "exists": True}
        temporary = None
        try:
            with source.open("rb") as video, tempfile.NamedTemporaryFile(
                mode="wb", dir=target_dir, prefix=".h3-", suffix=".part", delete=False,
            ) as pending:
                temporary = Path(pending.name)
                shutil.copyfileobj(video, pending, length=256 * 1024)
            os.replace(temporary, destination)
            return {"path": str(destination)}
        except FileExistsError:
            return {"path": str(destination), "exists": True}
        except OSError:
            return {"error": "无法写入下载文件夹。请检查磁盘空间或更改下载位置后重试。"}
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass


def acquire_single_instance_mutex():
    """Return a Windows mutex handle if this is the first instance, or None if already running."""
    if os.name != "nt":
        return True
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    handle = kernel32.CreateMutexW(None, False, "Local\\OneLineVideo_MiniMaxH3_SingleInstance")
    ERROR_ALREADY_EXISTS = 183
    if handle and ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
        kernel32.CloseHandle(handle)
        return None
    return handle


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=0, help="Local loopback HTTP port (0 = auto assign)")
    parser.add_argument("--state-dir", type=Path, default=Path(os.environ["LOCALAPPDATA"]) / "H3VideoDesk")
    parser.add_argument("--video-dir", type=Path)
    args = parser.parse_args()

    mutex_handle = None
    if args.port == 0:
        mutex_handle = acquire_single_instance_mutex()
        if mutex_handle is None:
            if focus_existing_window():
                return
            message("应用已在运行中，请切换到现有窗口。")
            return

    try:
        http = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    except OSError:
        if focus_existing_window():
            return
        message(f"无法监听本地端口 {args.port}。若应用已经打开，请切换到现有窗口。")
        return

    try:
        video_dir = args.video_dir or known_folder(0x000e, "Videos") / "一句成片"
        app = H3App(args.state_dir, video_dir, on_job_complete=lambda _job: notify_window_completion())
        downloads = DownloadControls(app)
        app.download_folder_getter = downloads.get_folder
        http.app = app
    except (OSError, ValueError):
        http.server_close()
        message("无法读取程序文件或写入本机数据目录。请重新下载应用后再试。")
        return

    thread = threading.Thread(target=http.serve_forever, daemon=True)
    thread.start()
    try:
        webview.settings["ALLOW_DOWNLOADS"] = True
        window = webview.create_window(
            TITLE,
            f"http://127.0.0.1:{http.server_port}/",
            width=1160,
            height=780,
            min_size=(620, 620),
            text_select=True,
            background_color="#141519",
            js_api=downloads,
        )
        downloads._bind(window)
        webview.start(gui="edgechromium")
    except Exception:
        message("桌面窗口启动失败。请确认系统已安装 Microsoft Edge WebView2 Runtime。")
    finally:
        app.shutdown(wait_saving_seconds=8.0)
        http.shutdown()
        http.server_close()
        if mutex_handle and mutex_handle is not True:
            ctypes.windll.kernel32.CloseHandle(mutex_handle)


if __name__ == "__main__":
    main()
