"""
AI Gesture Studio - Windows Audio Bridge
Connects the Gesture Studio web app (local or LAN devices) to Windows System Master Audio using Pycaw.
"""

import ctypes
import json
import queue
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import webbrowser
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

try:
    import comtypes
    from pycaw.pycaw import AudioUtilities
except ImportError:
    print("Pycaw not found. Installing pycaw...")
    subprocess.check_call([sys.executable, "-m", "pip", "install", "pycaw", "comtypes"])
    import comtypes
    from pycaw.pycaw import AudioUtilities

HTTP_PORT = 5005
HTTPS_PORT = 5443
BASE_DIR = Path(__file__).resolve().parent
CERT_DIR = BASE_DIR / ".bridge_certs"


class AudioWorker:
    """Runs all Pycaw COM calls on a single dedicated STA thread."""

    def __init__(self):
        self._queue = queue.Queue()
        self._ready = threading.Event()
        self._init_error = None
        self.device_name = "Windows Audio"
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        self._ready.wait(timeout=10)
        if self._init_error is not None:
            raise self._init_error

    def _run(self):
        comtypes.CoInitialize()
        try:
            device = AudioUtilities.GetSpeakers()
            endpoint = device.EndpointVolume
            self.device_name = device.FriendlyName
            self._ready.set()

            while True:
                fn, done_event, box = self._queue.get()
                try:
                    box["value"] = fn(endpoint)
                except Exception as exc:
                    box["error"] = exc
                finally:
                    done_event.set()
        except Exception as exc:
            self._init_error = exc
            self._ready.set()
        finally:
            comtypes.CoUninitialize()

    def call(self, fn):
        done = threading.Event()
        box = {}
        self._queue.put((fn, done, box))
        done.wait(timeout=3.0)
        if "error" in box:
            raise box["error"]
        return box.get("value")


audio_worker = AudioWorker()


