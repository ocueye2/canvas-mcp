# Canvas MCP v0.2 — one whiteboard, your AI can see it

A Flask web app + MCP server. Log in, get **one whiteboard** (2000×1200):
draw strokes, place text, erase. Mint a key, link your AI to your account,
and the AI can see the board, pin comments to spots on it, and reset it.
You can remove any comment in the web UI.

Same proven shape as StudyMCP: Flask, SQLite, `canvas_sk_...` Bearer keys
stored only as SHA256 hashes, MCP remote HTTP (JSON-RPC 2.0, `2025-06-18`),
plus OAuth 2.0 for the Gemini web app.

## Run it (Docker — the intended way)

```bash
cp .env.example .env        # set a real SECRET_KEY
docker compose up -d --build
```

Then open **http://&lt;host&gt;:8099**

- First account: register on the login page, or use the seeded demo account
  **demo@example.com / demo1234**. Set `SEED_DEMO=0` in `.env` to skip seeding.
- Data lives in `./data` (SQLite) — that volume is the whole state.
- Port 8099 (StudyMCP is 8098, so they can run side by side).

## Run it without Docker

```bash
pip install -r requirements.txt
python app.py          # http://127.0.0.1:8099 (dev only — gunicorn in prod)
```

## Production checklist

v0.2 is prod-ready in this order:

1. **Secrets:** `cp .env.example .env`, then generate the key —
   `sed -i "s/^SECRET_KEY=.*/SECRET_KEY=$(openssl rand -hex 32)/" .env`.
   With `ENV=production` (the default in the image) the container **refuses
   to start** without a real `SECRET_KEY`. Keep it stable across restarts
   (changing it logs everyone out) and never commit `.env` (gitignored).
2. **First run:** create your account on the login page (the Register
   button). The **first account is always allowed**, even with
   `ALLOW_REGISTRATION=false`, so you can never lock yourself out. Then
   set `ALLOW_REGISTRATION=false` + `SEED_DEMO=0` and restart. The demo
   account (`demo@example.com` / `demo1234`) is seeded only on a fresh,
   empty database and never comes back once deleted — remove it with:
   `docker exec canvas-mcp python /app/core.py delete-user demo@example.com`
3. **HTTPS:** the container serves plain HTTP on :8099. Terminate TLS in
   front of it (reverse proxy / Cloudflare tunnel) and set
   `PUBLIC_URL=https://<your-host>` in `.env` — that also turns on Secure
   session cookies and makes OAuth discovery return `https://` URLs (the
   Gemini web app requires this).
4. **Deploy:** `docker compose -f docker-compose.ghcr.yml up -d` pulls
   `ghcr.io/ocueye2/canvas-mcp:v0.2.2`. It runs under gunicorn (2 workers,
   4 threads), as a non-root user, with a `/health` healthcheck, log
   rotation (10 MB × 3) and 1 CPU / 512 MB limits.
5. **Back up `./data`** (the whole state is one SQLite file, `canvas.db`).
   Copy it while the container is stopped, or snapshot the volume.
6. **Update:** `docker compose -f docker-compose.ghcr.yml pull && docker compose -f docker-compose.ghcr.yml up -d`.
   New releases are tagged `vX.Y.Z` on GitHub; the workflow publishes the
   image to GHCR on tags.

What prod hardening is in the code: pinned dependencies, gunicorn, non-root
user, `.dockerignore`, healthcheck, security headers (nosniff, SAMEORIGIN
frame, CSP), HttpOnly + SameSite=Lax session cookies (Secure when
`PUBLIC_URL` is https), 7-day sessions, 1 MB request cap, 120 MCP
calls/hour/key, and the fail-fast `SECRET_KEY` check above. Tests cover the
headers and the fail-fast behaviour (22 tests total).

v0.2.2 note: two account fixes. (1) The demo account used to re-seed on
every restart while `SEED_DEMO=1`, and the login page advertised it forever.
Now it seeds once, only on an empty database, never returns after deletion,
and the login hint only shows while the demo account actually exists.
(2) `ALLOW_REGISTRATION=false` used to lock you out of creating your own
account, leaving demo as the only user. Now the first account on an empty
server is always allowed; registration closes only once a user exists.
Delete any user (and their board, comments, keys and OAuth links) with
`python core.py delete-user <email>` — inside the container:
`docker exec canvas-mcp python /app/core.py delete-user demo@example.com`.

