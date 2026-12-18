"""
AI Gesture Studio - Windows Audio Bridge
Connects the Gesture Studio web app to Windows System Master Audio using Pycaw.
"""

import ctypes
import json
import sys
import webbrowser
from http.server import HTTPServer, SimpleHTTPRequestHandler
from pathlib import Path
from urllib.parse import parse_qs, urlparse

try:
    from pycaw.pycaw import AudioUtilities
except ImportError:
    print("Pycaw not found. Installing pycaw...")
    import subprocess
    subprocess.check_call([sys.executable, "-m", "pip", "install", "pycaw", "comtypes"])
    from pycaw.pycaw import AudioUtilities

PORT = 5005
BASE_DIR = Path(__file__).resolve().parent


def init_audio_device():
    """Initialize and return the default Windows speaker device and endpoint volume."""
    device = AudioUtilities.GetSpeakers()
    return device, device.EndpointVolume


device, volume_control = init_audio_device()


class ReuseHTTPServer(HTTPServer):
    allow_reuse_address = True


class VolumeBridgeHandler(SimpleHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(BASE_DIR), **kwargs)

    def end_headers(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.send_header("Access-Control-Allow-Private-Network", "true")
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
                volume_control.SetMasterVolumeLevelScalar(scalar, None)
                self._send_json({"status": "ok", "volume": round(scalar * 100)})
            except Exception as exc:
                self._send_json({"status": "error", "message": str(exc)}, 500)
            return

        if parsed.path == "/api/mute":
            try:
                if "state" in params:
                    new_mute = 1 if params["state"][0] in ("1", "true", "True") else 0
                else:
                    current_mute = volume_control.GetMute()
                    new_mute = 0 if current_mute else 1
                volume_control.SetMute(new_mute, None)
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
                current_vol = round(volume_control.GetMasterVolumeLevelScalar() * 100)
                is_muted = bool(volume_control.GetMute())
                self._send_json({
                    "status": "ok",
                    "volume": current_vol,
                    "muted": is_muted,
                    "device": device.FriendlyName,
                })
            except Exception as exc:
                self._send_json({"status": "error", "message": str(exc)}, 500)
            return

        super().do_GET()

    def _send_json(self, data, code=200):
        payload = json.dumps(data).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format, *args):
        pass


def main():
    no_browser = "--no-browser" in sys.argv
    httpd = ReuseHTTPServer(("127.0.0.1", PORT), VolumeBridgeHandler)
    url = f"http://127.0.0.1:{PORT}/index.html"
    print("=" * 60)
    print("  AI GESTURE STUDIO - WINDOWS AUDIO BRIDGE")
    print(f"  Connected Audio Device: {device.FriendlyName}")
    print(f"  Live Server: {url}")
    print("  Use Hand Gestures to control your Laptop's Master Volume!")
    print("  Press Ctrl+C in this terminal to stop.")
    print("=" * 60)

    if not no_browser:
        webbrowser.open(url)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping audio bridge...")
        httpd.server_close()


if __name__ == "__main__":
    main()
