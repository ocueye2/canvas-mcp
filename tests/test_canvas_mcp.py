"""Canvas MCP tests — whiteboard, MCP tools, Bearer keys, OAuth (Gemini)."""
import base64
import hashlib
import json
import os
import pathlib
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

TMP = tempfile.mkdtemp()
os.environ["CANVAS_DATA_DIR"] = TMP
os.environ["SEED_DEMO"] = "0"

import core  # noqa: E402
import app as appmod  # noqa: E402

core.init_db()


@pytest.fixture()
def client():
    appmod.app.config["TESTING"] = True
    return appmod.app.test_client()


def _user(email="a@example.com"):
    uid = core.create_user(email, "password123")
    assert uid
    return uid


def _key(uid, hours=2):
    return core.mint_api_key(uid, hours)["key"]


def _mcp(client, key, method, params=None, mid=1):
    body = {"jsonrpc": "2.0", "id": mid, "method": method, "params": params or {}}
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    return client.post("/mcp", json=body, headers=headers)


def _pkce_challenge(verifier):
    return base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()


# ---------------------------------------------------------------- board

def test_register_login_and_board(client):
    r = client.post("/api/register", json={"email": "u1@example.com", "password": "secret1"})
    assert r.status_code == 200
    r = client.get("/api/board")
    assert r.status_code == 200
    assert r.json["board"]["width"] == 2000
    r = client.post("/api/board/objects", json={"kind": "text", "data": {"x": 100, "y": 100, "text": "hello"}})
    assert r.status_code == 200
    oid = r.json["object_id"]
    r = client.get("/api/board")
    assert len(r.json["objects"]) == 1
    r = client.delete(f"/api/board/objects/{oid}")
    assert r.status_code == 200


def test_stroke_validation_rejects_off_board():
    uid = _user("u2@example.com")
    with pytest.raises(ValueError):
        core.add_object(uid, "stroke", {"points": [[0, 0], [9999, 0]]})
    with pytest.raises(ValueError):
        core.add_object(uid, "text", {"x": 0, "y": 0, "text": ""})


def test_user_can_remove_comment():
    uid = _user("u3@example.com")
    cid = core.add_comment(uid, 10, 20, "nice", author="ai")
    assert core.list_comments(uid)
    assert core.delete_comment(uid, cid)
    assert core.list_comments(uid) == []


# ---------------------------------------------------------------- MCP Bearer

def test_mcp_get_add_reset(client):
    uid = _user("u4@example.com")
    key = _key(uid)
    core.add_object(uid, "text", {"x": 50, "y": 60, "text": "2x=10"})
    r = _mcp(client, key, "tools/call",
             {"name": "canvas_get_whiteboard", "arguments": {}})
    assert r.status_code == 200
    assert "2x=10" in r.json["result"]["content"][0]["text"]
    r = _mcp(client, key, "tools/call",
             {"name": "canvas_add_comment", "arguments": {"x": 50, "y": 60, "text": "x is 5"}})
    assert r.status_code == 200
    assert not r.json["result"].get("isError")
    cid = r.json["result"]["structuredContent"]["comment_id"]
    assert core.list_comments(uid)
    # reset needs confirm=true
    r = _mcp(client, key, "tools/call",
             {"name": "canvas_reset_whiteboard", "arguments": {"confirm": False}})
    assert r.json["result"]["isError"]
    r = _mcp(client, key, "tools/call",
             {"name": "canvas_reset_whiteboard", "arguments": {"confirm": True}})
    assert not r.json["result"].get("isError")
    assert core.list_objects(uid) == [] and core.list_comments(uid) == []
    # removing a gone comment fails cleanly
    r = _mcp(client, key, "tools/call",
             {"name": "canvas_remove_comment", "arguments": {"comment_id": cid}})
    assert r.json["result"]["isError"]


def test_mcp_key_scoped_per_user_and_revoked_fails(client):
    uid_a, uid_b = _user("u5@example.com"), _user("u6@example.com")
    key_a = _key(uid_a)
    core.add_object(uid_b, "text", {"x": 10, "y": 10, "text": "not yours"})
    r = _mcp(client, key_a, "tools/call",
             {"name": "canvas_get_whiteboard", "arguments": {}})
    assert "not yours" not in r.json["result"]["content"][0]["text"]
    # revoke the key -> 401
    keys = core.list_api_keys(uid_a)
    assert core.revoke_api_key(uid_a, keys[0]["id"])
    r = _mcp(client, key_a, "tools/call",
             {"name": "canvas_get_whiteboard", "arguments": {}})
    assert r.status_code == 401


