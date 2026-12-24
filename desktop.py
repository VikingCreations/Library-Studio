#!/usr/bin/env python3
"""Library Studio as a desktop app: runs the server in the background and shows
it in its own window (no Terminal, no browser). This is the entry point the Mac
.app is built from; see .github/workflows/build-mac.yml.

    python desktop.py              # run the desktop version from source
    python desktop.py --selftest   # start the server, check it answers, exit
"""
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import urllib.request

from werkzeug.serving import make_server

import library_studio


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def start_server():
    port = free_port()
    server = make_server("127.0.0.1", port, library_studio.app, threaded=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{port}/"


class Api:
    """Native helpers the page can call as window.pywebview.api.*"""

    def __init__(self):
        self.window = None

    def choose_export_path(self, current=""):
        import webview
        folder = os.path.dirname(current) if current else os.path.expanduser("~/Documents")
        name = os.path.basename(current) if current else "Viking Creations.clb"
        result = self.window.create_file_dialog(webview.FileDialog.SAVE, directory=folder, save_filename=name,
                                                file_types=("LightBurn library (*.clb)",))
        if not result:
            return ""
        path = result if isinstance(result, str) else result[0]
        return path if path.lower().endswith(".clb") else path + ".clb"

    def reveal(self, path):
        if sys.platform == "darwin":
            subprocess.run(["open", "-R", path], check=False)
        elif os.name == "nt":
            subprocess.run(["explorer", "/select,", path], check=False)


def selftest():
    server, url = start_server()
    state = json.load(urllib.request.urlopen(url + "api/state"))
    assert "library" in state, state
    page = urllib.request.urlopen(url).read()
    assert b"Library Studio" in page
    out = os.path.join(tempfile.mkdtemp(), "selftest.clb")
    req = urllib.request.Request(url + "api/export-settings", json.dumps({"path": out, "auto": True}).encode(),
                                 {"Content-Type": "application/json"})
    urllib.request.urlopen(req)
    urllib.request.urlopen(urllib.request.Request(url + "api/export-now", b"{}", {"Content-Type": "application/json"}))
    assert open(out, "rb").read().startswith(b"<?xml"), "export failed"
    print("selftest ok:", library_studio.DB_PATH)
    server.shutdown()


def main():
    if "--selftest" in sys.argv:
        selftest()
        return
    import webview
    webview.settings["ALLOW_DOWNLOADS"] = True
    server, url = start_server()
    api = Api()
    api.window = webview.create_window("Library Studio", url, js_api=api, width=1400, height=900,
                                       min_size=(900, 600), background_color="#121418")
    webview.start()
    server.shutdown()


if __name__ == "__main__":
    main()
