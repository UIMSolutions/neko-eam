"""Integration test for the two fixed cockpit shortcuts. Uses disposable local data."""
from http.client import HTTPConnection
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
import json
import os
import re
import secrets
import socket
import subprocess
import tempfile
import time

root = Path(__file__).resolve().parents[2]
routes = json.loads((root / "approuter/xs-app.json").read_text())["routes"]
targets = {"services": "ServiceProductGroups", "itil": "ITProcesses"}


def request(path, cookie="", payload=None):
    client = HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        headers = {"Cookie": cookie} if cookie else {}
        if payload is None:
            client.request("GET", path, headers=headers)
        else:
            headers["Content-Type"] = "application/json"
            client.request("POST", path, json.dumps(payload), headers)
        res = client.getresponse()
        return res.status, res.headers, res.read()
    finally:
        client.close()


with socket.socket() as sock:
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]

with tempfile.TemporaryDirectory() as work:
    password = secrets.token_urlsafe(32)
    env = dict(PATH=os.environ["PATH"], EAM_AUTH_MODE="local", EAM_PORT=str(port),
               EAM_BIND_ADDRESS="127.0.0.1", EAM_ADMIN_PASSWORD=password,
               EAM_SEED_ON_EMPTY="false")
    proc = subprocess.Popen([root / "backend/build/eam-headless", "serve"],
                            cwd=work, env=env, stdout=subprocess.DEVNULL)
    try:
        for _ in range(150):
            if proc.poll() is not None:
                raise RuntimeError("Server exited during startup")
            try:
                if request("/health")[0] == 200:
                    break
            except ConnectionRefusedError:
                pass
            time.sleep(.1)
        else:
            raise TimeoutError("Server not ready")
        for slug, entity in targets.items():
            dest = "/web/sets/" + entity
            for suffix in ("", "/"):
                path = "/apps/" + slug + suffix
                route = next(r for r in routes if re.search(r["source"], path))
                assert route["authenticationType"] == "xsuaa" and route["scope"] == "$XSAPPNAME.Display"
                assert route["httpMethods"] == ["GET"] and route["csrfProtection"]
                assert route["target"] == "/apps/$1" and route["destination"] == "eam-backend"
                status, headers, _ = request(path + "?returnTo=/other")
                assert status == 302 and headers["Location"] == dest
            status, headers, _ = request(dest)
            login = urlsplit(headers["Location"])
            assert status == 302 and login.path == "/login.html"
            assert parse_qs(login.query)["returnTo"] == [dest]
        status, headers, _ = request("/auth/login", payload={"userName": "admin", "password": password})
        assert status == 200
        cookie = headers["Set-Cookie"].split(";", 1)[0]
        for entity in targets.values():
            status, _, html = request("/web/sets/" + entity, cookie)
            assert status == 200 and ("/odata/v4/eam/" + entity).encode() in html
        print("Service and process links, login and authenticated cockpit pages passed")
    finally:
        proc.terminate()
        proc.wait(timeout=10)
