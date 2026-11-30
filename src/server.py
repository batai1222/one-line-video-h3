"""Loopback web server and ComfyUI MiniMax-H3 orchestrator (v2)."""

import base64
import binascii
import ctypes
import datetime
import http.client
import io
import json
import os
import queue as pyqueue
import re
import secrets
import shutil
import socket
import ssl
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from ctypes import wintypes
from http.server import BaseHTTPRequestHandler
from pathlib import Path

try:
    from PIL import Image
except ImportError:
    Image = None


ROOT = Path(__file__).resolve().parent
DEFAULT_BASE_URL = ""
DEFAULTS = {
    "mode": "standard",
    "width": 768,
    "height": 448,
    "frames": 124,
    "steps": 20,
    "sampler": "res_multistep",
    "scheduler": "simple",
    "denoise": 1,
    "audio": True,
    "refImageSize": "match",
}
MAX_IMAGE = 12 * 1024 * 1024
MAX_REF_IMAGES = 9
# Allow up to 9 base64 images (each already compressed client-side, cap total body at 48 MB)
MAX_BODY = 48 * 1024 * 1024
ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
}
ACTIVE_STATUSES = {"submitted", "confirming", "queued", "running", "saving"}
NODE_STAGE_MAP = {
    "127": "正在加载视频模型",
    "128": "正在加载文本编码器",
    "119": "正在加载视频解码器",
    "120": "正在加载音频解码器",
    "131": "正在理解提示词与首尾帧",
    "136": "正在理解提示词与参考图",
    "129": "正在初始化随机噪声",
    "126": "正在准备引导条件",
    "123": "正在初始化采样器",
    "124": "正在计算采样步进",
    "125": "正在采样生成画面",
    "122": "正在解码视频帧",
    "121": "正在解码同步声音",
    "130": "正在合成音视频流",
    "92": "正在封装 MP4 文件",
}


class AppError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


class Blob(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("data", ctypes.c_void_p)]