def test_mcp_tools_list_and_prompts(client):
    uid = _user("u7@example.com")
    key = _key(uid)
    r = _mcp(client, key, "tools/list")
    names = [t["name"] for t in r.json["result"]["tools"]]
    assert names == ["canvas_get_whiteboard", "canvas_add_comment",
                     "canvas_remove_comment", "canvas_reset_whiteboard"]
    r = _mcp(client, key, "prompts/list")
    assert [p["name"] for p in r.json["result"]["prompts"]] == [
        "review-whiteboard", "summarise-whiteboard"]
    r = _mcp(client, None, "tools/list")
    assert r.status_code == 401
    assert "WWW-Authenticate" in r.headers


def test_mcp_svg_snapshot(client):
    uid = _user("u8@example.com")
    key = _key(uid)
    core.add_object(uid, "text", {"x": 10, "y": 20, "text": "svg me"})
    r = _mcp(client, key, "tools/call",
             {"name": "canvas_get_whiteboard", "arguments": {}})
    svg = r.json["result"]["structuredContent"]["svg"]
    assert svg.startswith("<svg") and "svg me" in svg


# ---------------------------------------------------------------- OAuth (Gemini web app)

def _dcr(client, name="Gemini"):
    r = client.post("/oauth/register", json={
        "redirect_uris": ["https://gemini.google.com/oauth/callback"],
        "client_name": name, "token_endpoint_auth_method": "none"})
    assert r.status_code == 201, r.json
    return r.json["client_id"]


def _oauth_flow(client, email="oauth@example.com"):
    """DCR -> login -> authorize -> code -> token. Returns (client_id, tokens)."""
    client_id = _dcr(client)
    client.post("/api/register", json={"email": email, "password": "secret1"})
    verifier = "verifier-" + "x" * 40
    challenge = _pkce_challenge(verifier)
    q = (f"/oauth/authorize?response_type=code&client_id={client_id}"
         f"&redirect_uri=https://gemini.google.com/oauth/callback"
         f"&code_challenge={challenge}&code_challenge_method=S256&state=s1")
    r = client.get(q)
    assert r.status_code == 200 and "Connect" in r.get_data(as_text=True)
    r = client.post("/oauth/authorize", data={
        "client_id": client_id,
        "redirect_uri": "https://gemini.google.com/oauth/callback",
        "state": "s1", "scope": "read comment reset",
        "code_challenge": challenge, "code_challenge_method": "S256",
        "action": "approve"})
    assert r.status_code == 302, r.get_data(as_text=True)
    loc = r.headers["Location"]
    assert "code=" in loc and "state=s1" in loc
    code = loc.split("code=")[1].split("&")[0]
    r = client.post("/oauth/token", data={
        "grant_type": "authorization_code", "code": code,
        "redirect_uri": "https://gemini.google.com/oauth/callback",
        "code_verifier": verifier, "client_id": client_id})
    assert r.status_code == 200, r.json
    assert r.json["access_token"].startswith("oauth_")
    assert r.json["refresh_token"].startswith("oauth_rt_")
    return client_id, r.json


def test_oauth_discovery(client):
    r = client.get("/.well-known/oauth-authorization-server")
    assert r.json["code_challenge_methods_supported"] == ["S256"]
    assert r.json["token_endpoint"].endswith("/oauth/token")
    r = client.get("/.well-known/oauth-protected-resource/mcp")
    assert r.json["resource"].endswith("/mcp")


def test_oauth_end_to_end_mcp_with_oauth_token(client):
    _client_id, tokens = _oauth_flow(client)
    uid = core.verify_user("oauth@example.com", "secret1")["id"]
    core.add_object(uid, "text", {"x": 10, "y": 10, "text": "oauth board"})
    r = _mcp(client, tokens["access_token"], "tools/call",
             {"name": "canvas_get_whiteboard", "arguments": {}})
    assert r.status_code == 200
    assert "oauth board" in r.json["result"]["content"][0]["text"]