v0.2.1 note: v0.2.0's non-root user could not write to a host-owned `./data`
volume, so workers died on `sqlite3.OperationalError: unable to open database
file`. v0.2.1 adds `entrypoint.py`: the container starts as root only long
enough to chown the data dir (and any existing `canvas.db`) to `app`, then
drops to `app` before gunicorn starts. Existing data is preserved — just
recreate the container with the new image.

## The 30-second flow

1. Log in. Your whiteboard is empty except for the demo text/stroke.
2. Draw with the pen, click with the Text tool to place text, Eraser deletes
   the object you click, Undo removes the last object, Reset clears all.
3. **Connect AI** → mint a key (`canvas_sk_…`, shown once, Copy it).
   Default 2h; 24h / until revoked. One active key per user — a new one
   revokes the old.
4. Paste the key into your MCP client as a Bearer token at
   `POST http://<host>:8099/mcp`. The AI sees **only your board**.
5. Ask it to review the board. Its comments appear as yellow pins — click
   one to read it, ✕ to remove it.

## MCP tools (4, all board-scoped)

- `canvas_get_whiteboard` — every object (strokes + text) and comment, plus
  an SVG snapshot of the board so the AI can see the layout.
- `canvas_add_comment` — pin a comment to (x, y), optionally on an object id.
  The user can remove it in the web UI.
- `canvas_remove_comment` — remove one comment by id.
- `canvas_reset_whiteboard` — clear every object and comment. Needs
  `confirm=true` — the only destructive MCP tool.

Prompts: `/review-whiteboard`, `/summarise-whiteboard`.

Example (curl):

```bash
KEY=canvas_sk_...
curl -X POST http://localhost:8099/mcp -H "Authorization: Bearer $KEY" \
  -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/call",
       "params":{"name":"canvas_get_whiteboard","arguments":{}}}'
```

### Local stdio instead (official MCP SDK)

```bash
CANVAS_API_KEY=canvas_sk_... python mcp_stdio.py
```

## Adding it to Gemini

There are two Gemini paths, and they need different things:

### Gemini CLI — Bearer key (easiest, works on localhost)

Mint a key in the web UI first, then either run this once:

```bash
gemini mcp add --transport http --scope user \
  -H "Authorization: Bearer canvas_sk_..." \
  canvas-mcp http://localhost:8099/mcp
```

or add it to `~/.gemini/settings.json`:

```json
{
  "mcpServers": {
    "canvas-mcp": {
      "httpUrl": "http://localhost:8099/mcp",
      "headers": { "Authorization": "Bearer canvas_sk_..." }
    }
  }
}
```

Note `httpUrl`, not `url` — that's the Gemini CLI field. No OAuth needed
here; the CLI accepts a custom `Authorization` header.

### Gemini web app (gemini.google.com) — OAuth, public HTTPS required

The web app does **not** accept a Bearer key: its Custom apps connect over
OAuth, and Google's cloud cannot reach `localhost` / plain `http`. Canvas MCP
therefore also runs a small OAuth 2.0 authorization server (stdlib only —
no new dependencies), and `/mcp` accepts **both** `canvas_sk_...` keys and
OAuth access tokens (`oauth_...`).

Endpoints (base URL = where Canvas MCP is served, e.g. `https://canvas.example.com`):

- `GET /.well-known/oauth-protected-resource/mcp` — protected-resource metadata
- `GET /.well-known/oauth-authorization-server` — issuer, authorize/token/
  register/revoke endpoints, `code` + `authorization_code`/`refresh_token`,
  PKCE `S256` only, client auth `none` / `client_secret_post` /
  `client_secret_basic`
- `POST /oauth/register` — Dynamic Client Registration (RFC 7591). Send
  `redirect_uris`, `client_name`, `token_endpoint_auth_method`. Returns
  `client_id` (+ `client_secret` once, for confidential clients). Redirect
  URIs must be `https`, except `http://localhost` / `http://127.0.0.1`
  loopback. Unauthenticated `/mcp` calls return HTTP 401 with a
  `WWW-Authenticate` header pointing at the protected-resource metadata.
- `GET /oauth/authorize` — authorization code flow with **PKCE S256 required**
  (no PKCE = rejected). If you are not logged in, it sends you to the web
  login and back. The consent page shows what the app gets — see your board,
  add comments, reset it — and nothing else: no other user's board, no
  account/settings access. Approve → 10-minute single-use code. Deny →
  redirect with `error=access_denied`. There is no folder picker: one board
  per user, so the scope is always that user's board.
- `POST /oauth/token` — `grant_type=authorization_code` (code + PKCE verifier
  + redirect URI + client auth) or `grant_type=refresh_token`. Returns
  `access_token` (`oauth_...`, 2h), `refresh_token` (7 days, **single-use
  rotation**: each refresh issues a new pair and revokes the old one),
  `token_type: Bearer`, `expires_in: 7200`, `scope`.