def windows_protect(data, encrypt):
    """Use the current Windows user's DPAPI key."""
    if os.name != "nt":
        raise OSError("Windows DPAPI is unavailable")
    raw = ctypes.create_string_buffer(data)
    source = Blob(len(data), ctypes.addressof(raw))
    target = Blob()
    crypt = ctypes.WinDLL("crypt32", use_last_error=True)
    operation = crypt.CryptProtectData if encrypt else crypt.CryptUnprotectData
    operation.argtypes = [
        ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.POINTER(Blob),
        ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob),
    ]
    operation.restype = wintypes.BOOL
    if not operation(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(target)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(target.data, target.size)
    finally:
        kernel = ctypes.WinDLL("kernel32")
        kernel.LocalFree.argtypes = [ctypes.c_void_p]
        kernel.LocalFree.restype = ctypes.c_void_p
        kernel.LocalFree(target.data)


def write_atomic(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.{secrets.token_hex(6)}.tmp")
    try:
        temporary.write_bytes(data)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def normalize_base_url(value):
    if not isinstance(value, str):
        raise AppError("服务器地址格式无效。")
    raw = value.strip().rstrip("/")
    if not raw:
        raise AppError("请填写 ComfyUI 服务器地址。")
    if "://" not in raw:
        raw = "http://" + raw
    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise AppError("服务器地址须以 http:// 或 https:// 开头。")
    base_path = parsed.path.rstrip("/")
    if base_path.endswith("/api"):
        base_path = base_path[:-4]
    return f"{parsed.scheme}://{parsed.netloc}{base_path}"


def sanitize_filename_fragment(text, max_chars=14):
    if not isinstance(text, str):
        return ""
    cleaned = re.sub(r"[\s\r\n]+", " ", text).strip()
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", cleaned)
    cleaned = cleaned.strip(" .")
    if not cleaned:
        return ""
    return cleaned[:max_chars].strip(" .")


def make_readable_filename(local_id, prompt, submitted):
    stamp = datetime.datetime.fromtimestamp(submitted).strftime("%Y%m%d_%H%M")
    frag = sanitize_filename_fragment(prompt, 14)
    short = local_id[:6]
    if frag:
        return f"{stamp}_{frag}_{short}.mp4"
    return f"MiniMax-H3-{stamp}_{short}.mp4"


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        return None


class UpstreamPool:
    """Thread-safe keep-alive HTTP/HTTPS connection pool for direct connections,
    falling back to urllib when system proxy mode is enabled."""

    def __init__(self):
        self._lock = threading.Lock()
        self._pools = {}  # (scheme, host, port) -> LifoQueue of (conn, last_used)
        self._ssl_ctx = ssl.create_default_context()

    def clear(self):
        with self._lock:
            queues = list(self._pools.values())
            self._pools.clear()
        for q in queues:
            while True:
                try:
                    conn, _ = q.get_nowait()
                    try:
                        conn.close()
                    except Exception:
                        pass
                except pyqueue.Empty:
                    break

    def _queue_for(self, key):
        with self._lock:
            q = self._pools.get(key)
            if q is None:
                q = pyqueue.LifoQueue(maxsize=6)
                self._pools[key] = q
            return q

    def _acquire(self, scheme, host, port, timeout):
        key = (scheme, host, port)
        q = self._queue_for(key)
        now = time.monotonic()
        while True:
            try:
                conn, last_used = q.get_nowait()
            except pyqueue.Empty:
                break
            if now - last_used < 25 and conn.sock is not None:
                conn.timeout = timeout
                try:
                    conn.sock.settimeout(timeout)
                    return conn, True
                except OSError:
                    pass
            try:
                conn.close()
            except Exception:
                pass
        if scheme == "https":
            conn = http.client.HTTPSConnection(host, port, timeout=timeout, context=self._ssl_ctx)
        else:
            conn = http.client.HTTPConnection(host, port, timeout=timeout)
        return conn, False

    def _release(self, scheme, host, port, conn):
        key = (scheme, host, port)
        q = self._queue_for(key)
        try:
            q.put_nowait((conn, time.monotonic()))
        except pyqueue.Full:
            try:
                conn.close()
            except Exception:
                pass

    def request_bytes(self, base_url, auth, method, api_path, data=None, content_type=None,
                      extra_headers=None, use_proxy=False, timeout=15):
        """Perform an upstream request and return (status, headers_dict, body_bytes)."""
        if use_proxy:
            return self._request_via_urllib(base_url, auth, method, api_path, data, content_type, extra_headers, timeout)
        parsed = urllib.parse.urlsplit(base_url)
        scheme = parsed.scheme
        host = parsed.hostname
        port = parsed.port or (443 if scheme == "https" else 80)
        prefix = parsed.path.rstrip("/")
        full_path = f"{prefix}/api/{api_path}"
        headers = {
            "Connection": "keep-alive",
            **(extra_headers or {}),
        }
        if auth:
            headers["Authorization"] = auth
        if content_type:
            headers["Content-Type"] = content_type
        if data is not None:
            headers["Content-Length"] = str(len(data))

        # Allow 1 transparent retry if a pooled keep-alive socket was closed by server
        for attempt in range(2):
            conn, reused = self._acquire(scheme, host, port, timeout)
            try:
                conn.request(method, full_path, body=data, headers=headers)
                resp = conn.getresponse()
                body = resp.read()
                status = resp.status
                resp_headers = {k.lower(): v for k, v in resp.getheaders()}
                should_close = resp.will_close or resp_headers.get("connection", "").lower() == "close"
                if should_close:
                    conn.close()
                else:
                    self._release(scheme, host, port, conn)
                return status, resp_headers, body
            except (http.client.RemoteDisconnected, http.client.CannotSendRequest,
                    http.client.ResponseNotReady, ConnectionResetError, BrokenPipeError):
                try:
                    conn.close()
                except Exception:
                    pass
                if reused and attempt == 0:
                    continue
                raise
            except Exception:
                try:
                    conn.close()
                except Exception:
                    pass
                raise

    def _request_via_urllib(self, base_url, auth, method, api_path, data, content_type, extra_headers, timeout):
        headers = {**(extra_headers or {})}
        if auth:
            headers["Authorization"] = auth
        if content_type:
            headers["Content-Type"] = content_type
        req = urllib.request.Request(f"{base_url}/api/{api_path}", data=data, headers=headers, method=method)
        opener = urllib.request.build_opener(NoRedirect())
        try:
            with opener.open(req, timeout=timeout) as resp:
                return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
        except urllib.error.HTTPError as exc:
            with exc:
                return exc.code, {k.lower(): v for k, v in exc.headers.items()}, exc.read()

    def open_stream(self, base_url, auth, api_path, use_proxy=False, timeout=60):
        """Open a streaming response for video download."""
        headers = {"Authorization": auth} if auth else {}
        req = urllib.request.Request(f"{base_url}/api/{api_path}", headers=headers)
        handlers = [NoRedirect()] if use_proxy else [urllib.request.ProxyHandler({}), NoRedirect()]
        opener = urllib.request.build_opener(*handlers)
        return opener.open(req, timeout=timeout)


def raise_upstream_http_error(api_path, status, body):
    if status == 401:
        raise AppError("账号或密码无效。请打开连接设置重新登录。", 401)
    if status == 404:
        raise AppError("原站找不到这个资源。", 404)
    if status == 416:
        raise AppError("请求的视频片段超出文件范围。", 416)
    if api_path == "prompt" and status == 400:
        try:
            detail = json.loads(body.decode("utf-8", errors="replace"))
        except ValueError:
            detail = {}
        errors = detail.get("node_errors") or {}
        nodes = "、".join(
            str(node.get("class_type") or key) for key, node in errors.items()
        )
        err_msg = ""
        if isinstance(detail.get("error"), dict):
            err_msg = str(detail["error"].get("message") or "")
        message = "原站拒绝了生成请求，请检查参数或模型配置。"
        if nodes:
            message += f" 涉及节点：{nodes[:160]}。"
        elif err_msg:
            message += f" {err_msg[:160]}"
        raise AppError(message, 422)
    if api_path == "upload/image" and status in (400, 413, 415):
        raise AppError("原站拒绝了图片。请换一张较小的 PNG、JPEG 或 WebP。", 422)
    raise AppError(f"原站暂时无法处理请求（HTTP {status}）。", 502)


def decode_image(value, label):
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > ((MAX_IMAGE + 2) // 3) * 4:
        raise AppError(f"{label}最多 12 MB。", 413)
    try:
        data = base64.b64decode(value, validate=True)
    except (ValueError, binascii.Error):
        raise AppError(f"{label}数据无效。") from None
    if len(data) > MAX_IMAGE:
        raise AppError(f"{label}最多 12 MB。", 413)
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return data, "png", "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return data, "jpg", "image/jpeg"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return data, "webp", "image/webp"
    raise AppError(f"{label}需使用 PNG、JPEG 或 WebP。")


def save_thumbnail(data, dest_path):
    """Save a compact JPEG thumbnail (max 240px) for task history display."""
    if Image is None:
        return False
    try:
        with Image.open(io.BytesIO(data)) as img:
            img = img.convert("RGB")
            img.thumbnail((240, 240))
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=82, optimize=True)
            write_atomic(dest_path, buf.getvalue())
            return True
    except Exception:
        return False


def integer(payload, key, low, high, label, stride=1):
    value = payload.get(key, DEFAULTS.get(key))
    if type(value) is not int or not low <= value <= high or (value - low) % stride:
        raise AppError(f"{label}须在 {low} 至 {high} 之间，步长为 {stride}。")
    return value


class ComfyWebSocketClient:
    """Zero-dependency RFC 6455 TLS/TCP WebSocket listener for ComfyUI progress events."""

    def __init__(self, app):
        self.app = app
        self._stop = threading.Event()
        self._reconnect = threading.Event()
        self._sock = None
        self._sock_lock = threading.Lock()
        self.connected = False
        self._thread = threading.Thread(target=self._run, name="comfy-ws", daemon=True)
        self._thread.start()

    def trigger_reconnect(self):
        self._reconnect.set()
        self._close_sock()

    def stop(self):
        self._stop.set()
        self._reconnect.set()
        self._close_sock()

    def _close_sock(self):
        with self._sock_lock:
            s = self._sock
            self._sock = None
        if s is not None:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
            try:
                s.close()
            except Exception:
                pass

    def _send_frame(self, sock, opcode, payload=b""):
        mask_key = secrets.token_bytes(4)
        length = len(payload)
        header = bytearray([0x80 | opcode])
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask_key)
        masked = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))
        sock.sendall(bytes(header) + masked)

    def _recv_exact(self, sock, buf, n):
        while len(buf) < n:
            chunk = sock.recv(max(4096, n - len(buf)))
            if not chunk:
                raise ConnectionError("WebSocket closed")
            buf.extend(chunk)
        out = bytes(buf[:n])
        del buf[:n]
        return out

    def _connect_and_listen(self, base_url, auth, client_id):
        parsed = urllib.parse.urlsplit(base_url)
        scheme = parsed.scheme
        host = parsed.hostname
        port = parsed.port or (443 if scheme == "https" else 80)
        prefix = parsed.path.rstrip("/")
        ws_path = f"{prefix}/ws?clientId={urllib.parse.quote(client_id)}"

        raw = socket.create_connection((host, port), timeout=12)
        if scheme == "https":
            ctx = ssl.create_default_context()
            sock = ctx.wrap_socket(raw, server_hostname=host)
        else:
            sock = raw
        with self._sock_lock:
            self._sock = sock

        ws_key = base64.b64encode(secrets.token_bytes(16)).decode("ascii")
        host_header = host if (scheme == "https" and port == 443) or (scheme == "http" and port == 80) else f"{host}:{port}"
        auth_line = f"Authorization: {auth}\r\n" if auth else ""
        handshake = (
            f"GET {ws_path} HTTP/1.1\r\n"
            f"Host: {host_header}\r\n"
            f"{auth_line}"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {ws_key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        )
        sock.sendall(handshake.encode("ascii"))
        sock.settimeout(12)
        resp = bytearray()
        while b"\r\n\r\n" not in resp:
            chunk = sock.recv(4096)
            if not chunk:
                raise ConnectionError("Handshake closed")
            resp.extend(chunk)
            if len(resp) > 16384:
                raise ConnectionError("Handshake too large")
        sep = resp.index(b"\r\n\r\n")
        header_bytes = bytes(resp[:sep])
        buf = bytearray(resp[sep + 4:])
        status_line = header_bytes.splitlines()[0].decode("latin1", errors="replace")
        if " 101 " not in status_line:
            raise ConnectionError(f"WS upgrade rejected: {status_line}")

        self.connected = True
        sock.settimeout(30)
        last_ping = time.monotonic()
        frag_opcode = None
        frag_data = bytearray()

        while not self._stop.is_set() and not self._reconnect.is_set():
            try:
                head = self._recv_exact(sock, buf, 2)
            except socket.timeout:
                now = time.monotonic()
                if now - last_ping >= 25:
                    self._send_frame(sock, 0x9, b"hb")
                    last_ping = now
                continue
            b1, b2 = head[0], head[1]
            fin = bool(b1 & 0x80)
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._recv_exact(sock, buf, 2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._recv_exact(sock, buf, 8))[0]
            if length > 8 * 1024 * 1024:
                raise ConnectionError("Frame too large")
            mask_key = self._recv_exact(sock, buf, 4) if masked else None
            payload = self._recv_exact(sock, buf, length) if length else b""
            if masked:
                payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))

            if opcode == 0x8:  # Close
                break
            if opcode == 0x9:  # Ping
                self._send_frame(sock, 0xA, payload[:125])
                continue
            if opcode == 0xA:  # Pong
                continue
            if opcode == 0x0:  # Continuation
                frag_data.extend(payload)
                if fin and frag_opcode == 0x1:
                    self._handle_text(frag_data.decode("utf-8", errors="replace"))
                    frag_opcode = None
                    frag_data.clear()
                elif fin:
                    frag_opcode = None
                    frag_data.clear()
            elif opcode == 0x1:  # Text
                if fin:
                    self._handle_text(payload.decode("utf-8", errors="replace"))
                else:
                    frag_opcode = 0x1
                    frag_data = bytearray(payload)
            elif opcode == 0x2:  # Binary (preview images, ignore)
                if not fin:
                    frag_opcode = 0x2
                    frag_data.clear()

    def _handle_text(self, text):
        try:
            msg = json.loads(text)
        except ValueError:
            return
        if isinstance(msg, dict):
            self.app.on_ws_message(msg)

    def _run(self):
        backoff = 2.0
        while not self._stop.is_set():
            self._reconnect.clear()
            connected, auth, base_url, use_proxy, client_id = self.app.ws_connection_info()
            if not connected or not base_url or use_proxy:
                self.connected = False
                self._reconnect.wait(timeout=3.0)
                continue
            try:
                self._connect_and_listen(base_url, auth, client_id)
                backoff = 2.0
            except Exception:
                pass
            finally:
                self.connected = False
                self._close_sock()
            if self._stop.is_set():
                break
            if not self._reconnect.is_set():
                self._reconnect.wait(timeout=backoff)
                backoff = min(15.0, backoff * 1.6)