def test_oauth_pkce_enforced_and_code_single_use(client):
    client_id = _dcr(client)
    client.post("/api/register", json={"email": "pkce@example.com", "password": "secret1"})
    verifier = "verifier-" + "y" * 40
    challenge = _pkce_challenge(verifier)
    q = (f"/oauth/authorize?response_type=code&client_id={client_id}"
         f"&redirect_uri=https://gemini.google.com/oauth/callback"
         f"&code_challenge={challenge}&code_challenge_method=S256")
    client.get(q)
    r = client.post("/oauth/authorize", data={
        "client_id": client_id,
        "redirect_uri": "https://gemini.google.com/oauth/callback",
        "scope": "read comment reset", "code_challenge": challenge,
        "code_challenge_method": "S256", "action": "approve"})
    code = r.headers["Location"].split("code=")[1].split("&")[0]
    # wrong verifier -> 400
    r = client.post("/oauth/token", data={
        "grant_type": "authorization_code", "code": code,
        "redirect_uri": "https://gemini.google.com/oauth/callback",
        "code_verifier": "wrong-verifier", "client_id": client_id})
    assert r.status_code == 400
    # right verifier works once, then the same code is spent
    r = client.post("/oauth/token", data={
        "grant_type": "authorization_code", "code": code,
        "redirect_uri": "https://gemini.google.com/oauth/callback",
        "code_verifier": verifier, "client_id": client_id})
    assert r.status_code == 200
    r = client.post("/oauth/token", data={
        "grant_type": "authorization_code", "code": code,
        "redirect_uri": "https://gemini.google.com/oauth/callback",
        "code_verifier": verifier, "client_id": client_id})
    assert r.status_code == 400


def test_oauth_refresh_rotation_and_revoke(client):
    client_id, tokens = _oauth_flow(client, email="refresh@example.com")
    r = client.post("/oauth/token", data={
        "grant_type": "refresh_token", "refresh_token": tokens["refresh_token"],
        "client_id": client_id})
    assert r.status_code == 200
    new_access = r.json["access_token"]
    # old refresh token is spent, old access token is revoked
    r = client.post("/oauth/token", data={
        "grant_type": "refresh_token", "refresh_token": tokens["refresh_token"],
        "client_id": client_id})
    assert r.status_code == 400
    r = _mcp(client, tokens["access_token"], "tools/call",
             {"name": "canvas_get_whiteboard", "arguments": {}})
    assert r.status_code == 401
    # new access token works, and revoking it kills it
    r = _mcp(client, new_access, "tools/call",
             {"name": "canvas_get_whiteboard", "arguments": {}})
    assert r.status_code == 200
    r = client.post("/oauth/revoke", data={"token": new_access})
    assert r.status_code == 200
    r = _mcp(client, new_access, "tools/call",
             {"name": "canvas_get_whiteboard", "arguments": {}})
    assert r.status_code == 401


def test_oauth_dcr_rejects_http_redirect(client):
    r = client.post("/oauth/register", json={
        "redirect_uris": ["http://evil.example.com/cb"], "client_name": "x"})
    assert r.status_code == 400


# ---------------------------------------------------------------- production hardening

def test_security_headers_present(client):
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json["version"] == "0.2.2"
    assert r.headers["X-Content-Type-Options"] == "nosniff"
    assert r.headers["X-Frame-Options"] == "SAMEORIGIN"
    assert "Content-Security-Policy" in r.headers


def test_production_refuses_default_secret():
    import subprocess
    env = dict(os.environ)
    env["ENV"] = "production"
    env.pop("SECRET_KEY", None)
    env["CANVAS_DATA_DIR"] = TMP
    env["SEED_DEMO"] = "0"
    p = subprocess.run([sys.executable, "-c", "import app"],
                       cwd=os.path.join(os.path.dirname(__file__), ".."),
                       env=env, capture_output=True, text=True, timeout=30)
    assert p.returncode != 0
    assert "SECRET_KEY" in (p.stdout + p.stderr)


def test_production_starts_with_real_secret():
    import subprocess
    env = dict(os.environ)
    env["ENV"] = "production"
    env["SECRET_KEY"] = "x" * 64
    env["CANVAS_DATA_DIR"] = TMP
    env["SEED_DEMO"] = "0"
    p = subprocess.run([sys.executable, "-c", "import app; print(app.app.config['SESSION_COOKIE_HTTPONLY'])"],
                       cwd=os.path.join(os.path.dirname(__file__), ".."),
                       env=env, capture_output=True, text=True, timeout=30)
    assert p.returncode == 0, p.stderr
    assert "True" in p.stdout


