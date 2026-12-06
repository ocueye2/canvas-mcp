"""Canvas MCP v0.2 — Flask web app + MCP server (remote HTTP, JSON-RPC 2.0).
Production runs under gunicorn (see Dockerfile); `python app.py` is dev only.

Web UI: one whiteboard per user — draw strokes, place text, see AI
comments as pins, remove any comment, reset the board.
MCP: POST /mcp, Bearer canvas_sk_... key minted in the web UI,
JSON-RPC 2.0 per the MCP spec (protocol 2025-06-18): initialize,
tools/list, tools/call, prompts/list, prompts/get, ping.
"""
import json
import os
from urllib.parse import urlencode

from flask import (Flask, abort, jsonify, redirect, render_template, request)
from werkzeug.middleware.proxy_fix import ProxyFix

import core

ENV = os.environ.get("ENV", "development").lower()
_DEFAULT_SECRET = "dev-only-change-me"
_SECRET = os.environ.get("SECRET_KEY", _DEFAULT_SECRET)
if ENV == "production" and (not _SECRET or _SECRET == _DEFAULT_SECRET):
    raise SystemExit(
        "Refusing to start in production without a real SECRET_KEY. "
        "Set SECRET_KEY in .env to a long random string "
        "(openssl rand -hex 32) and restart.")

app = Flask(__name__)
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)
app.secret_key = _SECRET
# Small JSON payloads only (board objects/comments) — no file uploads in v1.
app.config["MAX_CONTENT_LENGTH"] = 1 * 1024 * 1024
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
# Secure cookie only when the public URL is https — a Secure cookie over
# plain http://localhost would silently break login in local dev.
app.config["SESSION_COOKIE_SECURE"] = (
    (os.environ.get("PUBLIC_URL") or "").strip().lower().startswith("https://"))
from datetime import timedelta  # noqa: E402
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=7)
ALLOW_REGISTRATION = os.environ.get("ALLOW_REGISTRATION", "true").lower() != "false"


@app.after_request
def _security_headers(resp):
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "SAMEORIGIN"
    resp.headers["Referrer-Policy"] = "no-referrer-when-downgrade"
    # The app has no inline scripts/styles of its own; keep the policy tight.
    resp.headers["Content-Security-Policy"] = (
        "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
        "script-src 'self'; connect-src 'self'; frame-ancestors 'self'")
    return resp

core.init_db()
if os.environ.get("SEED_DEMO", "1").lower() != "0":
    core.seed_demo()

from flask import session  # noqa: E402  (after app creation, keeps imports tidy)


def _user_id():
    return session.get("user_id")


def _require_user():
    uid = _user_id()
    if not uid:
        abort(401, "Log in first")
    return uid


def _json_error(msg, code=400):
    return jsonify({"ok": False, "error": msg}), code


@app.route("/")
def index():
    return render_template("index.html", demo=core.demo_exists())


@app.route("/health")
def health():
    return jsonify({"ok": True, "app": "canvas-mcp", "version": "0.2.2"})


# ---------------------------------------------------------------- auth

@app.route("/api/me")
def me():
    uid = _user_id()
    if not uid:
        return jsonify({"ok": True, "user": None})
    u = core.get_user(uid)
    return jsonify({"ok": True, "user": {"id": u["id"], "email": u["email"]}})


@app.route("/api/register", methods=["POST"])
def register():
    # First user is always allowed, even with registration closed — otherwise
    # flipping ALLOW_REGISTRATION=false before creating your own account
    # locks you out with only the demo account left (v0.2.2 trap).
    if not ALLOW_REGISTRATION and core.user_count() > 0:
        return _json_error("Registration is closed on this server.", 403)
    data = request.get_json(force=True, silent=True) or {}
    email, password = (data.get("email") or "").strip(), data.get("password") or ""
    if "@" not in email or len(password) < 6:
        return _json_error("Give an email and a password of 6+ characters.")
    uid = core.create_user(email, password)
    if uid is None:
        return _json_error("That email already has an account.", 409)
    session["user_id"] = uid
    return jsonify({"ok": True, "user": {"id": uid, "email": email.lower()}})