- `POST /oauth/revoke` — revoke one access or refresh token (RFC 7009).
- `GET /api/oauth/authorizations` / `DELETE /api/oauth/authorizations/<id>` —
  list / revoke connected apps in the web UI (Connect AI → Connected apps).
  Revoking an authorization kills all its tokens at once.

End to end, Gemini web app:

1. Expose Canvas MCP over **public HTTPS** — e.g. the Cloudflare tunnel.
   Set `PUBLIC_URL=https://canvas.carsonmayn.com` in `.env` so OAuth
   discovery returns `https://` URLs (ProxyFix also corrects this from
   `X-Forwarded-Proto` when the proxy sends it). Check it with
   `curl https://<your-host>/.well-known/oauth-authorization-server` —
   every URL in there must start with `https://`.
2. In the Gemini web app: **Settings → Connected Apps → Custom apps →
   Add a custom app**, paste `https://<your-host>/mcp`, click Next.
3. Gemini registers itself (DCR), then follows the OAuth sign-in: log in to
   Canvas MCP, approve on the consent page.
4. Gemini can now call the Canvas MCP tools on your board only. Revoke any
   time from Canvas MCP → Connect AI → Connected apps (OAuth), or by deleting
   the custom app in Gemini.

## GitHub — Docker build

`.github/workflows/docker-build.yml` runs the tests and builds the Docker
image on every push to main / PR, and on `v*` tags pushes
`ghcr.io/ocueye2/canvas-mcp:latest` + `:<tag>` to GHCR.

> Push that workflow file via the **GitHub web UI**, not the API — the Muse
> GitHub App integration gets a 403 on `.github/workflows/*` via the API.
> Everything else can go through the API as normal.

## Safety, by construction

- API keys and OAuth tokens/secrets/codes are stored only as SHA256 hashes
  and never logged; secrets are shown once at mint/registration.
- Keys are user-scoped: an AI can only ever see its own user's board.
- Rate limit 120 MCP calls/hour/key. Reset needs `confirm=true`.
- Redirect URIs must match exactly, authorization codes are single-use and
  bound to client + redirect URI + PKCE challenge, and OAuth tokens are
  board-scoped with the same rate limits and activity-feed logging as keys.

## Tests

```bash
pip install -r requirements.txt
python -m pytest tests/ -q
```

15 tests: board CRUD + validation, user removes a comment, MCP
get/add/reset (incl. reset needing confirm), per-user scoping + revoked
key → 401, tools/prompts listing, SVG snapshot, OAuth discovery, OAuth
end-to-end (DCR → login → authorize → token → `/mcp` with the OAuth token),
PKCE enforced + code single-use, refresh-token rotation + revoke, DCR
rejecting a non-loopback `http` redirect URI.

## What is NOT verified

- **Docker build is NOT verified.** The sandbox cannot run containers, so
  `docker compose up --build` has never been run here. The Dockerfile is
  standard `python:3.12-slim` + pip install + `python app.py`; the GitHub
  Actions workflow above runs the tests + build on push — check it goes
  green there.
- **No real MCP client end-to-end test.** The `/mcp` endpoint was exercised
  with direct JSON-RPC calls (curl + pytest) and the stdio server uses the
  official SDK — but not against Claude Desktop, Cursor, or any live client.
- **No real Gemini end-to-end test.** The OAuth flow was exercised end to
  end on a live local server (DCR → login → consent → code → token → `/mcp`
  tools/call → refresh rotation → revoke), but never against
  gemini.google.com — the sandbox cannot reach Google's cloud, and Gemini
  needs a public HTTPS URL. The first real Gemini connection may surface a
  quirk (e.g. the exact redirect URI / client auth method Gemini registers with).

## Layout

```
app.py            Flask app: web API + /mcp endpoint + OAuth 2.0
                  (discovery, DCR, authorize/consent, token, revoke)
core.py           DB, users, board objects/comments, API keys, MCP tools,
                  OAuth clients/codes/tokens/authorizations (hash-only)
mcp_stdio.py      Optional stdio MCP server (official MCP SDK)
static/           style.css, app.js (vanilla JS, no build step)
templates/        index.html
tests/            pytest suite (13 tests)
Dockerfile  docker-compose.yml  .env.example  requirements.txt
.github/workflows/docker-build.yml   tests + Docker build, GHCR on v* tags
data/             created at runtime: canvas.db (volume)
```