def test_entrypoint_fixes_data_dir_and_drops_privileges(tmp_path):
    """Regression test for the v0.2.0 boot failure: a root-owned data dir
    must become usable by the app user. Runs entrypoint.py as a subprocess
    (needs an `app` user to drop to — skipped when there is none)."""
    import pwd
    try:
        pwd.getpwnam("app")
    except KeyError:
        pytest.skip("no app user on this host")
    import shutil
    import subprocess
    # NOT tmp_path: pytest's tmp dir is root-only (drwx------), which `app`
    # cannot traverse at all. Use a world-traversable dir under /tmp instead.
    data = pathlib.Path("/tmp/canvas-entrypoint-test/data")
    shutil.rmtree("/tmp/canvas-entrypoint-test", ignore_errors=True)
    data.mkdir(parents=True)
    # Parent is root-owned 750 by default (umask) — `app` must traverse it.
    os.chmod("/tmp/canvas-entrypoint-test", 0o755)
    # Pre-create a REAL sqlite file as root, so the test checks ownership,
    # not sqlite's "file is not a database" for a junk file.
    import sqlite3
    sqlite3.connect(str(data / "canvas.db")).execute("CREATE TABLE t (x)")
    sqlite3.connect(str(data / "canvas.db")).close()
    env = dict(os.environ)
    env["CANVAS_DATA_DIR"] = str(data)
    # Use the system python3, not the venv one: the venv lives under a
    # root-only home dir in the sandbox, which `app` cannot traverse.
    # In the container the interpreter is /usr/local/bin/python, world-readable.
    p = subprocess.run(
        ["python3", "entrypoint.py", "python3", "-c",
         "import os, sqlite3; print(os.getuid()); "
         "sqlite3.connect(os.environ['CANVAS_DATA_DIR'] + '/canvas.db').execute('CREATE TABLE IF NOT EXISTS t (x)'); print('db-ok')"],
        cwd=os.path.join(os.path.dirname(__file__), ".."),
        env=env, capture_output=True, text=True, timeout=30)
    assert p.returncode == 0, p.stderr
    assert "db-ok" in p.stdout
    assert str(pwd.getpwnam("app").pw_uid) in p.stdout
    import shutil as _shutil
    _shutil.rmtree("/tmp/canvas-entrypoint-test", ignore_errors=True)


# ---------------------------------------------------------------- v0.2.2: users & demo

def _fresh_db(monkeypatch, tmp_path):
    """Point core at a brand-new empty database (tests share one DB otherwise)."""
    import app as appmod
    d = str(tmp_path / "db")
    monkeypatch.setattr(core, "DATA_DIR", d)
    monkeypatch.setattr(core, "DB_PATH", os.path.join(d, "canvas.db"))
    core.init_db()
    return appmod.app.test_client()


def test_first_user_allowed_when_registration_closed(monkeypatch, tmp_path):
    """The v0.2.1 trap: ALLOW_REGISTRATION=false with zero users must still
    let the first account be created, or the server is left with only demo."""
    import app as appmod
    c = _fresh_db(monkeypatch, tmp_path)
    monkeypatch.setattr(appmod, "ALLOW_REGISTRATION", False)
    r = c.post("/api/register", json={"email": "first@example.com", "password": "secret123"})
    assert r.status_code == 200


def test_registration_closed_once_users_exist(monkeypatch, tmp_path):
    import app as appmod
    c = _fresh_db(monkeypatch, tmp_path)
    monkeypatch.setattr(appmod, "ALLOW_REGISTRATION", False)
    assert c.post("/api/register", json={"email": "owner@example.com", "password": "secret123"}).status_code == 200
    r = c.post("/api/register", json={"email": "second@example.com", "password": "secret123"})
    assert r.status_code == 403


def test_seed_demo_never_returns_after_delete(monkeypatch, tmp_path):
    _fresh_db(monkeypatch, tmp_path)
    core.seed_demo()
    assert core.demo_exists()
    assert core.delete_user("demo@example.com")
    assert not core.demo_exists()
    core.seed_demo()  # must NOT bring it back
    assert not core.demo_exists()


def test_seed_demo_skipped_when_real_users_exist(monkeypatch, tmp_path):
    c = _fresh_db(monkeypatch, tmp_path)
    c.post("/api/register", json={"email": "owner@example.com", "password": "secret123"})
    core.seed_demo()
    assert not core.demo_exists()


def test_demo_hint_hidden_when_no_demo(monkeypatch, tmp_path):
    c = _fresh_db(monkeypatch, tmp_path)
    r = c.get("/")
    assert r.status_code == 200
    assert b"Demo account" not in r.data


def test_demo_hint_shown_when_demo_exists(monkeypatch, tmp_path):
    c = _fresh_db(monkeypatch, tmp_path)
    core.seed_demo()
    r = c.get("/")
    assert b"Demo account" in r.data