@app.route("/api/login", methods=["POST"])
def login():
    data = request.get_json(force=True, silent=True) or {}
    user = core.verify_user(data.get("email") or "", data.get("password") or "")
    if not user:
        return _json_error("Wrong email or password.", 401)
    session["user_id"] = user["id"]
    return jsonify({"ok": True, "user": {"id": user["id"], "email": user["email"]}})


@app.route("/api/logout", methods=["POST"])
def logout():
    session.clear()
    return jsonify({"ok": True})


# ---------------------------------------------------------------- whiteboard API (web UI)

@app.route("/api/board", methods=["GET"])
def board_get():
    uid = _require_user()
    return jsonify({"ok": True, **core.board_state(uid),
                    "activity": core.list_activity(uid)})


@app.route("/api/board/objects", methods=["POST"])
def board_add_object():
    uid = _require_user()
    data = request.get_json(force=True, silent=True) or {}
    try:
        oid = core.add_object(uid, data.get("kind"), data.get("data") or {})
    except ValueError as e:
        return _json_error(str(e))
    return jsonify({"ok": True, "object_id": oid})


@app.route("/api/board/objects/<int:oid>", methods=["DELETE"])
def board_delete_object(oid):
    uid = _require_user()
    if not core.delete_object(uid, oid):
        return _json_error("Object not found", 404)
    return jsonify({"ok": True})


@app.route("/api/board/reset", methods=["POST"])
def board_reset():
    uid = _require_user()
    data = request.get_json(force=True, silent=True) or {}
    if data.get("confirm") is not True:
        return _json_error("Reset needs confirm=true.")
    counts = core.reset_board(uid)
    core.record_activity(uid, f"You reset the whiteboard "
                         f"({counts['objects_removed']} objects, {counts['comments_removed']} comments)")
    return jsonify({"ok": True, **counts})


@app.route("/api/board/comments", methods=["POST"])
def board_add_comment():
    uid = _require_user()
    data = request.get_json(force=True, silent=True) or {}
    try:
        cid = core.add_comment(uid, data.get("x"), data.get("y"), data.get("text") or "",
                               data.get("target_object_id"), author="user")
    except (ValueError, TypeError) as e:
        return _json_error(str(e))
    return jsonify({"ok": True, "comment_id": cid})


@app.route("/api/board/comments/<int:cid>", methods=["DELETE"])
def board_delete_comment(cid):
    uid = _require_user()
    if not core.delete_comment(uid, cid):
        return _json_error("Comment not found", 404)
    return jsonify({"ok": True})


# ---------------------------------------------------------------- API keys (link your AI)

@app.route("/api/keys", methods=["GET", "POST"])
def keys():
    uid = _require_user()
    if request.method == "GET":
        return jsonify({"ok": True, "keys": core.list_api_keys(uid)})
    data = request.get_json(force=True, silent=True) or {}
    lifetime = int(data.get("lifetime_hours") or 2)
    if lifetime not in (1, 2, 24, 0):
        lifetime = 2
    minted = core.mint_api_key(uid, lifetime)
    return jsonify({"ok": True, **minted,
                    "note": "This key is shown once — copy it now. It is stored only as a hash."})


@app.route("/api/keys/<int:kid>", methods=["DELETE"])
def key_revoke(kid):
    uid = _require_user()
    if not core.revoke_api_key(uid, kid):
        return _json_error("Key not found", 404)
    return jsonify({"ok": True, "message": "Revoked — the AI loses access on its next call."})


# ---------------------------------------------------------------- OAuth 2.0 (Gemini web app)
# RFC 8414 / RFC 9728 discovery, RFC 7591 DCR, RFC 7636 PKCE (S256 only),
# RFC 6749 authorization code + refresh_token, RFC 7009 revocation.
# The canvas_sk_... Bearer flow is untouched — /mcp accepts both.
# No folder picker: one board per user, so consent is for that board.

def _base_url():
    override = (os.environ.get("PUBLIC_URL") or os.environ.get("BASE_URL") or "").strip()
    if override:
        return override.rstrip("/")
    return request.url_root.rstrip("/")


def _oauth_page(title, body):
    return f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title} — Canvas MCP</title><style>
