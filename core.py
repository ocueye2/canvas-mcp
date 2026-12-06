"""Canvas MCP — core: SQLite storage, users, whiteboard, API keys, MCP tools.

One whiteboard per user. The user draws/writes in the web UI; an AI
connected over MCP (Bearer canvas_sk_... key, minted in the web UI) can
see the board, add comments pinned to a spot (or to an object), remove
its own comments, and reset the board. The user can remove any comment
in the web UI, and can reset the board there too.

Security, same rules as StudyMCP:
- raw API keys are stored only as SHA256 hashes, shown once at mint time
- keys are user-scoped (one board per user, so no cross-user access)
- rate limit 120 MCP calls / hour / key
- no file uploads in v1, no delete tool for board objects (reset is the
  only destructive MCP tool, and it needs confirm=true)
"""
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import time

DATA_DIR = os.environ.get("CANVAS_DATA_DIR", os.path.join(os.path.dirname(__file__), "data"))
DB_PATH = os.path.join(DATA_DIR, "canvas.db")

BOARD_W, BOARD_H = 2000, 1200
MAX_POINTS_PER_STROKE = 2000
MAX_TEXT_LEN = 2000
MAX_COMMENT_LEN = 2000


def _connect():
    os.makedirs(DATA_DIR, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db():
    conn = _connect()
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS users (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        email TEXT UNIQUE NOT NULL,
        password_hash TEXT NOT NULL,
        created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS objects (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL REFERENCES users(id),
        kind TEXT NOT NULL CHECK(kind IN ('stroke','text')),
        data TEXT NOT NULL,
        created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS comments (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL REFERENCES users(id),
        x REAL NOT NULL, y REAL NOT NULL,
        target_object_id INTEGER REFERENCES objects(id),
        text TEXT NOT NULL,
        author TEXT NOT NULL DEFAULT 'ai',
        created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS api_keys (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL REFERENCES users(id),
        key_hash TEXT UNIQUE NOT NULL,
        key_prefix TEXT NOT NULL,
        scopes TEXT NOT NULL DEFAULT 'read comment reset',
        expires_at REAL,
        revoked_at REAL,
        last_used_at REAL,
        created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS activity (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL REFERENCES users(id),
        key_id INTEGER REFERENCES api_keys(id),
        message TEXT NOT NULL,
        created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS mcp_calls (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        key_id INTEGER NOT NULL REFERENCES api_keys(id),
        tool TEXT NOT NULL,
        ts REAL NOT NULL
    );
    CREATE TABLE IF NOT EXISTS oauth_clients (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        client_id TEXT UNIQUE NOT NULL,
        client_secret_hash TEXT,
        registration_access_token_hash TEXT,
        client_name TEXT NOT NULL DEFAULT '',
        redirect_uris TEXT NOT NULL DEFAULT '[]',
        grant_types TEXT NOT NULL DEFAULT '["authorization_code","refresh_token"]',
        response_types TEXT NOT NULL DEFAULT '["code"]',
        token_endpoint_auth_method TEXT NOT NULL DEFAULT 'none',
        created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS oauth_authorizations (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL REFERENCES users(id),
        client_id TEXT NOT NULL,
        client_name TEXT NOT NULL DEFAULT '',
        scope TEXT NOT NULL DEFAULT 'read comment reset',
        created_at TEXT NOT NULL,
        revoked_at REAL,
        last_used_at REAL
    );
    CREATE TABLE IF NOT EXISTS oauth_authorization_codes (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        code_hash TEXT UNIQUE NOT NULL,
        authorization_id INTEGER NOT NULL REFERENCES oauth_authorizations(id),
        client_id TEXT NOT NULL,
        user_id INTEGER NOT NULL REFERENCES users(id),
        redirect_uri TEXT NOT NULL,
        code_challenge TEXT NOT NULL,
        code_challenge_method TEXT NOT NULL DEFAULT 'S256',
        scope TEXT NOT NULL DEFAULT 'read comment reset',
        expires_at REAL NOT NULL,
        used_at REAL,
        created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS oauth_access_tokens (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        token_hash TEXT UNIQUE NOT NULL,
        token_prefix TEXT NOT NULL DEFAULT '',
        authorization_id INTEGER NOT NULL REFERENCES oauth_authorizations(id),
        api_key_id INTEGER REFERENCES api_keys(id),
        user_id INTEGER NOT NULL REFERENCES users(id),
        client_id TEXT NOT NULL,
        scope TEXT NOT NULL DEFAULT 'read comment reset',
        expires_at REAL NOT NULL,
        revoked_at REAL,
        created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS oauth_refresh_tokens (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        token_hash TEXT UNIQUE NOT NULL,
        token_prefix TEXT NOT NULL DEFAULT '',
        authorization_id INTEGER NOT NULL REFERENCES oauth_authorizations(id),
        access_token_id INTEGER REFERENCES oauth_access_tokens(id),
        user_id INTEGER NOT NULL REFERENCES users(id),
        client_id TEXT NOT NULL,
        scope TEXT NOT NULL DEFAULT 'read comment reset',
        expires_at REAL NOT NULL,
        revoked_at REAL,
        used_at REAL,
        created_at TEXT NOT NULL
    );
    """)
    conn.commit()
    conn.close()


def now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _row(d):
    return dict(d) if d is not None else None


# ---------------------------------------------------------------- users

def create_user(email, password):
    from werkzeug.security import generate_password_hash
    conn = _connect()
    try:
        cur = conn.execute(
            "INSERT INTO users (email, password_hash, created_at) VALUES (?, ?, ?)",
            (email.strip().lower(), generate_password_hash(password), now_iso()))
        conn.commit()
        return cur.lastrowid
    except sqlite3.IntegrityError:
        return None
    finally:
        conn.close()


def verify_user(email, password):
    from werkzeug.security import check_password_hash
    conn = _connect()
    row = conn.execute("SELECT * FROM users WHERE email = ?",
                       (email.strip().lower(),)).fetchone()
    conn.close()
    if row and check_password_hash(row["password_hash"], password):
        return _row(row)
    return None


def get_user(user_id):
    conn = _connect()
    row = conn.execute("SELECT id, email, created_at FROM users WHERE id = ?",
                       (user_id,)).fetchone()
    conn.close()
    return _row(row)


def user_count():
    conn = _connect()
    n = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    conn.close()
    return n


def demo_exists():
    conn = _connect()
    row = conn.execute("SELECT id FROM users WHERE email = 'demo@example.com'").fetchone()
    conn.close()
    return row is not None


def _meta_get(conn, key):
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None


def seed_demo():
    """Seed the demo account — once, and only on a fresh database.

    Never re-seeds: once the `demo_seeded` flag is set (first seed), or the
    database already has any user, it does nothing. Deleting the demo user
    therefore deletes it for good, even with SEED_DEMO=1 on restart.
    """
    conn = _connect()
    if _meta_get(conn, "demo_seeded") is not None:
        conn.close()
        return
    if conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] > 0:
        conn.close()
        return
    conn.close()
    uid = create_user("demo@example.com", "demo1234")
    if uid:
        add_object(uid, "text", {"x": 120, "y": 100, "text": "2x + 5 = 15  →  x = 5",
                                 "color": "#111111", "size": 28})
        add_object(uid, "stroke", {"points": [[120, 200], [300, 200], [300, 320], [480, 320]],
                                   "color": "#2563eb", "width": 4})
    conn = _connect()
    conn.execute("INSERT INTO meta (key, value) VALUES ('demo_seeded', '1')")
    conn.commit()
    conn.close()


def delete_user(email):
    """Delete a user and everything that belongs to them (board, comments,
    keys, activity, OAuth authorizations). Returns True if a user was deleted."""
    conn = _connect()
    row = conn.execute("SELECT id FROM users WHERE email = ?",
                       (email.strip().lower(),)).fetchone()
    if not row:
        conn.close()
        return False
    uid = row["id"]
    conn.execute("DELETE FROM mcp_calls WHERE key_id IN "
                 "(SELECT id FROM api_keys WHERE user_id = ?)", (uid,))
    conn.execute("DELETE FROM activity WHERE key_id IN "
                 "(SELECT id FROM api_keys WHERE user_id = ?)", (uid,))
    conn.execute("DELETE FROM activity WHERE user_id = ?", (uid,))
    for table in ("oauth_tokens", "oauth_authorization_codes",
                  "oauth_authorizations", "api_keys", "comments", "objects"):
        try:
            conn.execute(f"DELETE FROM {table} WHERE user_id = ?", (uid,))
        except sqlite3.OperationalError:
            pass  # table has no user_id column (or doesn't exist yet)
    conn.execute("DELETE FROM users WHERE id = ?", (uid,))
    conn.commit()
    conn.close()
    return True


# ---------------------------------------------------------------- whiteboard objects

def _validate_object(kind, data):
    if kind == "stroke":
        pts = data.get("points") or []
        if not isinstance(pts, list) or not 2 <= len(pts) <= MAX_POINTS_PER_STROKE:
            raise ValueError("A stroke needs 2–2000 points.")
        for p in pts:
            if (not isinstance(p, (list, tuple)) or len(p) != 2
                    or not all(isinstance(v, (int, float)) for v in p)
                    or not (0 <= p[0] <= BOARD_W and 0 <= p[1] <= BOARD_H)):
                raise ValueError("Stroke points must be [x, y] inside the 2000×1200 board.")
        return {"points": [[float(x), float(y)] for x, y in pts],
                "color": str(data.get("color") or "#111111")[:20],
                "width": max(1, min(24, int(data.get("width") or 3)))}
    if kind == "text":
        text = str(data.get("text") or "").strip()
        if not text or len(text) > MAX_TEXT_LEN:
            raise ValueError("Text must be 1–2000 characters.")
        x, y = float(data.get("x") or 0), float(data.get("y") or 0)
        if not (0 <= x <= BOARD_W and 0 <= y <= BOARD_H):
            raise ValueError("Text position must be inside the 2000×1200 board.")
        return {"x": x, "y": y, "text": text,
                "color": str(data.get("color") or "#111111")[:20],
                "size": max(10, min(96, int(data.get("size") or 24)))}
    raise ValueError(f"Unknown object kind: {kind}")


def add_object(user_id, kind, data):
    clean = _validate_object(kind, data)
    conn = _connect()
    cur = conn.execute("INSERT INTO objects (user_id, kind, data, created_at) "
                       "VALUES (?, ?, ?, ?)",
                       (user_id, kind, json.dumps(clean), now_iso()))
    conn.commit()
    oid = cur.lastrowid
    conn.close()
    return oid


def list_objects(user_id):
    conn = _connect()
    rows = conn.execute("SELECT * FROM objects WHERE user_id = ? ORDER BY id",
                        (user_id,)).fetchall()
    conn.close()
    out = []
    for r in rows:
        d = _row(r)
        d["data"] = json.loads(d["data"])
        out.append(d)
    return out


def get_object(user_id, object_id):
    conn = _connect()
    row = conn.execute("SELECT * FROM objects WHERE id = ? AND user_id = ?",
                       (object_id, user_id)).fetchone()
    conn.close()
    if not row:
        return None
    d = _row(row)
    d["data"] = json.loads(d["data"])
    return d


def delete_object(user_id, object_id):
    conn = _connect()
    cur = conn.execute("DELETE FROM objects WHERE id = ? AND user_id = ?",
                       (object_id, user_id))
    conn.commit()
    n = cur.rowcount
    conn.close()
    return n > 0


def reset_board(user_id):
    """Clear every object and comment on the user's board. Returns counts."""
    conn = _connect()
    o = conn.execute("DELETE FROM objects WHERE user_id = ?", (user_id,)).rowcount
    c = conn.execute("DELETE FROM comments WHERE user_id = ?", (user_id,)).rowcount
    conn.commit()
    conn.close()
    return {"objects_removed": o, "comments_removed": c}


# ---------------------------------------------------------------- comments

def add_comment(user_id, x, y, text, target_object_id=None, author="ai"):
    text = (text or "").strip()
    if not text or len(text) > MAX_COMMENT_LEN:
        raise ValueError("Comment must be 1–2000 characters.")
    if not (0 <= float(x) <= BOARD_W and 0 <= float(y) <= BOARD_H):
        raise ValueError("Comment position must be inside the 2000×1200 board.")
    if target_object_id is not None and not get_object(user_id, target_object_id):
        raise ValueError("That object does not exist on your board.")
    conn = _connect()
    cur = conn.execute(
        "INSERT INTO comments (user_id, x, y, target_object_id, text, author, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (user_id, float(x), float(y), target_object_id, text, author, now_iso()))
    conn.commit()
    cid = cur.lastrowid
    conn.close()
    return cid


def list_comments(user_id):
    conn = _connect()
    rows = conn.execute("SELECT * FROM comments WHERE user_id = ? ORDER BY id",
                        (user_id,)).fetchall()
    conn.close()
    return [_row(r) for r in rows]


def delete_comment(user_id, comment_id):
    conn = _connect()
    cur = conn.execute("DELETE FROM comments WHERE id = ? AND user_id = ?",
                       (comment_id, user_id))
    conn.commit()
    n = cur.rowcount
    conn.close()
    return n > 0


# ---------------------------------------------------------------- API keys (MCP auth)

def _sha256(raw):
    return hashlib.sha256(raw.encode()).hexdigest()


def mint_api_key(user_id, lifetime_hours=2):
    """One active key per user (a new key revokes the old one). Returns the
    raw key once — it is stored only as a hash."""
    raw = "canvas_sk_" + secrets.token_urlsafe(32)
    conn = _connect()
    conn.execute("UPDATE api_keys SET revoked_at = ? WHERE user_id = ? AND revoked_at IS NULL",
                 (time.time(), user_id))
    expires = None if lifetime_hours in (0, None) else time.time() + lifetime_hours * 3600
    cur = conn.execute(
        "INSERT INTO api_keys (user_id, key_hash, key_prefix, expires_at, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (user_id, _sha256(raw), raw[:15], expires, now_iso()))
    conn.commit()
    kid = cur.lastrowid
    conn.close()
    return {"key_id": kid, "key": raw, "prefix": raw[:15],
            "expires_at": expires, "lifetime_hours": lifetime_hours}


def list_api_keys(user_id):
    conn = _connect()
    rows = conn.execute(
        "SELECT id, key_prefix, scopes, expires_at, revoked_at, last_used_at, created_at "
        "FROM api_keys WHERE user_id = ? ORDER BY id DESC", (user_id,)).fetchall()
    conn.close()
    return [_row(r) for r in rows]


def revoke_api_key(user_id, key_id):
    conn = _connect()
    cur = conn.execute("UPDATE api_keys SET revoked_at = ? WHERE id = ? AND user_id = ?",
                       (time.time(), key_id, user_id))
    conn.commit()
    n = cur.rowcount
    conn.close()
    return n > 0


def verify_api_key(raw):
    if not raw or not raw.startswith("canvas_sk_"):
        return None
    conn = _connect()
    row = conn.execute("SELECT * FROM api_keys WHERE key_hash = ?",
                       (_sha256(raw),)).fetchone()
    if not row:
        conn.close()
        return None
    if row["revoked_at"] is not None or (row["expires_at"] and row["expires_at"] < time.time()):
        conn.close()
        return None
    conn.execute("UPDATE api_keys SET last_used_at = ? WHERE id = ?", (time.time(), row["id"]))
    conn.commit()
    conn.close()
    return _row(row)


# ---------------------------------------------------------------- activity + rate limit

def record_activity(user_id, message, key_id=None):
    conn = _connect()
    conn.execute("INSERT INTO activity (user_id, key_id, message, created_at) "
                 "VALUES (?, ?, ?, ?)", (user_id, key_id, message, now_iso()))
    conn.commit()
    conn.close()


def list_activity(user_id, limit=30):
    conn = _connect()
    rows = conn.execute("SELECT * FROM activity WHERE user_id = ? ORDER BY id DESC LIMIT ?",
                        (user_id, limit)).fetchall()
    conn.close()
    return [_row(r) for r in rows]


def check_rate_limit(key_id, tool, max_calls_per_hour=120):
    conn = _connect()
    hour_ago = time.time() - 3600
    n = conn.execute("SELECT COUNT(*) c FROM mcp_calls WHERE key_id = ? AND ts > ?",
                     (key_id, hour_ago)).fetchone()["c"]
    if n >= max_calls_per_hour:
        conn.close()
        return False
    conn.execute("INSERT INTO mcp_calls (key_id, tool, ts) VALUES (?, ?, ?)",
                 (key_id, tool, time.time()))
    conn.commit()
    conn.close()
    return True


# ---------------------------------------------------------------- board rendering for the AI

def render_svg(user_id):
    """A simple SVG snapshot of the board, so the AI can 'see' layout
    (strokes as polylines, text as <text>) without a screenshot round-trip."""
    objs = list_objects(user_id)
    comments = list_comments(user_id)
    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{BOARD_W}" '
             f'height="{BOARD_H}" viewBox="0 0 {BOARD_W} {BOARD_H}">',
             '<rect width="100%" height="100%" fill="white"/>']
    import html as _html
    for o in objs:
        d = o["data"]
        if o["kind"] == "stroke":
            pts = " ".join(f"{x},{y}" for x, y in d["points"])
            parts.append(f'<polyline points="{pts}" fill="none" stroke="{_html.escape(d["color"])}" '
                         f'stroke-width="{d["width"]}" stroke-linecap="round" stroke-linejoin="round"/>')
        else:
            parts.append(f'<text x="{d["x"]}" y="{d["y"]}" font-size="{d["size"]}" '
                         f'fill="{_html.escape(d["color"])}" font-family="sans-serif">'
                         f'{_html.escape(d["text"])}</text>')
    for c in comments:
        parts.append(f'<circle cx="{c["x"]}" cy="{c["y"]}" r="10" fill="#facc15" stroke="#a16207"/>'
                     f'<text x="{c["x"]}" y="{c["y"] + 4}" font-size="12" text-anchor="middle">!</text>')
    parts.append("</svg>")
    return "".join(parts)


def board_state(user_id):
    objs = list_objects(user_id)
    comments = list_comments(user_id)
    return {"board": {"width": BOARD_W, "height": BOARD_H,
                      "object_count": len(objs), "comment_count": len(comments)},
            "objects": objs, "comments": comments}


# ---------------------------------------------------------------- OAuth 2.0 (for Gemini web app)
# RFC 7591 Dynamic Client Registration, RFC 7636 PKCE (S256 only),
# RFC 6749 authorization code + refresh_token, RFC 7009 revocation.
# Same reason as StudyMCP: the Gemini web app (gemini.google.com) connects
# Custom apps over OAuth, not a Bearer API key, and only over public HTTPS.
# Gemini CLI and LM Studio keep using the canvas_sk_... Bearer key.
# Raw tokens / secrets / codes are stored only as SHA256 hashes.
# Each OAuth access token is backed by a real api_keys row, so the existing
# rate-limit / activity machinery works unchanged. Scope is always the
# user's own board — there is only one board per user, so no picker.

OAUTH_ACCESS_TTL_SECONDS = 7200  # 2h
OAUTH_REFRESH_TTL_DAYS = 7
OAUTH_CODE_TTL_SECONDS = 600  # 10 min


def _pkce_s256(verifier):
    import base64
    digest = hashlib.sha256(verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def _valid_redirect_uri(uri):
    from urllib.parse import urlparse
    try:
        p = urlparse(uri or "")
    except Exception:
        return False
    if not p.scheme or not p.netloc:
        return False
    host = (p.hostname or "").lower()
    if p.scheme == "https":
        return True
    return p.scheme == "http" and host in ("localhost", "127.0.0.1", "::1")


def register_oauth_client(data):
    redirect_uris = data.get("redirect_uris") or []
    if not isinstance(redirect_uris, list) or not redirect_uris:
        raise ValueError("redirect_uris is required — at least one redirect URI.")
    for uri in redirect_uris:
        if not isinstance(uri, str) or not _valid_redirect_uri(uri):
            raise ValueError(f"redirect_uri not allowed: {uri} — use https, or http://localhost for loopback clients.")
    grant_types = data.get("grant_types") or ["authorization_code", "refresh_token"]
    response_types = data.get("response_types") or ["code"]
    if "authorization_code" not in grant_types or "code" not in response_types:
        raise ValueError("Only grant_types=[authorization_code, refresh_token] and response_types=[code].")
    auth_method = data.get("token_endpoint_auth_method") or "none"
    if auth_method not in ("none", "client_secret_post", "client_secret_basic"):
        raise ValueError("token_endpoint_auth_method must be none, client_secret_post or client_secret_basic.")
    client_id = "oauth_client_" + secrets.token_hex(12)
    secret_raw, secret_hash = None, None
    if auth_method != "none":
        secret_raw = secrets.token_urlsafe(32)
        secret_hash = _sha256(secret_raw)
    rat_raw = "oauth_rat_" + secrets.token_urlsafe(32)
    conn = _connect()
    cur = conn.execute(
        "INSERT INTO oauth_clients (client_id, client_secret_hash,"
        " registration_access_token_hash, client_name, redirect_uris, grant_types,"
        " response_types, token_endpoint_auth_method, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (client_id, secret_hash, _sha256(rat_raw),
         str(data.get("client_name") or "")[:200],
         json.dumps(redirect_uris), json.dumps(grant_types),
         json.dumps(response_types), auth_method, now_iso()))
    conn.commit()
    cid = cur.lastrowid
    conn.close()
    return ({"id": cid, "client_id": client_id, "client_name": data.get("client_name") or "",
             "redirect_uris": redirect_uris, "grant_types": grant_types,
             "response_types": response_types,
             "token_endpoint_auth_method": auth_method}, secret_raw, rat_raw)


def get_oauth_client(client_id):
    conn = _connect()
    row = conn.execute("SELECT * FROM oauth_clients WHERE client_id = ?",
                       (client_id,)).fetchone()
    conn.close()
    return _row(row)


def authenticate_oauth_client(client_id, secret=None, via=""):
    client = get_oauth_client(client_id) if client_id else None
    if not client:
        return None
    method = client["token_endpoint_auth_method"]
    if method == "none":
        return client
    if not secret or not client["client_secret_hash"]:
        return None
    if via == "basic" and method != "client_secret_basic":
        return None
    if via == "post" and method != "client_secret_post":
        return None
    if via not in ("basic", "post"):
        return None
    if hmac.compare_digest(_sha256(secret), client["client_secret_hash"]):
        return client
    return None


def create_oauth_authorization(user_id, client_id, client_name, scope="read comment reset"):
    conn = _connect()
    cur = conn.execute(
        "INSERT INTO oauth_authorizations (user_id, client_id, client_name, scope, created_at)"
        " VALUES (?, ?, ?, ?, ?)",
        (user_id, client_id, client_name or "", scope, now_iso()))
    conn.commit()
    aid = cur.lastrowid
    conn.close()
    return aid


def create_authorization_code(authorization_id, client_id, user_id,
                              redirect_uri, code_challenge, scope="read comment reset"):
    raw = secrets.token_urlsafe(32)
    conn = _connect()
    conn.execute(
        "INSERT INTO oauth_authorization_codes (code_hash, authorization_id, client_id,"
        " user_id, redirect_uri, code_challenge, code_challenge_method,"
        " scope, expires_at, created_at) VALUES (?, ?, ?, ?, ?, ?, 'S256', ?, ?, ?)",
        (_sha256(raw), authorization_id, client_id, user_id,
         redirect_uri, code_challenge, scope, time.time() + OAUTH_CODE_TTL_SECONDS, now_iso()))
    conn.commit()
    conn.close()
    return raw


def _create_oauth_api_key_row(user_id, expires_at):
    """Backing api_keys row for an OAuth access token. Its hash is synthetic
    internal — never shown, never a real key."""
    conn = _connect()
    cur = conn.execute(
        "INSERT INTO api_keys (user_id, key_hash, key_prefix, scopes, expires_at, created_at)"
        " VALUES (?, ?, 'oauth_', 'read comment reset', ?, ?)",
        (user_id, _sha256("oauth-key:" + secrets.token_hex(16)), expires_at, now_iso()))
    conn.commit()
    kid = cur.lastrowid
    conn.close()
    return kid


def issue_oauth_tokens(authorization_id, user_id, client_id, scope="read comment reset"):
    access_raw = "oauth_" + secrets.token_urlsafe(32)
    refresh_raw = "oauth_rt_" + secrets.token_urlsafe(32)
    access_exp = time.time() + OAUTH_ACCESS_TTL_SECONDS
    refresh_exp = time.time() + OAUTH_REFRESH_TTL_DAYS * 86400
    api_key_id = _create_oauth_api_key_row(user_id, access_exp)
    conn = _connect()
    cur = conn.execute(
        "INSERT INTO oauth_access_tokens (token_hash, token_prefix, authorization_id,"
        " api_key_id, user_id, client_id, scope, expires_at, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (_sha256(access_raw), access_raw[:12], authorization_id, api_key_id,
         user_id, client_id, scope, access_exp, now_iso()))
    access_id = cur.lastrowid
    conn.execute(
        "INSERT INTO oauth_refresh_tokens (token_hash, token_prefix, authorization_id,"
        " access_token_id, user_id, client_id, scope, expires_at, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (_sha256(refresh_raw), refresh_raw[:15], authorization_id, access_id,
         user_id, client_id, scope, refresh_exp, now_iso()))
    conn.execute("UPDATE oauth_authorizations SET last_used_at = ? WHERE id = ?",
                 (time.time(), authorization_id))
    conn.commit()
    conn.close()
    return {"access_token": access_raw, "refresh_token": refresh_raw,
            "token_type": "Bearer", "expires_in": OAUTH_ACCESS_TTL_SECONDS,
            "scope": scope, "_access_token_id": access_id}


def consume_authorization_code(code_raw, client_id, redirect_uri, code_verifier):
    conn = _connect()
    row = conn.execute(
        "SELECT * FROM oauth_authorization_codes WHERE code_hash = ?",
        (_sha256(code_raw or ""),)).fetchone()
    if not row:
        conn.close()
        raise ValueError("invalid_grant")
    row = _row(row)
    if row["used_at"] is not None or row["expires_at"] < time.time():
        conn.close()
        raise ValueError("invalid_grant")
    if row["client_id"] != client_id or row["redirect_uri"] != redirect_uri:
        conn.close()
        raise ValueError("invalid_grant")
    if _pkce_s256(code_verifier or "") != row["code_challenge"]:
        conn.close()
        raise ValueError("invalid_grant")
    conn.execute("UPDATE oauth_authorization_codes SET used_at = ? WHERE id = ?",
                 (time.time(), row["id"]))
    conn.commit()
    conn.close()
    return row


def verify_oauth_access_token(raw):
    """Returns the backing api_keys row for a valid OAuth access token, or None."""
    if not raw or not raw.startswith("oauth_") or raw.startswith("oauth_rt_"):
        return None
    conn = _connect()
    row = conn.execute(
        "SELECT * FROM oauth_access_tokens WHERE token_hash = ?",
        (_sha256(raw),)).fetchone()
    if not row:
        conn.close()
        return None
    row = _row(row)
    if row["revoked_at"] is not None or row["expires_at"] < time.time():
        conn.close()
        return None
    auth = conn.execute(
        "SELECT revoked_at FROM oauth_authorizations WHERE id = ?",
        (row["authorization_id"],)).fetchone()
    if auth and auth["revoked_at"] is not None:
        conn.close()
        return None
    key_row = conn.execute("SELECT * FROM api_keys WHERE id = ?",
                           (row["api_key_id"],)).fetchone()
    if not key_row or key_row["revoked_at"] is not None:
        conn.close()
        return None
    conn.execute("UPDATE oauth_authorizations SET last_used_at = ? WHERE id = ?",
                 (time.time(), row["authorization_id"]))
    conn.commit()
    conn.close()
    return _row(key_row)


def verify_mcp_token(raw):
    """Unified /mcp auth: canvas_sk_... keys AND OAuth access tokens."""
    if not raw:
        return None
    if raw.startswith("canvas_sk_"):
        return verify_api_key(raw)
    if raw.startswith("oauth_"):
        return verify_oauth_access_token(raw)
    return None


def rotate_refresh_token(refresh_raw, client_id):
    conn = _connect()
    row = conn.execute(
        "SELECT * FROM oauth_refresh_tokens WHERE token_hash = ?",
        (_sha256(refresh_raw or ""),)).fetchone()
    if not row:
        conn.close()
        raise ValueError("invalid_grant")
    row = _row(row)
    if (row["used_at"] is not None or row["revoked_at"] is not None
            or row["expires_at"] < time.time() or row["client_id"] != client_id):
        conn.close()
        raise ValueError("invalid_grant")
    auth = conn.execute(
        "SELECT revoked_at FROM oauth_authorizations WHERE id = ?",
        (row["authorization_id"],)).fetchone()
    if auth and auth["revoked_at"] is not None:
        conn.close()
        raise ValueError("invalid_grant")
    conn.execute("UPDATE oauth_refresh_tokens SET used_at = ?, revoked_at = ? WHERE id = ?",
                 (time.time(), time.time(), row["id"]))
    if row["access_token_id"]:
        conn.execute("UPDATE oauth_access_tokens SET revoked_at = ? WHERE id = ?",
                     (time.time(), row["access_token_id"]))
        old = conn.execute(
            "SELECT api_key_id FROM oauth_access_tokens WHERE id = ?",
            (row["access_token_id"],)).fetchone()
        if old and old["api_key_id"]:
            conn.execute("UPDATE api_keys SET revoked_at = ? WHERE id = ?",
                         (time.time(), old["api_key_id"]))
    conn.commit()
    conn.close()
    return issue_oauth_tokens(row["authorization_id"], row["user_id"],
                              row["client_id"], row["scope"])


def revoke_oauth_token(raw, hint=None):
    if not raw:
        return False
    digest = _sha256(raw)
    conn = _connect()
    found = False
    for table in ("oauth_access_tokens", "oauth_refresh_tokens"):
        row = conn.execute(f"SELECT * FROM {table} WHERE token_hash = ?",
                           (digest,)).fetchone()
        if row:
            found = True
            conn.execute(f"UPDATE {table} SET revoked_at = ? WHERE id = ?",
                         (time.time(), row["id"]))
            if table == "oauth_refresh_tokens" and row["access_token_id"]:
                conn.execute("UPDATE oauth_access_tokens SET revoked_at = ? WHERE id = ?",
                             (time.time(), row["access_token_id"]))
            if table == "oauth_access_tokens" and row["api_key_id"]:
                conn.execute("UPDATE api_keys SET revoked_at = ? WHERE id = ?",
                             (time.time(), row["api_key_id"]))
    conn.commit()
    conn.close()
    return found


def list_oauth_authorizations(user_id):
    conn = _connect()
    rows = [_row(r) for r in conn.execute(
        "SELECT * FROM oauth_authorizations WHERE user_id = ? ORDER BY created_at DESC",
        (user_id,)).fetchall()]
    conn.close()
    for r in rows:
        r["active"] = r["revoked_at"] is None
    return rows


def revoke_oauth_authorization(user_id, authorization_id):
    conn = _connect()
    row = conn.execute(
        "SELECT * FROM oauth_authorizations WHERE id = ? AND user_id = ?",
        (authorization_id, user_id)).fetchone()
    if not row:
        conn.close()
        return False
    conn.execute("UPDATE oauth_authorizations SET revoked_at = ? WHERE id = ?",
                 (time.time(), authorization_id))
    conn.execute("UPDATE oauth_access_tokens SET revoked_at = ? WHERE authorization_id = ?",
                 (time.time(), authorization_id))
    conn.execute("UPDATE oauth_refresh_tokens SET revoked_at = ? WHERE authorization_id = ?",
                 (time.time(), authorization_id))
    key_ids = conn.execute(
        "SELECT api_key_id FROM oauth_access_tokens WHERE authorization_id = ?",
        (authorization_id,)).fetchall()
    for k in key_ids:
        if k["api_key_id"]:
            conn.execute("UPDATE api_keys SET revoked_at = ? WHERE id = ?",
                         (time.time(), k["api_key_id"]))
    conn.commit()
    conn.close()
    return True


# ---------------------------------------------------------------- MCP tools

def _summary(text, result):
    return {"summary": text, "result": result}


def tool_get_whiteboard(key, args):
    uid = key["user_id"]
    state = board_state(uid)
    state["svg"] = render_svg(uid)
    lines = [f"Whiteboard {BOARD_W}×{BOARD_H}: {state['board']['object_count']} object(s), "
             f"{state['board']['comment_count']} comment(s)."]
    for o in state["objects"]:
        if o["kind"] == "text":
            lines.append(f"- text #{o['id']} at ({o['data']['x']:.0f},{o['data']['y']:.0f}): "
                         f"{o['data']['text']!r}")
        else:
            pts = o["data"]["points"]
            lines.append(f"- stroke #{o['id']}: {len(pts)} point(s), "
                         f"from ({pts[0][0]:.0f},{pts[0][1]:.0f}) to ({pts[-1][0]:.0f},{pts[-1][1]:.0f})")
    for c in state["comments"]:
        lines.append(f"- comment #{c['id']} at ({c['x']:.0f},{c['y']:.0f})"
                     + (f" on object #{c['target_object_id']}" if c["target_object_id"] else "")
                     + f": {c['text']!r}")
    return _summary("\n".join(lines), state)


def tool_add_comment(key, args):
    uid = key["user_id"]
    try:
        cid = add_comment(uid, args.get("x"), args.get("y"), args.get("text") or "",
                          args.get("target_object_id"), author="ai")
    except (ValueError, TypeError) as e:
        return {"error": str(e)}
    record_activity(uid, f"AI added comment #{cid}", key["id"])
    return _summary(f"Comment #{cid} added at ({args.get('x')},{args.get('y')}). "
                    "The user can remove it in the web UI.",
                    {"comment_id": cid})


def tool_remove_comment(key, args):
    uid = key["user_id"]
    cid = args.get("comment_id")
    if not isinstance(cid, int):
        return {"error": "comment_id (integer) is required."}
    if not delete_comment(uid, cid):
        return {"error": f"No comment #{cid} on your board."}
    record_activity(uid, f"AI removed comment #{cid}", key["id"])
    return _summary(f"Comment #{cid} removed.", {"comment_id": cid})


def tool_reset_whiteboard(key, args):
    if args.get("confirm") is not True:
        return {"error": "Reset needs confirm=true — this clears every object and comment."}
    uid = key["user_id"]
    counts = reset_board(uid)
    record_activity(uid, f"AI reset the whiteboard "
                    f"({counts['objects_removed']} objects, {counts['comments_removed']} comments)",
                    key["id"])
    return _summary(f"Whiteboard reset: {counts['objects_removed']} object(s) and "
                    f"{counts['comments_removed']} comment(s) removed.", counts)


MCP_TOOLS = [
    ("canvas_get_whiteboard", "See the user's whiteboard: every object (strokes and text) and every comment, plus an SVG snapshot.",
     {"type": "object", "properties": {}, "required": []}, tool_get_whiteboard),
    ("canvas_add_comment", "Add a comment pinned to a spot on the whiteboard, optionally attached to an object. The user can remove it in the web UI.",
     {"type": "object",
      "properties": {"x": {"type": "number", "description": "x in 0–2000"},
                     "y": {"type": "number", "description": "y in 0–1200"},
                     "text": {"type": "string"},
                     "target_object_id": {"type": "integer"}},
      "required": ["x", "y", "text"]}, tool_add_comment),
    ("canvas_remove_comment", "Remove one comment from the whiteboard by its id.",
     {"type": "object", "properties": {"comment_id": {"type": "integer"}}, "required": ["comment_id"]},
     tool_remove_comment),
    ("canvas_reset_whiteboard", "Clear the whole whiteboard — every object and comment. Requires confirm=true.",
     {"type": "object", "properties": {"confirm": {"type": "boolean"}}, "required": ["confirm"]},
     tool_reset_whiteboard),
]

MCP_PROMPTS = [
    {"name": "review-whiteboard", "description": "Look at the whiteboard and comment on what's there — what's right, what's wrong, what's missing.",
     "arguments": []},
    {"name": "summarise-whiteboard", "description": "Summarise what's on the whiteboard in a few lines.",
     "arguments": []},
]

PROMPT_TEXT = {
    "review-whiteboard": "Read the whiteboard with canvas_get_whiteboard, then add a comment (canvas_add_comment) next to anything that looks wrong or unclear, and tell the user what you found.",
    "summarise-whiteboard": "Read the whiteboard with canvas_get_whiteboard and summarise it briefly: what objects and comments are there, in reading order.",
}


# ---------------------------------------------------------------- CLI (admin)

if __name__ == "__main__":
    import sys
    # Usage: python core.py delete-user <email>
    # (inside the container: docker exec canvas-mcp python /app/core.py
    #  delete-user demo@example.com)
    if len(sys.argv) == 3 and sys.argv[1] == "delete-user":
        init_db()
        print("deleted" if delete_user(sys.argv[2]) else "no such user")
    else:
        print("usage: python core.py delete-user <email>", file=sys.stderr)
        sys.exit(2)