def get_lan_ip():
    """Return the primary LAN IPv4 address of this machine, or None."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("8.8.8.8", 80))
            ip = sock.getsockname()[0]
            if ip and not ip.startswith("127."):
                return ip
    except OSError:
        pass
    try:
        ip = socket.gethostbyname(socket.gethostname())
        if ip and not ip.startswith("127."):
            return ip
    except OSError:
        pass
    return None


def ensure_tls_cert(lan_ip):
    """Ensure a self-signed cert exists so LAN devices can use webcam over HTTPS."""
    cert_file = CERT_DIR / "cert.pem"
    key_file = CERT_DIR / "key.pem"
    if cert_file.is_file() and key_file.is_file():
        return cert_file, key_file

    openssl_candidates = [
        shutil.which("openssl"),
        r"C:\Program Files\Git\usr\bin\openssl.exe",
        r"C:\Program Files (x86)\Git\usr\bin\openssl.exe",
    ]
    openssl = next((p for p in openssl_candidates if p and Path(p).is_file()), None)
    if not openssl:
        return None, None

    CERT_DIR.mkdir(parents=True, exist_ok=True)
    san_entries = ["IP:127.0.0.1", "DNS:localhost"]
    if lan_ip:
        san_entries.append(f"IP:{lan_ip}")

    ext_file = CERT_DIR / "ext.cnf"
    ext_file.write_text(
        "[req]\n"
        "distinguished_name = dn\n"
        "x509_extensions = v3_req\n"
        "prompt = no\n"
        "[dn]\n"
        "CN = GestureStudio\n"
        "[v3_req]\n"
        f"subjectAltName = {','.join(san_entries)}\n",
        encoding="utf-8",
    )
    try:
        subprocess.run(
            [
                openssl,
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-keyout",
                str(key_file),
                "-out",
                str(cert_file),
                "-days",
                "365",
                "-nodes",
                "-config",
                str(ext_file),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return cert_file, key_file
    except Exception:
        return None, None


class ReuseThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def handle_error(self, request, client_address):
        _, exc, _ = sys.exc_info()
        if isinstance(exc, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError)):
            return
        super().handle_error(request, client_address)


class VolumeBridgeHandler(SimpleHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(BASE_DIR), **kwargs)

    def setup(self):
        super().setup()
        self.connection.settimeout(5.0)

    def end_headers(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.send_header("Access-Control-Allow-Private-Network", "true")
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        parsed = urlparse(self.path)
        params = parse_qs(parsed.query)

        if parsed.path == "/favicon.ico":
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        if parsed.path == "/api/volume":
            try:
                level = float(params.get("level", [50])[0])
                scalar = max(0.0, min(1.0, level / 100.0))
                audio_worker.call(lambda ep: ep.SetMasterVolumeLevelScalar(scalar, None))
                self._send_json({"status": "ok", "volume": round(scalar * 100)})
            except Exception as exc:
                self._send_json({"status": "error", "message": str(exc)}, 500)
            return

        if parsed.path == "/api/mute":
            try:
                if "state" in params:
                    new_mute = 1 if params["state"][0] in ("1", "true", "True") else 0
                    audio_worker.call(lambda ep: ep.SetMute(new_mute, None))
                else:
                    def toggle(ep):
                        cur = ep.GetMute()
                        nxt = 0 if cur else 1
                        ep.SetMute(nxt, None)
                        return nxt
                    new_mute = audio_worker.call(toggle)
                self._send_json({"status": "ok", "muted": bool(new_mute)})
            except Exception as exc:
                self._send_json({"status": "error", "message": str(exc)}, 500)
            return

        if parsed.path == "/api/playpause":
            try:
                VK_MEDIA_PLAY_PAUSE = 0xB3
                KEYEVENTF_KEYUP = 0x0002
                user32 = ctypes.windll.user32
                user32.keybd_event(VK_MEDIA_PLAY_PAUSE, 0, 0, 0)
                user32.keybd_event(VK_MEDIA_PLAY_PAUSE, 0, KEYEVENTF_KEYUP, 0)
                self._send_json({"status": "ok", "action": "play_pause"})
            except Exception as exc:
                self._send_json({"status": "error", "message": str(exc)}, 500)
            return

        if parsed.path == "/api/status":
            try:
                def read_state(ep):
                    return (
                        round(ep.GetMasterVolumeLevelScalar() * 100),
                        bool(ep.GetMute()),
                    )
                current_vol, is_muted = audio_worker.call(read_state)
                self._send_json({
                    "status": "ok",
                    "volume": current_vol,
                    "muted": is_muted,
                    "device": audio_worker.device_name,
                })
            except Exception as exc:
                self._send_json({"status": "error", "message": str(exc)}, 500)
            return

        super().do_GET()

    def _send_json(self, data, code=200):
        payload = json.dumps(data).encode("utf-8")
        try:
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def log_message(self, format, *args):
        pass


def main():
    no_browser = "--no-browser" in sys.argv
    lan_ip = get_lan_ip()

    http_server = ReuseThreadingHTTPServer(("0.0.0.0", HTTP_PORT), VolumeBridgeHandler)
    https_server = None
    cert_file, key_file = ensure_tls_cert(lan_ip)
    if cert_file and key_file:
        try:
            https_server = ReuseThreadingHTTPServer(("0.0.0.0", HTTPS_PORT), VolumeBridgeHandler)
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(certfile=str(cert_file), keyfile=str(key_file))
            https_server.socket = ctx.wrap_socket(https_server.socket, server_side=True)
            threading.Thread(target=https_server.serve_forever, daemon=True).start()
        except Exception as exc:
            print(f"HTTPS setup skipped: {exc}")
            https_server = None

    local_url = f"http://127.0.0.1:{HTTP_PORT}/index.html"
    print("=" * 64)
    print("  AI GESTURE STUDIO - WINDOWS AUDIO BRIDGE")
    print(f"  Connected Audio Device: {audio_worker.device_name}")
    print(f"  This Laptop : {local_url}")
    if lan_ip:
        if https_server:
            print(f"  Other Device (Camera + Gestures): https://{lan_ip}:{HTTPS_PORT}/index.html")
        print(f"  Other Device (Touch Controls)   : http://{lan_ip}:{HTTP_PORT}/index.html")
    print("  Press Ctrl+C in this terminal to stop.")
    print("=" * 64)

    if not no_browser:
        webbrowser.open(local_url)
    try:
        http_server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping audio bridge...")
        http_server.server_close()
        if https_server:
            https_server.server_close()


if __name__ == "__main__":
    main()