body{{font-family:system-ui,-apple-system,'Segoe UI',sans-serif;background:#f7f7f5;color:#222;margin:0}}
.wrap{{max-width:560px;margin:48px auto;padding:0 20px}}
.logo{{font-size:28px;font-weight:900}} .logo span{{color:#2563eb}}
.card{{background:#fff;border:2px solid #e5e5e5;border-radius:16px;padding:24px;margin-top:20px}}
.btn{{background:#2563eb;color:#fff;border:none;border-bottom:4px solid #1d4ed8;border-radius:999px;
  padding:14px 28px;font-size:17px;font-weight:800;cursor:pointer;min-height:48px}}
.btn.ghost{{background:#fff;color:#222;border:2px solid #e5e5e5;border-bottom-width:4px}}
.btn.danger{{background:#ef4444;border-bottom-color:#b91c1c}}
input,select{{width:100%;box-sizing:border-box;padding:14px;border:2px solid #e5e5e5;border-radius:12px;
  font-size:16px;margin:8px 0}}
.muted{{color:#777}} .pill{{display:inline-block;background:#dbeafe;color:#1d4ed8;border-radius:999px;
  padding:4px 12px;font-weight:700}} ul{{line-height:1.7}}
.row{{display:flex;gap:12px;margin-top:16px}} .row .btn{{flex:1}}
</style></head><body><div class="wrap"><div class="logo">🎨 Canvas<span>MCP</span></div>
{body}</div></body></html>"""


@app.route("/.well-known/oauth-protected-resource/mcp")
@app.route("/.well-known/oauth-protected-resource")
def oauth_protected_resource():
    base = _base_url()
    return jsonify({"resource": base + "/mcp", "authorization_servers": [base],
                    "scopes_supported": ["read", "comment", "reset"],
                    "bearer_methods_supported": ["header"]})


@app.route("/.well-known/oauth-authorization-server")
def oauth_authorization_server():
    base = _base_url()
    return jsonify({
        "issuer": base,
        "authorization_endpoint": base + "/oauth/authorize",
        "token_endpoint": base + "/oauth/token",
        "registration_endpoint": base + "/oauth/register",
        "revocation_endpoint": base + "/oauth/revoke",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none", "client_secret_post",
                                                  "client_secret_basic"],
        "revocation_endpoint_auth_methods_supported": ["none", "client_secret_post",
                                                       "client_secret_basic"],
        "scopes_supported": ["read", "comment", "reset"]})


@app.route("/oauth/register", methods=["POST"])
def oauth_register():
    data = request.get_json(force=True, silent=True) or {}
    try:
        client, secret_raw, rat_raw = core.register_oauth_client(data)
    except ValueError as e:
        return jsonify({"error": "invalid_client_metadata",
                        "error_description": str(e)}), 400
    base = _base_url()
    out = {"client_id": client["client_id"],
           "client_id_issued_at": 0,
           "client_secret_expires_at": 0,
           "client_name": client["client_name"],
           "redirect_uris": client["redirect_uris"],
           "grant_types": client["grant_types"],
           "response_types": client["response_types"],
           "token_endpoint_auth_method": client["token_endpoint_auth_method"],
           "registration_access_token": rat_raw,
           "registration_client_uri": base + "/oauth/register/" + client["client_id"]}
    if secret_raw is not None:
        out["client_secret"] = secret_raw
    return jsonify(out), 201


def _authorize_error_redirect(redirect_uri, error, state):
    params = {"error": error}
    if state:
        params["state"] = state
    sep = "&" if "?" in redirect_uri else "?"
    return redirect(redirect_uri + sep + urlencode(params))


@app.route("/oauth/login", methods=["GET", "POST"])
def oauth_login():
    nxt = request.args.get("next") or request.form.get("next") or ""
    if not nxt.startswith("/oauth/authorize"):
        nxt = "/oauth/authorize"
    if request.method == "POST":
        user = core.verify_user(request.form.get("email") or "",
                                request.form.get("password") or "")
        if user:
            session["user_id"] = user["id"]
            return redirect(nxt)
        body = ('<div class="card"><h2>Log in to Canvas MCP</h2>'
                '<p style="color:#ef4444;font-weight:700">Wrong email or password.</p>'
                '<form method="post"><input type="hidden" name="next" value="'
                + nxt.replace('"', "") + '">'
                '<input name="email" type="email" placeholder="Email" required>'
                '<input name="password" type="password" placeholder="Password" required>'
                '<button class="btn" type="submit">Log in &amp; continue</button></form></div>')
        return _oauth_page("Log in", body)
    body = ('<div class="card"><h2>Log in to Canvas MCP</h2>'
            '<p class="muted">Log in first, then you will be taken back to approve '
            'the app that asked to connect.</p>'
            '<form method="post"><input type="hidden" name="next" value="'
            + nxt.replace('"', "") + '">'
            '<input name="email" type="email" placeholder="Email" required>'
            '<input name="password" type="password" placeholder="Password" required>'
            '<button class="btn" type="submit">Log in &amp; continue</button></form></div>')
    return _oauth_page("Log in", body)


@app.route("/oauth/authorize", methods=["GET", "POST"])
def oauth_authorize():
    q = request.args if request.method == "GET" else request.form
    client_id = q.get("client_id") or ""
    redirect_uri = q.get("redirect_uri") or ""
    state = q.get("state") or ""
    scope = q.get("scope") or "read comment reset"
    code_challenge = q.get("code_challenge") or ""
    code_challenge_method = q.get("code_challenge_method") or ""
    client = core.get_oauth_client(client_id) if client_id else None
    if not client:
        return _oauth_page("Something went wrong",
                           '<div class="card"><h2>Unknown app</h2>'
                           '<p class="muted">This app is not registered with Canvas MCP. '
                           'Ask it to register first (Dynamic Client Registration), '
                           'then try again.</p></div>'), 400
    if redirect_uri not in json.loads(client["redirect_uris"]):
        return _oauth_page("Something went wrong",
                           '<div class="card"><h2>Bad redirect</h2>'
                           '<p class="muted">The redirect URL does not exactly match '
                           'one this app registered.</p></div>'), 400
    if request.method == "GET":
        if q.get("response_type") != "code":
            return _authorize_error_redirect(redirect_uri, "unsupported_response_type", state)
        if not code_challenge or code_challenge_method != "S256":
            return _authorize_error_redirect(redirect_uri, "invalid_request", state)
    uid = _user_id()
    if not uid:
        nxt = "/oauth/authorize?" + urlencode({k: v for k, v in q.items() if v})
        return redirect("/oauth/login?" + urlencode({"next": nxt}))
    if request.method == "POST":
        if q.get("action") == "deny":
            return _authorize_error_redirect(redirect_uri, "access_denied", state)
        auth_id = core.create_oauth_authorization(
            uid, client_id, client["client_name"], scope)
        code = core.create_authorization_code(
            auth_id, client_id, uid, redirect_uri, code_challenge, scope)
        params = {"code": code}
        if state:
            params["state"] = state
        sep = "&" if "?" in redirect_uri else "?"
        return redirect(redirect_uri + sep + urlencode(params))
    import html as _html
    hidden = "".join(
        f'<input type="hidden" name="{k}" value="{_html.escape(str(v), quote=True)}">'
        for k, v in (("client_id", client_id), ("redirect_uri", redirect_uri),
                     ("state", state), ("scope", scope),
                     ("code_challenge", code_challenge),
                     ("code_challenge_method", code_challenge_method)))
    body = (f'<div class="card"><h2>Connect {_html.escape(client["client_name"] or "an app")}?</h2>'
            f'<p><span class="pill">MCP app</span> <span class="muted">{_html.escape(client_id)}</span></p>'
            '<p>This app is asking to work on your whiteboard. It would get:</p>'
            '<ul><li>✅ See your whiteboard (objects + comments)</li>'
            '<li>✅ Add comments pinned to spots on it</li>'
            '<li>✅ Reset the board (clear everything)</li>'
            '<li>❌ No access to any other user\'s board, your account, or your settings</li>'
            '<li>⏰ Access lasts 2 hours at a time, then it must refresh — revoke any time</li></ul>'
            '<form method="post">' + hidden +
            '<div class="row"><button class="btn danger" type="submit" name="action" '
            'value="deny">Deny</button>'
            '<button class="btn" type="submit" name="action" value="approve">'
            'Allow — connect my whiteboard</button></div></form></div>')
    return _oauth_page("Connect app", body)


def _oauth_client_auth():
    data = request.form if request.form else (request.get_json(silent=True) or {})
    client_id = data.get("client_id") or ""
    secret = data.get("client_secret")
    via = "post" if secret else ""
    auth = request.authorization
    if auth and auth.username:
        client_id = auth.username
        secret = auth.password
        via = "basic"
    if not client_id:
        return None, "", "invalid_client"
    client = core.authenticate_oauth_client(client_id, secret, via)
    if not client:
        return None, client_id, "invalid_client"
    return client, client_id, None


@app.route("/oauth/token", methods=["POST"])
def oauth_token():
    data = request.form if request.form else (request.get_json(silent=True) or {})
    grant_type = data.get("grant_type") or ""
    if grant_type == "authorization_code":
        code_raw = data.get("code") or ""
        redirect_uri = data.get("redirect_uri") or ""
        verifier = data.get("code_verifier") or ""
        _client, client_id, err = _oauth_client_auth()
        if err:
            return jsonify({"error": "invalid_client",
                            "error_description": "Client authentication failed."}), 401
        try:
            code = core.consume_authorization_code(code_raw, client_id, redirect_uri, verifier)
        except ValueError:
            return jsonify({"error": "invalid_grant",
                            "error_description": "Code is invalid, expired, already used, "
                            "or the PKCE verifier / redirect URI does not match."}), 400
        tokens = core.issue_oauth_tokens(code["authorization_id"], code["user_id"],
                                         code["client_id"], code["scope"])
        tokens.pop("_access_token_id", None)
        return jsonify(tokens)
    if grant_type == "refresh_token":
        refresh_raw = data.get("refresh_token") or ""
        _client, client_id, err = _oauth_client_auth()
        if err:
            return jsonify({"error": "invalid_client",
                            "error_description": "Client authentication failed."}), 401
        try:
            tokens = core.rotate_refresh_token(refresh_raw, client_id)
        except ValueError:
            return jsonify({"error": "invalid_grant",
                            "error_description": "Refresh token is invalid, expired, "
                            "already used, or belongs to another client."}), 400
        tokens.pop("_access_token_id", None)
        return jsonify(tokens)
    return jsonify({"error": "unsupported_grant_type",
                    "error_description": "Use grant_type=authorization_code or refresh_token."}), 400


@app.route("/oauth/revoke", methods=["POST"])
def oauth_revoke():
    data = request.form if request.form else (request.get_json(silent=True) or {})
    token = data.get("token") or ""
    if not token:
        return jsonify({"error": "invalid_request",
                        "error_description": "token is required."}), 400
    client_id = data.get("client_id") or ""
    auth = request.authorization
    if auth and auth.username:
        client_id = auth.username
        if not core.authenticate_oauth_client(client_id, auth.password, "basic"):
            return jsonify({"error": "invalid_client"}), 401
    core.revoke_oauth_token(token, data.get("token_type_hint"))
    return jsonify({})


@app.route("/api/oauth/authorizations", methods=["GET"])
def oauth_authorizations_list():
    uid = _require_user()
    return jsonify({"ok": True, "authorizations": core.list_oauth_authorizations(uid)})


@app.route("/api/oauth/authorizations/<int:aid>", methods=["DELETE"])
def oauth_authorization_revoke(aid):
    uid = _require_user()
    if not core.revoke_oauth_authorization(uid, aid):
        return _json_error("Authorization not found", 404)
    return jsonify({"ok": True, "message": "Revoked — that app loses access on its next call."})


# ---------------------------------------------------------------- MCP endpoint

MCP_PROTOCOL = "2025-06-18"


def _mcp_error(req_id, code, message):
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def _mcp_result(req_id, result):
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _mcp_tool_result(call_result):
    if "error" in call_result:
        return {"content": [{"type": "text", "text": "Error: " + call_result["error"]}],
                "isError": True}
    return {"content": [{"type": "text", "text": call_result["summary"]}],
            "structuredContent": call_result["result"]}


def _handle_mcp(req):
    method = req.get("method", "")
    req_id = req.get("id")
    params = req.get("params") or {}
    if method.startswith("notifications/"):
        return None, 202

    auth = request.headers.get("Authorization", "")
    raw_token = auth[7:] if auth.startswith("Bearer ") else ""
    key = core.verify_mcp_token(raw_token)
    if not key:
        return (_mcp_error(req_id, -32001,
                           "Invalid, expired or revoked token. Mint a canvas_sk_... key in "
                           "the Connect AI panel, or re-authorize via OAuth."), 401)

    if method == "initialize":
        return _mcp_result(req_id, {
            "protocolVersion": MCP_PROTOCOL,
            "capabilities": {"tools": {}, "prompts": {}},
            "serverInfo": {"name": "canvas-mcp", "version": "0.2.2"}}), 200
    if method == "ping":
        return _mcp_result(req_id, {}), 200
    if method == "tools/list":
        tools = [{"name": n, "description": d, "inputSchema": s}
                 for n, d, s, _ in core.MCP_TOOLS]
        return _mcp_result(req_id, {"tools": tools}), 200
    if method == "prompts/list":
        return _mcp_result(req_id, {"prompts": core.MCP_PROMPTS}), 200
    if method == "prompts/get":
        name = params.get("name")
        prompt = next((p for p in core.MCP_PROMPTS if p["name"] == name), None)
        if not prompt:
            return _mcp_error(req_id, -32602, f"Unknown prompt: {name}"), 200
        return _mcp_result(req_id, {"description": prompt["description"],
                                     "messages": [{"role": "user",
                                                   "content": {"type": "text",
                                                               "text": core.PROMPT_TEXT.get(name, "")}}]}), 200
    if method == "tools/call":
        name = params.get("name")
        tool = next((t for t in core.MCP_TOOLS if t[0] == name), None)
        if not tool:
            return _mcp_error(req_id, -32602, f"Unknown tool: {name}"), 200
        if not core.check_rate_limit(key["id"], name):
            return _mcp_error(req_id, -32000,
                              "Rate limit: too many calls for this key in the last hour."), 200
        try:
            result = tool[3](key, params.get("arguments") or {})
        except Exception as e:
            return _mcp_error(req_id, -32603, f"Tool failed: {e}"), 200
        return _mcp_result(req_id, _mcp_tool_result(result)), 200
    return _mcp_error(req_id, -32601, f"Method not supported: {method}"), 200


@app.route("/mcp", methods=["POST", "GET"])
def mcp_endpoint():
    if request.method == "GET":
        return jsonify({"ok": True, "server": "canvas-mcp",
                        "protocol": "JSON-RPC 2.0 / MCP " + MCP_PROTOCOL,
                        "transport": "POST /mcp with Authorization: Bearer <canvas_sk_... or OAuth access token>",
                        "tools": [t[0] for t in core.MCP_TOOLS],
                        "prompts": [p["name"] for p in core.MCP_PROMPTS]})
    data = request.get_json(force=True, silent=True)
    if data is None:
        return jsonify(_mcp_error(None, -32700, "Parse error: expected a JSON-RPC object.")), 400
    if isinstance(data, list):
        out, status = [], 200
        for d in data:
            r, s = _handle_mcp(d)
            if r is not None:
                out.append(r)
                status = s if s != 202 else status
        resp = jsonify(out)
        return resp, status
    resp, status = _handle_mcp(data)
    if resp is None:
        return "", 202
    out = jsonify(resp)
    if status == 401:
        out.headers["WWW-Authenticate"] = (
            'Bearer realm="canvas-mcp", resource_metadata="'
            + _base_url() + '/.well-known/oauth-protected-resource/mcp"')
        return out, 401
    wants_sse = "text/event-stream" in (request.headers.get("Accept") or "")
    if wants_sse:
        body = "event: message\ndata: " + json.dumps(resp) + "\n\n"
        return app.response_class(body, mimetype="text/event-stream",
                                  headers={"Cache-Control": "no-cache"})
    return out, status


if __name__ == "__main__":
    # Dev only. Production uses gunicorn (Dockerfile CMD).
    port = int(os.environ.get("PORT", "8099"))
    app.run(host="0.0.0.0", port=port, debug=False)