class H3App:
    def __init__(self, state_dir, video_dir=None, on_job_complete=None):
        self.state_dir = Path(state_dir)
        self.video_dir = Path(video_dir) if video_dir else self.state_dir / "videos"
        self.thumbs_dir = self.state_dir / "thumbs"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.credential_file = self.state_dir / "connection.dpapi"
        self.jobs_file = self.state_dir / "jobs.json"
        self.settings_file = self.state_dir / "settings.json"
        self.on_job_complete = on_job_complete

        self.lock = threading.RLock()
        self.template = (ROOT / "workflow.json").read_text(encoding="utf-8")
        ref_path = ROOT / "workflow_ref.json"
        self.template_ref = ref_path.read_text(encoding="utf-8") if ref_path.is_file() else None
        self.options = json.loads((ROOT / "options.json").read_text(encoding="utf-8"))

        self.base_url = DEFAULT_BASE_URL
        self.use_proxy = False
        self.username = ""
        self.auth = None
        self.connected = False
        self.auth_mode = "none"
        self.remembered = False
        self.client_id = f"h3desk_{uuid.uuid4().hex[:12]}"
        self.capabilities = {"standardMode": True, "referenceMode": False}

        self.jobs = {}
        self.live_progress = {}  # local_id -> dict(stage, step, maxSteps, percent, ahead, node)
        self.saving = set()
        self.save_errors = {}
        self.queue_cache = None  # (monotonic_ts, pending_list, running_list)
        self.monitor_errors = 0
        self.last_monitor_error = None
        self.download_folder_getter = None
        self._ws_current_prompt_id = None
        self._stop = threading.Event()
        self._wake_monitor = threading.Event()

        self.pool = UpstreamPool()
        self._load_state()

        self.ws = ComfyWebSocketClient(self)
        self._monitor_thread = threading.Thread(target=self._monitor_loop, name="h3-monitor", daemon=True)
        self._monitor_thread.start()
        if self.connected and self.base_url:
            threading.Thread(target=self.refresh_capabilities, daemon=True).start()

    def _load_state(self):
        loaded_cid = False
        try:
            st = json.loads(self.settings_file.read_text(encoding="utf-8"))
            if isinstance(st, dict):
                if st.get("baseUrl"):
                    self.base_url = normalize_base_url(st["baseUrl"])
                if isinstance(st.get("useProxy"), bool):
                    self.use_proxy = st["useProxy"]
                if isinstance(st.get("clientId"), str) and re.fullmatch(r"[A-Za-z0-9_-]{8,64}", st["clientId"]):
                    self.client_id = st["clientId"]
                    loaded_cid = True
                if st.get("authMode") in ("none", "basic"):
                    self.auth_mode = st["authMode"]
                if st.get("autoConnectNoAuth") is True and self.base_url and self.auth_mode == "none":
                    self.connected = True
                    self.remembered = True
        except (OSError, ValueError, AppError):
            pass
        if not loaded_cid:
            self.save_settings()
        try:
            raw_jobs = json.loads(self.jobs_file.read_text(encoding="utf-8"))
            if isinstance(raw_jobs, dict):
                self.jobs = raw_jobs
        except (OSError, ValueError):
            pass
        # Reconcile jobs that already exist on disk
        dirty = False
        for local_id, state in self.jobs.items():
            path = self.video_path(local_id)
            if path.is_file() and state.get("status") != "complete":
                state["status"] = "complete"
                if not state.get("finished"):
                    try:
                        state["finished"] = path.stat().st_mtime
                    except OSError:
                        state["finished"] = time.time()
                dirty = True
        if dirty:
            self.save_jobs()
        try:
            saved = json.loads(windows_protect(self.credential_file.read_bytes(), False))
            if saved.get("auth") and self.base_url:
                self.username, self.auth, self.remembered = saved.get("username", ""), saved["auth"], True
                self.auth_mode = "basic"
                self.connected = True
        except (OSError, ValueError, KeyError):
            pass

    def shutdown(self, wait_saving_seconds=8.0):
        self._stop.set()
        self._wake_monitor.set()
        self.ws.stop()
        deadline = time.monotonic() + wait_saving_seconds
        while time.monotonic() < deadline:
            with self.lock:
                if not self.saving:
                    break
            time.sleep(0.2)
        self.pool.clear()

    def ws_connection_info(self):
        with self.lock:
            return self.connected, self.auth, self.base_url, self.use_proxy, self.client_id

    def save_settings(self):
        try:
            write_atomic(
                self.settings_file,
                json.dumps(
                    {
                        "baseUrl": self.base_url,
                        "useProxy": self.use_proxy,
                        "clientId": self.client_id,
                        "authMode": self.auth_mode,
                        "autoConnectNoAuth": bool(self.connected and self.auth is None and self.remembered),
                    },
                    ensure_ascii=False,
                ).encode("utf-8"),
            )
        except OSError:
            pass

    def save_jobs(self):
        try:
            write_atomic(self.jobs_file, json.dumps(self.jobs, ensure_ascii=False).encode("utf-8"))
        except OSError:
            print("Could not persist task index; keeping it in memory.", flush=True)

    def _upstream_call(self, auth, method, api_path, data=None, content_type=None,
                       extra_headers=None, base_url=None, use_proxy=None):
        with self.lock:
            b_url = base_url if base_url is not None else self.base_url
            u_proxy = use_proxy if use_proxy is not None else self.use_proxy
        attempts = 3 if api_path == "upload/image" else 2 if method == "GET" else 1
        timeout = 45 if api_path == "upload/image" else 35 if api_path == "prompt" else 12
        last_exc = None
        for attempt in range(attempts):
            try:
                status, headers, body = self.pool.request_bytes(
                    b_url, auth, method, api_path, data=data, content_type=content_type,
                    extra_headers=extra_headers, use_proxy=u_proxy, timeout=timeout,
                )
                if 200 <= status < 300:
                    return status, headers, body
                raise_upstream_http_error(api_path, status, body)
            except AppError as exc:
                last_exc = exc
                if exc.status not in (502, 504) or attempt == attempts - 1:
                    raise
                time.sleep(0.8 * (attempt + 1))
            except (OSError, http.client.HTTPException):
                if attempt < attempts - 1:
                    time.sleep(0.8 * (attempt + 1))
                    continue
                if api_path == "prompt":
                    raise AppError("提交时连接中断，原站可能已收到任务。应用会自动核对原站队列。", 504) from None
                raise AppError("连不上原站。请检查网络或代理设置后重试。", 502) from None
        if last_exc:
            raise last_exc

    def upstream_json(self, auth, api_path, payload=None, method=None, base_url=None, use_proxy=None):
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        req_method = method or ("POST" if data is not None else "GET")
        _, _, body = self._upstream_call(
            auth, req_method, api_path, data=data,
            content_type="application/json" if data is not None else None,
            base_url=base_url, use_proxy=use_proxy,
        )
        if not body:
            return {}
        try:
            return json.loads(body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            if api_path == "prompt":
                raise AppError("原站没有返回有效的任务编号。", 502) from None
            raise AppError("原站返回了无法识别的数据。", 502) from None

    def upload_image(self, auth, image):
        data, extension, mime = image
        filename = f"h3_{uuid.uuid4().hex}.{extension}"
        boundary = secrets.token_hex(24)
        fields = (
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"type\"\r\n\r\ninput\r\n"
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"overwrite\"\r\n\r\ntrue\r\n"
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"image\"; "
            f"filename=\"{filename}\"\r\nContent-Type: {mime}\r\n\r\n"
        ).encode("ascii")
        body = fields + data + f"\r\n--{boundary}--\r\n".encode("ascii")
        _, _, resp_body = self._upstream_call(
            auth, "POST", "upload/image", data=body,
            content_type=f"multipart/form-data; boundary={boundary}",
        )
        try:
            result = json.loads(resp_body.decode("utf-8"))
            return "/".join(filter(None, [result.get("subfolder"), result["name"]]))
        except (ValueError, KeyError, TypeError, UnicodeDecodeError):
            raise AppError("图片上传后，原站没有返回有效的文件名。", 502) from None

    def refresh_capabilities(self, auth=None, base_url=None, use_proxy=None, use_explicit_auth=False):
        if use_explicit_auth:
            cred = auth
        else:
            try:
                cred = self.credentials()
            except AppError:
                return self.capabilities
        caps = {"standardMode": True, "referenceMode": False}
        try:
            unet_info = self.upstream_json(
                cred, "object_info/UNETLoader", base_url=base_url, use_proxy=use_proxy
            )
            models = unet_info.get("UNETLoader", {}).get("input", {}).get("required", {}).get("unet_name", [[]])
            names = models[0] if isinstance(models, list) and models and isinstance(models[0], list) else []
            if isinstance(models, list) and len(models) > 1 and isinstance(models[1], dict) and "options" in models[1]:
                names = models[1]["options"]
            caps["standardMode"] = "minimax_h3_fl2va_pruned_int8_convrot.safetensors" in names or not names
            caps["referenceMode"] = bool(
                self.template_ref and "minimax_h3_ref2va_pruned_int8_convrot.safetensors" in names
            )
        except AppError:
            pass
        with self.lock:
            self.capabilities = caps
        return caps

    def avg_generation_seconds(self):
        with self.lock:
            durations = []
            for st in self.jobs.values():
                if st.get("status") == "complete":
                    start = st.get("startedAt") or st.get("submitted")
                    end = st.get("finished")
                    if start and end and 10 <= (end - start) <= 900:
                        durations.append(end - start)
            if not durations:
                return 75
            recent = durations[-8:]
            return round(sum(recent) / len(recent))

    def config(self):
        with self.lock:
            latest = next(reversed(self.jobs), None)
            dl_folder = self.download_folder_getter() if callable(self.download_folder_getter) else None
            return {
                "connected": bool(self.connected and self.base_url),
                "username": self.username,
                "remembered": self.remembered,
                "authMode": self.auth_mode,
                "baseUrl": self.base_url,
                "useProxy": self.use_proxy,
                "wsConnected": self.ws.connected,
                "capabilities": dict(self.capabilities),
                "latestJob": latest,
                "downloadFolder": dl_folder,
                "videoDir": str(self.video_dir),
                "avgGenSeconds": self.avg_generation_seconds(),
                "defaults": DEFAULTS,
                **self.options,
            }

    def _format_job_view(self, local_id, state):
        status = state.get("status", "unchecked")
        live = self.live_progress.get(local_id, {})
        path = self.video_path(local_id)
        file_exists = path.is_file()
        if file_exists and status not in ("complete",):
            status = "complete"
        if local_id in self.saving:
            status = "saving"

        item = {
            "id": local_id,
            "prompt": state.get("prompt"),
            "submitted": state["submitted"],
            "startedAt": state.get("startedAt"),
            "finished": state.get("finished"),
            "seed": state["seed"],
            "status": status,
            "params": state.get("params"),
            "thumbs": state.get("thumbs", []),
            "message": state.get("message"),
        }
        if status in ACTIVE_STATUSES:
            if "ahead" in live:
                item["ahead"] = live["ahead"]
            if live.get("stage"):
                item["stage"] = live["stage"]
            if live.get("maxSteps"):
                item["step"] = live.get("step", 0)
                item["maxSteps"] = live["maxSteps"]
                item["percent"] = live.get("percent", 0)
        if status == "saving":
            err = self.save_errors.get(local_id)
            if err:
                item["message"] = err[1]
        if status == "complete" and file_exists:
            item["videoUrl"] = f"/api/jobs/{local_id}/video"
            item["downloadUrl"] = f"/api/jobs/{local_id}/video?download=1"
            item["savedPath"] = str(path)
            item["savedName"] = path.name
            try:
                item["fileSize"] = path.stat().st_size
            except OSError:
                pass
        return item

    def history(self):
        with self.lock:
            return {
                "wsConnected": self.ws.connected,
                "monitorError": self.last_monitor_error,
                "jobs": [
                    self._format_job_view(local_id, state)
                    for local_id, state in reversed(self.jobs.items())
                ],
            }

    def update_settings(self, payload):
        base_url = normalize_base_url(payload.get("baseUrl", self.base_url))
        use_proxy = payload.get("useProxy", self.use_proxy)
        if type(use_proxy) is not bool:
            raise AppError("代理选项须为布尔值。")
        with self.lock:
            changed = (base_url != self.base_url) or (use_proxy != self.use_proxy)
            self.base_url = base_url
            self.use_proxy = use_proxy
            self.save_settings()
        if changed:
            self.pool.clear()
            self.ws.trigger_reconnect()
            if self.connected and self.base_url:
                threading.Thread(target=self.refresh_capabilities, daemon=True).start()
        return self.config()

    def login(self, payload):
        username = payload.get("username", "")
        password = payload.get("password", "")
        remember = payload.get("remember", False)
        base_url = normalize_base_url(payload.get("baseUrl", self.base_url))
        use_proxy = payload.get("useProxy", self.use_proxy)
        if (
            not isinstance(username, str) or len(username) > 120 or ":" in username
            or not isinstance(password, str) or len(password) > 1024
            or type(remember) is not bool or type(use_proxy) is not bool
        ):
            raise AppError("请填写有效的服务器连接参数。")
        username = username.strip()
        if bool(username) != bool(password):
            raise AppError("使用 Basic 认证时请同时填写用户名和密码；若服务器无需密码，请将两项都留空。")
        auth = (
            "Basic " + base64.b64encode(f"{username}:{password}".encode()).decode("ascii")
            if username and password else None
        )
        node = self.upstream_json(
            auth, "object_info/MiniMaxH3ImageToVideo", base_url=base_url, use_proxy=use_proxy
        )
        if "MiniMaxH3ImageToVideo" not in node:
            raise AppError("目标 ComfyUI 未检测到 MiniMaxH3ImageToVideo 节点。", 502)
        caps = self.refresh_capabilities(
            auth=auth, base_url=base_url, use_proxy=use_proxy, use_explicit_auth=True
        )
        with self.lock:
            if auth and remember:
                encoded = json.dumps({"username": username, "auth": auth}).encode()
                try:
                    write_atomic(self.credential_file, windows_protect(encoded, True))
                except OSError:
                    raise AppError("Windows 无法保存此密码。取消勾选后可在本次运行中登录。", 500) from None
            else:
                self.credential_file.unlink(missing_ok=True)
            self.username, self.auth, self.remembered = username, auth, remember
            self.auth_mode = "basic" if auth else "none"
            self.connected = True
            self.base_url, self.use_proxy = base_url, use_proxy
            self.capabilities = caps
            self.monitor_errors = 0
            self.last_monitor_error = None
            self.save_settings()
            # Resume any auth-paused jobs
            for st in self.jobs.values():
                if st.get("status") == "auth":
                    st["status"] = "submitted"
            self.save_jobs()
        self.pool.clear()
        self.ws.trigger_reconnect()
        self._wake_monitor.set()
        return self.config()

    def logout(self):
        with self.lock:
            self.credential_file.unlink(missing_ok=True)
            self.auth, self.connected, self.remembered = None, False, False
            self.auth_mode = "none"
            for st in self.jobs.values():
                if st.get("status") in ACTIVE_STATUSES:
                    st["status"] = "auth"
            self.save_settings()
            self.save_jobs()
        self.pool.clear()
        self.ws.trigger_reconnect()
        return self.config()

    def credentials(self):
        with self.lock:
            if not self.connected or not self.base_url:
                raise AppError("请先在「连接设置」中配置并连接 ComfyUI 服务器。", 401)
            return self.auth

    def server_status(self):
        auth = self.credentials()
        queue_data = self.upstream_json(auth, "queue")
        pending = sorted(queue_data.get("queue_pending", []), key=lambda row: row[0])
        running = queue_data.get("queue_running", [])
        stats = None
        try:
            stats = self.upstream_json(auth, "system_stats")
        except AppError:
            pass

        with self.lock:
            self.queue_cache = (time.monotonic(), pending, running)
            local = {state["promptId"]: (job_id, state.get("prompt")) for job_id, state in self.jobs.items()}
            avg_sec = self.avg_generation_seconds()

        mine = []
        for row in running:
            if row[1] in local:
                jid, prompt = local[row[1]]
                mine.append({"id": jid, "prompt": prompt, "position": None, "running": True})
        for index, row in enumerate(pending, 1):
            if row[1] in local:
                jid, prompt = local[row[1]]
                mine.append({"id": jid, "prompt": prompt, "position": index, "running": False})

        gpu = None
        ram = None
        if isinstance(stats, dict):
            devices = stats.get("devices") or []
            if devices:
                d = devices[0]
                vtot = d.get("vram_total") or 0
                vfree = d.get("vram_free") or 0
                raw_name = str(d.get("name", "")).split(" : ")[0]
                raw_name = re.sub(r"^cuda:\d+\s+", "", raw_name)
                gpu = {
                    "name": raw_name or "GPU",
                    "vramTotalGB": round(vtot / (1024 ** 3), 1),
                    "vramUsedGB": round(max(0, vtot - vfree) / (1024 ** 3), 1),
                    "vramPercent": round(max(0, vtot - vfree) * 100 / vtot) if vtot else 0,
                }
            sys_info = stats.get("system") or {}
            rtot = sys_info.get("ram_total") or 0
            rfree = sys_info.get("ram_free") or 0
            if rtot:
                ram = {
                    "totalGB": round(rtot / (1024 ** 3), 1),
                    "usedGB": round(max(0, rtot - rfree) / (1024 ** 3), 1),
                    "percent": round(max(0, rtot - rfree) * 100 / rtot),
                }

        return {
            "available": True,
            "pending": len(pending),
            "running": len(running),
            "wsConnected": self.ws.connected,
            "avgGenSeconds": avg_sec,
            "estWaitSeconds": (len(pending) + len(running)) * avg_sec,
            "gpu": gpu,
            "ram": ram,
            "mine": mine,
        }

    def submit(self, payload):
        auth = self.credentials()
        mode = payload.get("mode", "standard")
        if mode not in ("standard", "reference"):
            raise AppError("不支持的生成模式。")
        if mode == "reference" and not self.template_ref:
            raise AppError("当前安装包未包含多图参考工作流。")

        prompt = payload.get("prompt")
        if not isinstance(prompt, str) or not 1 <= len(prompt.strip()) <= 8000:
            raise AppError("请输入 1 至 8000 字的提示词。")
        prompt_clean = prompt.strip()

        width = integer(payload, "width", 256, 1920, "宽度", 32)
        height = integer(payload, "height", 256, 1920, "高度", 32)
        frames = integer(payload, "frames", 124, 362, "帧数", 17)
        steps = integer(payload, "steps", 1, 100, "采样步数")
        seed = payload.get("seed")
        if seed is None:
            seed = secrets.randbelow(2**32)
        if type(seed) is not int or not 0 <= seed <= 2**53 - 1:
            raise AppError("种子应为 0 至 9007199254740991 的整数。")
        sampler = payload.get("sampler", DEFAULTS["sampler"])
        scheduler = payload.get("scheduler", DEFAULTS["scheduler"])
        if sampler not in self.options["samplers"] or scheduler not in self.options["schedulers"]:
            raise AppError("请选择受支持的采样器和调度器。")
        denoise = payload.get("denoise", 1)
        audio = payload.get("audio", True)
        if type(denoise) not in (float, int) or not 0.01 <= denoise <= 1 or type(audio) is not bool:
            raise AppError("降噪强度须在 0.01 至 1 之间，声音选项须为布尔值。")
        ref_image_size = payload.get("refImageSize", "match")
        if ref_image_size not in ("match", "max"):
            raise AppError("参考图缩放模式须为 match 或 max。")

        local_id = uuid.uuid4().hex
        thumb_names = []

        if mode == "standard":
            first_img = decode_image(payload.get("firstImage"), "首帧图片")
            last_img = decode_image(payload.get("lastImage"), "尾帧图片")
            if last_img and not first_img:
                raise AppError("使用尾帧时，请同时提供首帧。")
            graph = json.loads(self.template)
            graph["131"]["inputs"].update(prompt=prompt_clean, width=width, height=height, length=frames)
            for idx, (node_id, field, image, label) in enumerate((
                ("132", "first_frame", first_img, "首帧"),
                ("133", "last_frame", last_img, "尾帧"),
            )):
                if image is not None:
                    try:
                        filename = self.upload_image(auth, image)
                    except AppError as exc:
                        if exc.status not in (502, 504):
                            raise
                        raise AppError(f"{label}图片上传失败，视频任务还未提交。请稍后重试。", exc.status) from None
                    graph[node_id] = {"class_type": "LoadImage", "inputs": {"image": filename}}
                    graph["131"]["inputs"][field] = [node_id, 0]
                    tname = f"{local_id}_{idx}.jpg"
                    if save_thumbnail(image[0], self.thumbs_dir / tname):
                        thumb_names.append(tname)
            params = {
                "mode": "standard", "width": width, "height": height, "frames": frames,
                "steps": steps, "sampler": sampler, "scheduler": scheduler, "denoise": denoise,
                "audio": audio, "hasFirst": bool(first_img), "hasLast": bool(last_img),
            }
        else:
            raw_refs = payload.get("refImages")
            if not isinstance(raw_refs, list) or not 1 <= len(raw_refs) <= MAX_REF_IMAGES:
                raise AppError(f"多图参考模式请提供 1 至 {MAX_REF_IMAGES} 张参考图片。")
            decoded_refs = [decode_image(val, f"参考图 {i + 1}") for i, val in enumerate(raw_refs)]
            graph = json.loads(self.template_ref)
            graph["136"]["inputs"].update(
                prompt=prompt_clean, width=width, height=height, length=frames,
                ref_image_size=ref_image_size,
            )
            if not audio:
                graph["136"]["inputs"].pop("audio_vae", None)
            for idx, image in enumerate(decoded_refs):
                try:
                    filename = self.upload_image(auth, image)
                except AppError as exc:
                    if exc.status not in (502, 504):
                        raise
                    raise AppError(f"参考图 {idx + 1} 上传失败，视频任务还未提交。请稍后重试。", exc.status) from None
                node_id = str(200 + idx)
                graph[node_id] = {"class_type": "LoadImage", "inputs": {"image": filename}}
                graph["136"]["inputs"][f"ref_images.ref_image_{idx}"] = [node_id, 0]
                tname = f"{local_id}_{idx}.jpg"
                if save_thumbnail(image[0], self.thumbs_dir / tname):
                    thumb_names.append(tname)
            params = {
                "mode": "reference", "width": width, "height": height, "frames": frames,
                "steps": steps, "sampler": sampler, "scheduler": scheduler, "denoise": denoise,
                "audio": audio, "refImageSize": ref_image_size, "refCount": len(decoded_refs),
            }

        graph["129"]["inputs"]["noise_seed"] = seed
        graph["123"]["inputs"]["sampler_name"] = sampler
        graph["124"]["inputs"].update(scheduler=scheduler, steps=steps, denoise=denoise)
        if not audio:
            graph["130"]["inputs"].pop("audio", None)
            graph.pop("121", None)
            graph.pop("120", None)

        submitted = time.time()
        graph["92"]["inputs"]["filename_prefix"] = "h3-desk/" + local_id
        prompt_id = str(uuid.UUID(hex=local_id))
        confirming = False
        try:
            result = self.upstream_json(auth, "prompt", {
                "prompt": graph, "client_id": self.client_id, "prompt_id": prompt_id,
            })
            reported = result.get("prompt_id")
            if isinstance(reported, str) and re.fullmatch(r"[0-9a-fA-F-]{32,36}", reported):
                prompt_id = reported
            else:
                confirming = True
        except AppError as exc:
            if exc.status not in (502, 504):
                raise
            confirming = True

        saved_name = make_readable_filename(local_id, prompt_clean, submitted)
        with self.lock:
            self.jobs[local_id] = {
                "promptId": prompt_id,
                "seed": seed,
                "submitted": submitted,
                "confirming": confirming,
                "prompt": prompt_clean,
                "status": "confirming" if confirming else "submitted",
                "params": params,
                "thumbs": thumb_names,
                "savedName": saved_name,
            }
            self.live_progress[local_id] = {"stage": "等待原站分配任务"}
            self.monitor_errors = 0
            self.last_monitor_error = None
            self.save_jobs()
            job_view = self._format_job_view(local_id, self.jobs[local_id])
        self._wake_monitor.set()
        return job_view

    def video_path(self, local_id):
        with self.lock:
            state = self.jobs.get(local_id) or {}
            saved_name = state.get("savedName")
        if saved_name:
            named_path = self.video_dir / saved_name
            if named_path.is_file():
                return named_path
        legacy_path = self.video_dir / f"MiniMax-H3-{local_id}.mp4"
        if legacy_path.is_file():
            return legacy_path
        if saved_name:
            return self.video_dir / saved_name
        return legacy_path

    def on_ws_message(self, msg):
        mtype = msg.get("type")
        data = msg.get("data") or {}
        prompt_id = data.get("prompt_id")
        with self.lock:
            if prompt_id and mtype in ("execution_start", "executing"):
                self._ws_current_prompt_id = None if (mtype == "executing" and data.get("node") is None) else prompt_id
            elif not prompt_id and mtype in ("execution_start", "executing", "progress", "progress_state"):
                prompt_id = self._ws_current_prompt_id
                if not prompt_id:
                    for lid_r, st_r in self.jobs.items():
                        if st_r.get("status") == "running":
                            prompt_id = st_r.get("promptId")
                            break
            local_id = None
            if prompt_id:
                for lid, st in self.jobs.items():
                    if st.get("promptId") == prompt_id:
                        local_id = lid
                        break
            if not local_id:
                if mtype == "status":
                    # Queue state changed on server; wake monitor if we have active jobs
                    if any(st.get("status") in ACTIVE_STATUSES for st in self.jobs.values()):
                        self._wake_monitor.set()
                return

            state = self.jobs[local_id]
            live = self.live_progress.setdefault(local_id, {})

            if mtype == "execution_start":
                state["status"] = "running"
                if not state.get("startedAt"):
                    state["startedAt"] = time.time()
                live["stage"] = "原站已开始处理"
                live.pop("ahead", None)
                self.save_jobs()

            elif mtype == "executing":
                node = data.get("node")
                if node is None:
                    # Execution finished for this prompt! Wake monitor immediately to fetch history & archive.
                    live["stage"] = "生成完成，准备下载"
                    live["percent"] = 100
                    self._wake_monitor.set()
                else:
                    state["status"] = "running"
                    if not state.get("startedAt"):
                        state["startedAt"] = time.time()
                    node_str = str(node)
                    live["node"] = node_str
                    if node_str != "125":
                        live.pop("step", None)
                        live.pop("maxSteps", None)
                        live["stage"] = NODE_STAGE_MAP.get(node_str, f"正在处理节点 {node_str}")
                    elif not live.get("maxSteps"):
                        live["stage"] = NODE_STAGE_MAP.get(node_str, "正在采样生成画面")
                    live.pop("ahead", None)

            elif mtype == "progress":
                val = data.get("value", 0)
                mx = data.get("max", 0)
                if isinstance(mx, (int, float)) and mx > 0:
                    state["status"] = "running"
                    pct = max(0, min(100, int(round(val * 100 / mx))))
                    live["step"] = int(val)
                    live["maxSteps"] = int(mx)
                    live["percent"] = pct
                    node_str = str(data.get("node") or live.get("node") or "125")
                    base_stage = NODE_STAGE_MAP.get(node_str, "正在采样生成画面")
                    live["stage"] = f"{base_stage} ({int(val)}/{int(mx)} 步 · {pct}%)"

            elif mtype == "progress_state":
                nodes = data.get("nodes") or {}
                for nid, ninfo in nodes.items():
                    if isinstance(ninfo, dict) and ninfo.get("state") == "running":
                        state["status"] = "running"
                        val = ninfo.get("value", 0)
                        mx = ninfo.get("max", 0)
                        base_stage = NODE_STAGE_MAP.get(str(nid), "正在生成中")
                        if mx and mx > 1:
                            pct = max(0, min(100, int(round(val * 100 / mx))))
                            live["step"] = int(val)
                            live["maxSteps"] = int(mx)
                            live["percent"] = pct
                            live["stage"] = f"{base_stage} ({int(val)}/{int(mx)} · {pct}%)"
                        else:
                            live["stage"] = base_stage
                        break

            elif mtype in ("executed", "execution_success", "execution_error", "execution_interrupted"):
                self._wake_monitor.set()

    def _extract_history_times(self, record):
        started = None
        finished = None
        for item in record.get("status", {}).get("messages", []):
            if not isinstance(item, list) or len(item) < 2 or not isinstance(item[1], dict):
                continue
            ev, info = item[0], item[1]
            ts = info.get("timestamp")
            if isinstance(ts, (int, float)) and ts > 1_000_000_000:
                sec = ts / 1000.0 if ts > 1e11 else float(ts)
                if ev == "execution_start":
                    started = sec
                elif ev in ("execution_success", "execution_error", "execution_interrupted"):
                    finished = sec
        return started, finished

    def _inspect_history_record(self, record):
        files = record.get("outputs", {}).get("92", {})
        for items in files.values():
            for item in items if isinstance(items, list) else []:
                if isinstance(item, dict) and str(item.get("filename", "")).lower().endswith(".mp4"):
                    return "complete", item, None
        status_obj = record.get("status", {})
        for event, message in status_obj.get("messages", []):
            if event == "execution_interrupted":
                return "cancelled", None, "任务已中止。"
            if event == "execution_error":
                detail = str(message.get("exception_message", "")).splitlines() if isinstance(message, dict) else []
                reason = detail[0][:240] if detail else "原站中止了生成。"
                return "failed", None, reason
        return "failed", None, "原站没有生成可播放的 MP4。"

    def _start_archive(self, local_id, auth, file_info):
        with self.lock:
            if local_id in self.saving:
                return
            self.saving.add(local_id)
            self.jobs[local_id]["status"] = "saving"
            self.live_progress.setdefault(local_id, {})["stage"] = "成片已出，正在下载到本机"
            self.save_jobs()
        threading.Thread(
            target=self.archive_video, args=(local_id, auth, file_info), daemon=True
        ).start()

    def archive_video(self, local_id, auth, file_info):
        path = self.video_path(local_id)
        temporary = path.with_name(path.name + ".part")
        query = urllib.parse.urlencode({
            "filename": file_info["filename"],
            "subfolder": file_info.get("subfolder", ""),
            "type": file_info.get("type", "output"),
        })
        error = None
        with self.lock:
            base_url = self.base_url
            use_proxy = self.use_proxy
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with self.pool.open_stream(base_url, auth, f"view?{query}", use_proxy=use_proxy, timeout=60) as response, \
                    temporary.open("wb") as output:
                header = response.read(12)
                if len(header) < 12 or header[4:8] != b"ftyp":
                    raise AppError("原站返回的视频文件无效。")
                output.write(header)
                shutil.copyfileobj(response, output, length=256 * 1024)
                expected = response.headers.get("Content-Length")
                if expected and output.tell() != int(expected):
                    raise AppError("视频下载中断。")
            os.replace(temporary, path)
        except AppError as exc:
            error = f"{exc} 将自动重试保存。"
        except (OSError, http.client.HTTPException, ValueError, urllib.error.URLError):
            error = "下载或写入本机失败，请检查网络和视频目录，将自动重试。"
        finally:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
            notify_job = None
            with self.lock:
                self.saving.discard(local_id)
                state = self.jobs.get(local_id)
                if state is not None:
                    if error:
                        prev_count = self.save_errors.get(local_id, (0, "", 0))[2] + 1
                        self.save_errors[local_id] = (time.monotonic() + 8, error, prev_count)
                        if prev_count >= 4:
                            state["status"] = "paused"
                            state["message"] = "多次保存失败，可点击「重新查询任务」重试下载。"
                            self.save_jobs()
                    else:
                        self.save_errors.pop(local_id, None)
                        state["status"] = "complete"
                        state.pop("message", None)
                        if not state.get("finished"):
                            state["finished"] = time.time()
                        self.live_progress.pop(local_id, None)
                        self.save_jobs()
                        notify_job = self._format_job_view(local_id, state)
            if notify_job and callable(self.on_job_complete):
                try:
                    self.on_job_complete(notify_job)
                except Exception:
                    pass

    def _poll_once(self):
        """Shared poll pass: 1 /api/queue call for ALL active jobs + selective /api/history."""
        with self.lock:
            connected = self.connected and bool(self.base_url)
            auth = self.auth
            active_ids = [
                lid for lid, st in self.jobs.items()
                if st.get("status") in ACTIVE_STATUSES and lid not in self.saving
            ]
        if not connected or not active_ids:
            return False

        # Skip jobs cooling down from a save error
        now_mono = time.monotonic()
        check_ids = []
        with self.lock:
            for lid in active_ids:
                err = self.save_errors.get(lid)
                if err and now_mono < err[0]:
                    continue
                if self.video_path(lid).is_file():
                    self.jobs[lid]["status"] = "complete"
                    if not self.jobs[lid].get("finished"):
                        self.jobs[lid]["finished"] = time.time()
                    self.save_jobs()
                    continue
                check_ids.append(lid)
        if not check_ids:
            return True

        # Single shared /api/queue request for ALL active jobs!
        queue_data = self.upstream_json(auth, "queue")
        pending = sorted(queue_data.get("queue_pending", []), key=lambda row: row[0])
        running = queue_data.get("queue_running", [])
        running_pids = {row[1] for row in running}
        running_cids = {
            row[1]: row[3].get("client_id")
            for row in running
            if len(row) > 3 and isinstance(row[3], dict) and isinstance(row[3].get("client_id"), str)
        }
        pending_pos = {row[1]: idx for idx, row in enumerate(pending)}

        need_history = []
        changed = False
        adopt_ws = False
        with self.lock:
            self.queue_cache = (time.monotonic(), pending, running)
            self.monitor_errors = 0
            self.last_monitor_error = None
            for lid in check_ids:
                state = self.jobs.get(lid)
                if not state:
                    continue
                pid = state["promptId"]
                live = self.live_progress.setdefault(lid, {})
                if pid in running_pids:
                    if state.get("status") != "running":
                        state["status"] = "running"
                        changed = True
                    if not state.get("startedAt"):
                        state["startedAt"] = time.time()
                        changed = True
                    live.pop("ahead", None)
                    if not live.get("stage"):
                        live["stage"] = "原站正在生成视频"
                    # If this running local job was submitted by a previous client_id, adopt it so WS receives live step progress!
                    job_cid = running_cids.get(pid)
                    if job_cid and job_cid != self.client_id and re.fullmatch(r"[A-Za-z0-9_-]{8,64}", job_cid):
                        self.client_id = job_cid
                        self._ws_current_prompt_id = pid
                        self.save_settings()
                        adopt_ws = True
                elif pid in pending_pos:
                    if state.get("status") != "queued":
                        state["status"] = "queued"
                        changed = True
                    live["ahead"] = pending_pos[pid]
                    live["stage"] = f"排队第 {pending_pos[pid] + 1} 名"
                else:
                    need_history.append((lid, pid))
            if changed:
                self.save_jobs()
        if adopt_ws:
            self.ws.trigger_reconnect()

        # Only fetch /api/history/{pid} for jobs NOT currently in queue/running
        for lid, pid in need_history:
            try:
                record = self.upstream_json(auth, f"history/{pid}").get(pid)
            except AppError:
                continue
            with self.lock:
                state = self.jobs.get(lid)
                if not state or state.get("status") not in ACTIVE_STATUSES:
                    continue
                if record is not None:
                    h_start, h_end = self._extract_history_times(record)
                    if h_start and not state.get("startedAt"):
                        state["startedAt"] = h_start
                    status_kind, file_info, msg = self._inspect_history_record(record)
                    if status_kind == "complete" and file_info:
                        if h_end:
                            state["finished"] = h_end
                        self._start_archive(lid, auth, file_info)
                    else:
                        state["status"] = status_kind
                        state["message"] = msg
                        state["finished"] = h_end or time.time()
                        self.live_progress.pop(lid, None)
                        self.save_jobs()
                else:
                    if time.time() - state["submitted"] > 65:
                        state["status"] = "unknown"
                        state["message"] = "原站队列和历史中未查到此任务（可能已重启清理）。"
                        self.live_progress.pop(lid, None)
                        self.save_jobs()
        return True

    def _monitor_loop(self):
        while not self._stop.is_set():
            self._wake_monitor.clear()
            try:
                had_active = self._poll_once()
                delay = 3.0 if had_active else 6.0
            except AppError as exc:
                with self.lock:
                    if exc.status == 401:
                        self.auth = None
                        self.connected = False
                        for st in self.jobs.values():
                            if st.get("status") in ACTIVE_STATUSES:
                                st["status"] = "auth"
                        self.save_jobs()
                        self.last_monitor_error = "登录已失效，请重新连接原站。"
                        delay = 8.0
                    else:
                        self.monitor_errors += 1
                        self.last_monitor_error = str(exc)
                        if self.monitor_errors >= 5:
                            for st in self.jobs.values():
                                if st.get("status") in ACTIVE_STATUSES:
                                    st["status"] = "paused"
                                    st["message"] = "原站连续多次未响应，已暂停自动查询。"
                            self.save_jobs()
                            self.monitor_errors = 0
                            delay = 10.0
                        else:
                            delay = min(15.0, 3.0 * (2 ** (self.monitor_errors - 1)))
            except Exception:
                delay = 5.0
            self._wake_monitor.wait(timeout=delay)

    def check_job(self, local_id):
        """Local API compatibility endpoint: returns latest state immediately,
        and triggers an on-demand upstream check if needed."""
        with self.lock:
            state = self.jobs.get(local_id)
            if state is None:
                raise AppError("找不到本机记录的任务。", 404)
            status = state.get("status", "unchecked")
            if self.video_path(local_id).is_file():
                if status != "complete":
                    state["status"] = "complete"
                    self.save_jobs()
                return self._format_job_view(local_id, state)
            if status in ("complete", "failed", "cancelled"):
                return self._format_job_view(local_id, state)
            if local_id in self.saving:
                return self._format_job_view(local_id, state)
            # If monitor hasn't refreshed queue recently, poke it synchronously for CLI callers
            cache_fresh = self.queue_cache and (time.monotonic() - self.queue_cache[0] < 2.5)
        if not cache_fresh and self.connected and self.base_url and status in ACTIVE_STATUSES:
            try:
                self._poll_once()
            except AppError:
                pass
        with self.lock:
            state = self.jobs.get(local_id)
            if state is None:
                raise AppError("找不到本机记录的任务。", 404)
            return self._format_job_view(local_id, state)

    def retry_job(self, local_id):
        self.credentials()
        with self.lock:
            state = self.jobs.get(local_id)
            if state is None:
                raise AppError("找不到本机记录的任务。", 404)
            if self.video_path(local_id).is_file():
                state["status"] = "complete"
                self.save_jobs()
                return self._format_job_view(local_id, state)
            self.save_errors.pop(local_id, None)
            state["status"] = "submitted"
            state.pop("message", None)
            self.live_progress[local_id] = {"stage": "正在重新查询原站"}
            self.monitor_errors = 0
            self.last_monitor_error = None
            self.save_jobs()
            view = self._format_job_view(local_id, state)
        self._wake_monitor.set()
        return view

    def cancel_job(self, local_id):
        auth = self.credentials()
        with self.lock:
            state = self.jobs.get(local_id)
            if state is None:
                raise AppError("找不到本机记录的任务。", 404)
            pid = state["promptId"]
            cur_status = state.get("status")
        if cur_status in ("complete", "failed", "cancelled"):
            with self.lock:
                return self._format_job_view(local_id, self.jobs[local_id])

        # Check live queue to see if queued or currently running
        queue_data = self.upstream_json(auth, "queue")
        running_pids = {row[1] for row in queue_data.get("queue_running", [])}
        pending_pids = {row[1] for row in queue_data.get("queue_pending", [])}

        if pid in pending_pids:
            self.upstream_json(auth, "queue", {"delete": [pid]}, method="POST")
        elif pid in running_pids:
            self.upstream_json(auth, "interrupt", {}, method="POST")

        with self.lock:
            state = self.jobs.get(local_id)
            if state:
                state["status"] = "cancelled"
                state["message"] = "已手动取消任务。"
                state["finished"] = time.time()
                self.live_progress.pop(local_id, None)
                self.save_jobs()
                return self._format_job_view(local_id, state)
        raise AppError("找不到本机记录的任务。", 404)

    def delete_job(self, local_id, delete_file=False):
        with self.lock:
            state = self.jobs.get(local_id)
            if state is None:
                raise AppError("找不到本机记录的任务。", 404)
            if local_id in self.saving:
                raise AppError("该视频正在保存中，请稍后再删除。", 409)
            path = self.video_path(local_id)
            thumbs = list(state.get("thumbs") or [])
            del self.jobs[local_id]
            self.live_progress.pop(local_id, None)
            self.save_errors.pop(local_id, None)
            self.save_jobs()
        if delete_file:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        for tname in thumbs:
            try:
                (self.thumbs_dir / tname).unlink(missing_ok=True)
            except OSError:
                pass
        return {"deleted": local_id}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def headers_for(self, content_type):
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' blob: data:; object-src 'none'; "
            "base-uri 'none'; frame-ancestors 'none'; form-action 'self'",
        )

    def respond(self, status, data, content_type):
        self.send_response(status)
        self.headers_for(content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def json_response(self, status, value):
        self.respond(status, json.dumps(value, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def read_json(self, allow_empty=False):
        try:
            size = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            raise AppError("请求长度无效。") from None
        if size == 0 and allow_empty:
            return {}
        if self.headers.get_content_type() != "application/json":
            raise AppError("接口需要 application/json 请求。", 415)
        if not 0 < size <= MAX_BODY:
            raise AppError("请求为空或图片总大小超过限制。", 413)
        try:
            payload = json.loads(self.rfile.read(size))
        except (ValueError, UnicodeDecodeError):
            raise AppError("请求内容不是有效的 JSON。") from None
        if not isinstance(payload, dict):
            raise AppError("请求内容须为 JSON 对象。")
        return payload

    def video(self, app, job_id, download):
        with app.lock:
            if job_id not in app.jobs:
                raise AppError("找不到本机记录的任务。", 404)
        path = app.video_path(job_id)
        try:
            media = path.open("rb")
        except FileNotFoundError:
            raise AppError("视频还没有保存到本机。", 404) from None
        with media:
            total = os.fstat(media.fileno()).st_size
            start, end = 0, total - 1
            value = self.headers.get("Range", "")
            match = re.fullmatch(r"bytes=(\d{0,19})-(\d{0,19})", value)
            ranged = match and any(match.groups())
            if ranged:
                lower, upper = match.groups()
                if lower:
                    start = int(lower)
                    if upper:
                        end = min(end, int(upper))
                else:
                    start = max(0, total - int(upper))
                if start > end:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{total}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
            self.send_response(206 if ranged else 200)
            self.headers_for("video/mp4")
            remaining = max(0, end - start + 1)
            self.send_header("Content-Length", str(remaining))
            self.send_header("Accept-Ranges", "bytes")
            if ranged:
                self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
            disposition = "attachment" if download else "inline"
            ascii_name = f"MiniMax-H3-{job_id[:8]}.mp4"
            utf8_name = urllib.parse.quote(path.name)
            self.send_header(
                "Content-Disposition",
                f'{disposition}; filename="{ascii_name}"; filename*=UTF-8\'\'{utf8_name}',
            )
            self.end_headers()
            try:
                media.seek(start)
                while remaining:
                    data = media.read(min(remaining, 128 * 1024))
                    if not data:
                        break
                    self.wfile.write(data)
                    remaining -= len(data)
            except OSError:
                self.close_connection = True

    def dispatch(self, method):
        try:
            port = self.server.server_port
            host = self.headers.get("Host")
            if host not in (f"127.0.0.1:{port}", f"localhost:{port}"):
                raise AppError("请从本机打开此工具。", 403)
            origin = self.headers.get("Origin")
            if origin and origin != f"http://{host}":
                raise AppError("请从工具页面发起操作。", 403)
            url = urllib.parse.urlsplit(self.path)
            path = url.path
            qs = urllib.parse.parse_qs(url.query)
            app = self.server.app

            if method == "POST":
                if path == "/api/login":
                    self.json_response(200, app.login(self.read_json()))
                    return
                if path == "/api/logout":
                    self.read_json(allow_empty=True)
                    self.json_response(200, app.logout())
                    return
                if path == "/api/settings":
                    self.json_response(200, app.update_settings(self.read_json()))
                    return
                if path == "/api/jobs":
                    self.json_response(202, app.submit(self.read_json()))
                    return
                match = re.fullmatch(r"/api/jobs/([0-9a-f]{32})/(cancel|retry)", path)
                if match:
                    job_id, action = match.groups()
                    self.read_json(allow_empty=True)
                    if action == "cancel":
                        self.json_response(200, app.cancel_job(job_id))
                    else:
                        self.json_response(200, app.retry_job(job_id))
                    return
                raise AppError("找不到这个接口。", 404)

            if method == "DELETE":
                match = re.fullmatch(r"/api/jobs/([0-9a-f]{32})", path)
                if not match:
                    raise AppError("找不到这个接口。", 404)
                del_file = qs.get("deleteFile") == ["1"]
                self.json_response(200, app.delete_job(match.group(1), delete_file=del_file))
                return

            # GET
            if path in ASSETS:
                name, content_type = ASSETS[path]
                self.respond(200, (ROOT / name).read_bytes(), content_type)
                return
            if path == "/api/config":
                self.json_response(200, app.config())
                return
            if path == "/api/jobs":
                self.json_response(200, app.history())
                return
            if path == "/api/server-status":
                self.json_response(200, app.server_status())
                return
            thumb_match = re.fullmatch(r"/api/thumbs/([0-9a-f]{32}_\d+\.jpg)", path)
            if thumb_match:
                tpath = app.thumbs_dir / thumb_match.group(1)
                if not tpath.is_file():
                    raise AppError("找不到缩略图。", 404)
                self.respond(200, tpath.read_bytes(), "image/jpeg")
                return
            match = re.fullmatch(r"/api/jobs/([0-9a-f]{32})(/video)?", path)
            if not match:
                raise AppError("找不到此页面。", 404)
            job_id, video = match.groups()
            if video:
                self.video(app, job_id, qs.get("download") == ["1"])
                return
            result = app.check_job(job_id)
            self.json_response(200, result)
        except AppError as exc:
            self.json_response(exc.status, {"error": str(exc)})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except OSError:
            self.json_response(500, {"error": "本机读写失败，请重启工具后重试。"})

    def do_GET(self):
        self.dispatch("GET")

    def do_POST(self):
        self.dispatch("POST")

    def do_DELETE(self):
        self.dispatch("DELETE")
