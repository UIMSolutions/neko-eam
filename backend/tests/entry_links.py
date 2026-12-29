"""Integration test for the fixed cockpit shortcuts. Uses disposable local data."""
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
targets = {"services": "/web/sets/ServiceProductGroups", "itil": "/web/sets/ITProcesses",
           "iso27001": "/web/iso27001"}


def request(path, cookie="", payload=None, *, method="POST", extra=None):
    client = HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        headers = {"Cookie": cookie} if cookie else {}
        headers.update(extra or {})
        if payload is None:
            client.request("GET", path, headers=headers)
        else:
            headers["Content-Type"] = "application/json"
            client.request(method, path, json.dumps(payload), headers)
        res = client.getresponse()
        return res.status, res.headers, res.read()
    finally:
        client.close()


def check_iso_controls(cookie):
    page = targets["iso27001"]
    status, headers, html = request(page, cookie, extra={"X-CSRF-Token": "Fetch"})
    assert status == 200 and b"No ISO 27001 controls" in html
    csrf = headers["X-CSRF-Token"]
    assert csrf

    def write(path, data, tenant="default", method="POST"):
        status, _, response = request(path, cookie, data, method=method,
                               extra={"X-CSRF-Token": csrf, "X-EAM-Tenant": tenant})
        assert status in (200, 201, 204), (path, status)
        return response

    write("/api/v1/tenants", {"id": "second", "name": "Second"})
    controls = "/odata/v4/eam/SecurityControls"
    write(controls, {"name": "Local safeguard", "framework": "ISO27001"})
    write(controls, {"name": "ISO 27001 lookalike", "framework": "BSIGrundschutz"})
    write(controls, {"name": "Other safeguard", "framework": "ISO27001"}, tenant="second")

    status, _, html = request(page + "?framework=BSIGrundschutz", cookie)
    assert status == 200 and b"Local safeguard" in html
    assert b"lookalike" not in html and b"Other safeguard" not in html
    assert b"/api/v1/transfer/SecurityControls" not in html and controls.encode() not in html
    status, _, html = request(page, cookie, extra={"X-EAM-Tenant": "second"})
    assert status == 200 and b"Other safeguard" in html and b"Local safeguard" not in html
    status, _, html = request("/web/sets/SecurityControls", cookie)
    assert status == 200 and b"Local safeguard" in html and b"lookalike" in html
    assert b"Other safeguard" not in html and b"/web/iso27001" in html
    assert b"/api/v1/transfer/SecurityControls" in html

    def user_session(name, roles):
        write("/odata/v4/eam/Users", {"name": name, "userName": name, "roleIds": roles})
        secret = secrets.token_urlsafe(32)
        write(f"/api/v1/users/{name}/password", {"password": secret, "mustChange": False}, method="PUT")
        status, headers, _ = request("/auth/login", payload={"userName": name, "password": secret})
        assert status == 200
        return headers["Set-Cookie"].split(";", 1)[0]

    permission = json.loads(write("/odata/v4/eam/Permissions", {
        "name": "Read controls", "entitySet": "SecurityControls", "canRead": True}))
    role = json.loads(write("/odata/v4/eam/Roles", {
        "name": "Control reviewer", "roleKey": "REVIEW", "permissionIds": [permission["id"]]}))
    reader = user_session("reviewer", [role["id"]])
    # A local user cannot switch tenant by setting the header.
    status, _, html = request(page, reader, extra={"X-EAM-Tenant": "second"})
    assert status == 200 and b"Local safeguard" in html
    assert b"Other safeguard" not in html and b"lookalike" not in html

    restricted = user_session("restricted", [])
    for tenant in ("default", "second"):
        status, _, html = request(page, restricted, extra={"X-EAM-Tenant": tenant})
        assert status == 403 and b"Local safeguard" not in html and b"Other safeguard" not in html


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
        for slug, dest in targets.items():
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
        for entity in ("ServiceProductGroups", "ITProcesses"):
            status, _, html = request("/web/sets/" + entity, cookie)
            assert status == 200 and ("/odata/v4/eam/" + entity).encode() in html
        check_iso_controls(cookie)
        print("Cockpit shortcuts, ISO filter, tenant isolation and access checks passed")
    finally:
        proc.terminate()
        proc.wait(timeout=10)
