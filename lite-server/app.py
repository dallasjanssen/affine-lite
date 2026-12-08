"""AFFiNE Lite: a single-user, SQLite-backed server for the AFFiNE apps.

Step 1 scope: sign in, create a workspace, sync notes.
Written from what the client sends and expects; no code from packages/backend.
"""

import asyncio
import base64
import contextlib
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import sqlite3
import time
import uuid
from http.cookies import SimpleCookie
from pathlib import Path
from urllib.parse import quote, urlencode

import ai
import httpx
import socketio
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from pycrdt import Array, Doc, Map

log = logging.getLogger("affine-lite")
logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

ROOT = Path(__file__).resolve().parent.parent
DATA = Path(os.getenv("LITE_DATA", Path(__file__).parent / "data"))
WEB = Path(os.getenv("LITE_WEB", ROOT / "packages/frontend/apps/web/dist"))
EMAIL = os.environ["LITE_EMAIL"].strip().lower()
PASSWORD = os.environ["LITE_PASSWORD"]
SECURE_COOKIE = os.getenv("LITE_SECURE_COOKIE", "1") == "1"
VERSION = os.getenv("LITE_VERSION") or json.loads(
    (ROOT / "package.json").read_text()
)["version"]

COOKIE = "lite_session"
SESSION_SECONDS = 90 * 24 * 3600
USER_ID = str(uuid.uuid5(uuid.NAMESPACE_URL, f"affine-lite:{EMAIL}"))
USER = {
    "id": USER_ID,
    "name": EMAIL.split("@")[0],
    "email": EMAIL,
    "emailVerified": True,
    "avatarUrl": None,
    "hasPassword": True,
    "features": [],
}

WORKSPACE_PERMISSIONS = """Administrators_Manage Blobs_Manage Blobs_Upload Copilot
CreateDoc Delete Organize_Read Payment_Manage Properties_Create Properties_Delete
Properties_Read Properties_Update Read Settings_Read Settings_Update Sync
TransferOwner Users_Manage Users_Read""".split()
DOC_PERMISSIONS = """Analytics_Read Analytics_Viewers_Read Comments_Create
Comments_Moderate Comments_Read Copy Delete Duplicate History_Read Preview
Properties_Read Properties_Update Publish Read Restore TransferOwner Trash
Unpublish Update Users_Manage Users_Read""".split()
# Features this server does not provide are reported as not permitted.
DENIED = {
    "Workspace_Administrators_Manage", "Workspace_Payment_Manage",
    "Workspace_TransferOwner", "Workspace_Users_Manage",
    "Doc_TransferOwner", "Doc_Users_Manage",
}


if not ai.ENABLED:
    DENIED.add("Workspace_Copilot")


def permissions(prefix, names):
    return {f"{prefix}_{n}": f"{prefix}_{n}" not in DENIED for n in names}


# ---------------------------------------------------------------- storage

DATA.mkdir(parents=True, exist_ok=True)
db = sqlite3.connect(DATA / "affine.db", isolation_level=None)
db.executescript(
    """
    PRAGMA journal_mode=WAL;
    PRAGMA synchronous=NORMAL;
    CREATE TABLE IF NOT EXISTS sessions(
      token_hash TEXT PRIMARY KEY, expires_at INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS app_sessions(
      id TEXT PRIMARY KEY, installation TEXT NOT NULL,
      access_hash TEXT NOT NULL, access_expires INTEGER NOT NULL,
      refresh_hash TEXT NOT NULL, previous_hash TEXT, attempt TEXT,
      refresh_expires INTEGER NOT NULL, absolute_expires INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS workspaces(
      id TEXT PRIMARY KEY, created_at INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS docs(
      space_type TEXT NOT NULL, space_id TEXT NOT NULL, doc_id TEXT NOT NULL,
      state BLOB NOT NULL, updated_at INTEGER NOT NULL, trashed_at INTEGER,
      PRIMARY KEY(space_type, space_id, doc_id));
    CREATE TABLE IF NOT EXISTS blobs(
      workspace_id TEXT NOT NULL, key TEXT NOT NULL, mime TEXT NOT NULL,
      size INTEGER NOT NULL, created_at INTEGER NOT NULL, deleted INTEGER NOT NULL DEFAULT 0,
      PRIMARY KEY(workspace_id, key));
    CREATE TABLE IF NOT EXISTS published(
      workspace_id TEXT NOT NULL, doc_id TEXT NOT NULL, mode TEXT NOT NULL,
      PRIMARY KEY(workspace_id, doc_id));
    """
)

# Older databases lack the columns the device list needs.
for _col, _type in (("platform", "TEXT"), ("device_name", "TEXT"), ("app_version", "TEXT"),
                    ("created_at", "INTEGER"), ("last_seen", "INTEGER")):
    try:
        db.execute(f"ALTER TABLE app_sessions ADD COLUMN {_col} {_type}")
    except sqlite3.OperationalError:
        pass  # already there

_last_ts = 0


def now_ms():
    """Strictly increasing, so two quick saves never share a clock value."""
    global _last_ts
    _last_ts = max(int(time.time() * 1000), _last_ts + 1)
    return _last_ts


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def load_row(space_type, space_id, doc_id):
    return db.execute(
        "SELECT state, updated_at FROM docs WHERE space_type=? AND space_id=? AND doc_id=?",
        (space_type, space_id, doc_id),
    ).fetchone()


def merge_update(space_type, space_id, doc_id, update: bytes):
    """Fold an update into the one stored state per doc (no growing update log)."""
    row = load_row(space_type, space_id, doc_id)
    doc = Doc()
    if row:
        doc.apply_update(row[0])
    doc.apply_update(update)
    ts = now_ms()
    db.execute(
        """INSERT INTO docs(space_type, space_id, doc_id, state, updated_at)
           VALUES(?,?,?,?,?)
           ON CONFLICT(space_type, space_id, doc_id)
           DO UPDATE SET state=excluded.state, updated_at=excluded.updated_at""",
        (space_type, space_id, doc_id, doc.get_update(), ts),
    )
    if space_type == "workspace" and doc_id == space_id:
        drop_unlisted_shares(space_id)
    return ts, row is None


# ---------------------------------------------------------------- files


def blob_path(workspace_id, key):
    """Hashed names, so client-supplied ids never become paths."""
    digest = lambda value: hashlib.sha256(value.encode()).hexdigest()
    return DATA / "blobs" / digest(workspace_id) / digest(key)


def iso(ts):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts / 1000))


def list_blobs(workspace_id):
    rows = db.execute(
        """SELECT key, mime, size, created_at FROM blobs
           WHERE workspace_id=? AND deleted=0 ORDER BY key""",
        (workspace_id,),
    ).fetchall()
    return [{"key": k, "mime": m, "size": s, "createdAt": iso(t)} for k, m, s, t in rows]


# ---------------------------------------------------------------- sessions


def token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def valid_session(token):
    if not token:
        return False
    row = db.execute(
        "SELECT 1 FROM sessions WHERE token_hash=? AND expires_at>?",
        (token_hash(token), int(time.time())),
    ).fetchone()
    return row is not None


# The desktop and phone apps hold tokens instead of a cookie: a short-lived
# access token and a refresh token that is replaced each time it is used.

ACCESS_SECONDS = 3600
REFRESH_SECONDS = 90 * 24 * 3600
ABSOLUTE_SECONDS = 365 * 24 * 3600
exchange_codes = {}  # one-time code -> expiry

# Logins made before the device list existed have no details. Estimate when they
# were created and last used from their expiry times.
db.execute("""UPDATE app_sessions SET created_at=absolute_expires-?,
              last_seen=refresh_expires-? WHERE created_at IS NULL""",
           (ABSOLUTE_SECONDS, REFRESH_SECONDS))


def app_hash(token):
    # Keyed with the password, so changing it signs every app out.
    return hmac.new(PASSWORD.encode(), token.encode(), hashlib.sha256).hexdigest()


def derive(token, label):
    return hmac.new(token.encode(), label.encode(), hashlib.sha256).hexdigest()


def bearer(request: Request):
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    return token.strip() if scheme.lower() == "bearer" else ""


def access_problem(token):
    """None if the access token is good, otherwise the code the apps act on."""
    row = db.execute(
        "SELECT access_expires FROM app_sessions WHERE access_hash=?",
        (app_hash(token),),
    ).fetchone()
    if not row:
        return "ACCESS_TOKEN_INVALID"
    return "ACCESS_TOKEN_EXPIRED" if row[0] <= time.time() else None


def token_response(session_id, refresh_token, refresh_expires, absolute_expires):
    return {
        "tokenType": "Bearer",
        "accessToken": derive(refresh_token, "access"),
        "expiresIn": ACCESS_SECONDS,
        "refreshToken": refresh_token,
        "refreshExpiresAt": iso(refresh_expires * 1000),
        "session": {"id": session_id, "absoluteExpiresAt": iso(absolute_expires * 1000)},
    }


def signed_in(request: Request):
    token = bearer(request)
    if token:
        return access_problem(token) is None
    return valid_session(request.cookies.get(COOKIE))


def error(status, name, message):
    return JSONResponse(
        {"status": status, "code": name, "type": name, "name": name, "message": message},
        status_code=status,
    )


# ---------------------------------------------------------------- HTTP

api = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
sign_in_lock = asyncio.Lock()

# Pages inside the official apps. They call this server from another origin.
APP_ORIGINS = {"assets://.", "assets://another-host", "https://localhost"}
# These carry their own proof, so a stale access token must not block them.
NO_BEARER_CHECK = {
    "/api/auth/preflight", "/api/auth/sign-in", "/api/auth/session/exchange",
    "/api/auth/session/refresh", "/api/auth/session/revoke",
}


@api.middleware("http")
async def apps(request: Request, call_next):
    origin = request.headers.get("origin")
    cors = {}
    if origin in APP_ORIGINS:
        cors = {"access-control-allow-origin": origin,
                "access-control-allow-credentials": "true", "vary": "Origin"}
        if request.method == "OPTIONS":
            return Response(status_code=204, headers=cors | {
                "access-control-allow-methods": "GET, HEAD, POST, PUT, DELETE, OPTIONS",
                "access-control-allow-headers":
                    request.headers.get("access-control-request-headers", ""),
                "access-control-max-age": "600"})
    token = bearer(request)
    problem = token and request.url.path not in NO_BEARER_CHECK and access_problem(token)
    response = error(401, problem, "Sign in again.") if problem else await call_next(request)
    response.headers.update(cors)
    return response


@api.get("/info")
@api.get("/api/info")
async def info():
    return {"compatibility": VERSION, "type": "selfhosted", "message": "AFFiNE Lite"}


@api.post("/api/auth/preflight")
async def preflight():
    # Same answer for every address, so it does not reveal the account.
    return {
        "registered": True,
        "methods": {
            "password": {"available": True},
            "magicLink": {"available": False},
            "oauth": {"available": False, "providers": []},
            "passkey": {"available": False, "discoverable": False},
        },
    }


@api.post("/api/auth/sign-in")
async def sign_in(request: Request):
    body = await request.json()
    email = str(body.get("email", "")).strip().lower()
    password = str(body.get("password", ""))
    ok = hmac.compare_digest(email.encode(), EMAIL.encode()) & hmac.compare_digest(
        password.encode(), PASSWORD.encode()
    )
    if not ok:
        async with sign_in_lock:  # one failed guess per second, server-wide
            await asyncio.sleep(1)
        return error(401, "WRONG_SIGN_IN_CREDENTIALS", "Wrong email or password.")
    if request.headers.get("x-affine-client-kind") == "native":
        # No cookie: the app trades this code for tokens straight away.
        now = time.time()
        for old in [c for c, expiry in exchange_codes.items() if expiry <= now]:
            del exchange_codes[old]
        code = secrets.token_urlsafe(32)
        exchange_codes[code] = now + 60
        return USER | {"exchangeCode": code}
    token = secrets.token_urlsafe(32)
    db.execute("DELETE FROM sessions WHERE expires_at<=?", (int(time.time()),))
    db.execute(
        "INSERT INTO sessions VALUES(?,?)",
        (token_hash(token), int(time.time()) + SESSION_SECONDS),
    )
    response = JSONResponse(USER)
    response.set_cookie(
        COOKIE, token, max_age=SESSION_SECONDS, httponly=True,
        samesite="lax", secure=SECURE_COOKIE,
    )
    return response


@api.post("/api/auth/session/exchange")
async def exchange(request: Request):
    body = await request.json()
    if exchange_codes.pop(str(body.get("code", "")), 0) <= time.time():
        return error(401, "AUTH_SESSION_EXPIRED", "Sign in again.")
    now = int(time.time())
    installation = str(body.get("installationId", ""))[:100]
    db.execute("DELETE FROM app_sessions WHERE installation=? OR refresh_expires<=?",
               (installation, now))
    session_id, refresh_token = str(uuid.uuid4()), secrets.token_hex(32)
    refresh_expires, absolute = now + REFRESH_SECONDS, now + ABSOLUTE_SECONDS
    platform = str(body.get("platform", ""))
    platform = platform if platform in ("ios", "android", "electron") else "electron"
    db.execute(
        """INSERT INTO app_sessions(id, installation, access_hash, access_expires,
           refresh_hash, refresh_expires, absolute_expires, platform, device_name,
           app_version, created_at, last_seen) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
        (session_id, installation, app_hash(derive(refresh_token, "access")),
         now + ACCESS_SECONDS, app_hash(refresh_token), refresh_expires, absolute,
         platform, str(body.get("deviceName") or "")[:100] or None,
         str(body.get("appVersion") or "")[:50] or None, now, now))
    return token_response(session_id, refresh_token, refresh_expires, absolute)


@api.post("/api/auth/session/refresh")
async def refresh(request: Request):
    old = str((await request.json()).get("refreshToken", ""))
    attempt = request.headers.get("x-affine-refresh-attempt") or secrets.token_hex(16)
    old_hash, now = app_hash(old), int(time.time())
    row = db.execute(
        """SELECT id, refresh_hash, previous_hash, attempt, refresh_expires,
                  absolute_expires FROM app_sessions
           WHERE refresh_hash=? OR previous_hash=?""", (old_hash, old_hash)).fetchone()
    if not row:
        return error(401, "REFRESH_TOKEN_INVALID", "Sign in again.")
    session_id, current, previous, last_attempt, expires, absolute = row
    if expires <= now or absolute <= now:
        db.execute("DELETE FROM app_sessions WHERE id=?", (session_id,))
        return error(401, "AUTH_SESSION_EXPIRED", "Sign in again.")
    new = derive(old, "refresh:" + attempt)
    if old_hash == previous:
        # The same attempt again means the app missed the reply, so repeat it.
        # Anything else means an old token is being replayed.
        if attempt != last_attempt:
            db.execute("DELETE FROM app_sessions WHERE id=?", (session_id,))
            return error(401, "REFRESH_TOKEN_REUSED", "Sign in again.")
        return token_response(session_id, new, expires, absolute)
    expires = min(now + REFRESH_SECONDS, absolute)
    db.execute(
        """UPDATE app_sessions SET access_hash=?, access_expires=?, refresh_hash=?,
           previous_hash=?, attempt=?, refresh_expires=?, last_seen=? WHERE id=?""",
        (app_hash(derive(new, "access")), now + ACCESS_SECONDS, app_hash(new),
         old_hash, attempt, expires, now, session_id))
    return token_response(session_id, new, expires, absolute)


@api.post("/api/auth/session/revoke")
async def revoke(request: Request):
    old_hash = app_hash(str((await request.json()).get("refreshToken", "")))
    db.execute("DELETE FROM app_sessions WHERE refresh_hash=? OR previous_hash=?",
               (old_hash, old_hash))
    return {}


@api.get("/api/auth/sessions")
async def device_sessions(request: Request):
    if not signed_in(request):
        return error(401, "AUTHENTICATION_REQUIRED", "Sign in first.")
    token = bearer(request)
    mine = app_hash(token) if token else None
    rows = db.execute(
        """SELECT id, installation, platform, device_name, app_version, created_at,
                  last_seen, refresh_expires, absolute_expires, access_hash
           FROM app_sessions WHERE refresh_expires>? ORDER BY last_seen DESC""",
        (int(time.time()),)).fetchall()
    return [{
        "id": r[0], "installationId": r[1], "platform": r[2] or "electron",
        "deviceName": r[3] or "Unknown device", "appVersion": r[4],
        "createdAt": iso((r[5] or 0) * 1000), "lastSeenAt": iso((r[6] or 0) * 1000),
        "idleExpiresAt": iso(r[7] * 1000), "absoluteExpiresAt": iso(r[8] * 1000),
        "current": mine is not None and r[9] == mine,
    } for r in rows]


@api.post("/api/auth/sessions/revoke-all")
async def revoke_all_devices(request: Request):
    if not signed_in(request):
        return error(401, "AUTHENTICATION_REQUIRED", "Sign in first.")
    db.execute("DELETE FROM app_sessions")
    return {}


@api.delete("/api/auth/sessions/{session_id}")
async def revoke_device(request: Request, session_id: str):
    if not signed_in(request):
        return error(401, "AUTHENTICATION_REQUIRED", "Sign in first.")
    db.execute("DELETE FROM app_sessions WHERE id=?", (session_id,))
    return {}


@api.get("/api/auth/session")
async def session(request: Request):
    return {"user": USER if signed_in(request) else None}


@api.get("/api/auth/methods")
async def methods(request: Request):
    if not signed_in(request):
        return error(401, "AUTHENTICATION_REQUIRED", "Sign in first.")
    return {
        "password": {"bound": True},
        "oauth": {"bound": False, "providers": []},
        "passkey": {"bound": False, "count": 0},
    }


@api.post("/api/auth/sign-out")
async def sign_out(request: Request):
    token = request.cookies.get(COOKIE)
    if token:
        db.execute("DELETE FROM sessions WHERE token_hash=?", (token_hash(token),))
    response = JSONResponse({})
    response.delete_cookie(COOKIE)
    return response


# ---------------------------------------------------------------- GraphQL
# The apps send a fixed set of named operations, so each is a plain function.


def server_config(_):
    return {
        "serverConfig": {
            "version": VERSION,
            "baseUrl": os.getenv("LITE_BASE_URL", ""),
            "name": "AFFiNE Lite",
            "features": ["Copilot"] if ai.ENABLED else [],
            "type": "Selfhosted",
            "initialized": True,
            "calendarProviders": [],
            "credentialsRequirement": {"password": {"minLength": 8, "maxLength": 32}},
        }
    }


def create_workspace(_):
    workspace_id, ts = str(uuid.uuid4()), now_ms()
    db.execute("INSERT INTO workspaces VALUES(?,?)", (workspace_id, ts))
    created = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts / 1000))
    return {"createWorkspace": {"id": workspace_id, "public": False, "createdAt": created}}


def get_workspaces(_):
    rows = db.execute("SELECT id FROM workspaces ORDER BY created_at").fetchall()
    return {
        "workspaces": [
            {"id": r[0], "initialized": True, "team": False, "owner": {"id": USER_ID}}
            for r in rows
        ]
    }


def doc_permissions(_):
    return {"workspace": {"doc": {"permissions": permissions("Doc", DOC_PERMISSIONS)}}}


BLOB_LIMIT = 100 * 1024 * 1024
STORAGE_LIMIT = 100 * 1024**3


def used_storage():
    blobs = db.execute("SELECT COALESCE(SUM(size),0) FROM blobs WHERE deleted=0").fetchone()[0]
    docs = db.execute("SELECT COALESCE(SUM(LENGTH(state)),0) FROM docs").fetchone()[0]
    return blobs + docs


def blob_quota(_):
    return {"workspace": {"quota": {
        "blobLimit": BLOB_LIMIT, "humanReadable": {"blobLimit": "100 MB"}}}}


def create_blob_upload(v):
    row = db.execute(
        "SELECT 1 FROM blobs WHERE workspace_id=? AND key=? AND deleted=0",
        (v["workspaceId"], v["key"]),
    ).fetchone()
    return {"createBlobUpload": {
        "method": "GRAPHQL", "blobKey": v["key"], "alreadyUploaded": row is not None,
        "uploadUrl": None, "headers": None, "expiresAt": None,
        "uploadId": None, "partSize": None, "uploadedParts": None}}


async def set_blob(workspace_id, upload):
    data = await upload.read()
    if len(data) > BLOB_LIMIT:
        return error(413, "CONTENT_TOO_LARGE", "File is over the 100 MB limit.")
    path = blob_path(workspace_id, upload.filename)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    db.execute(
        "INSERT OR REPLACE INTO blobs VALUES(?,?,?,?,?,0)",
        (workspace_id, upload.filename, upload.content_type or "application/octet-stream",
         len(data), now_ms()),
    )
    return {"data": {"setBlob": upload.filename}}


def delete_blob(v):
    if v.get("permanently"):
        blob_path(v["workspaceId"], v["key"]).unlink(missing_ok=True)
        db.execute("DELETE FROM blobs WHERE workspace_id=? AND key=?",
                   (v["workspaceId"], v["key"]))
    else:
        db.execute("UPDATE blobs SET deleted=1 WHERE workspace_id=? AND key=?",
                   (v["workspaceId"], v["key"]))
    return {"deleteBlob": True}


def release_deleted_blobs(v):
    rows = db.execute("SELECT key FROM blobs WHERE workspace_id=? AND deleted=1",
                      (v["workspaceId"],)).fetchall()
    for (blob_key,) in rows:
        delete_blob({"workspaceId": v["workspaceId"], "key": blob_key, "permanently": True})
    return {"releaseDeletedBlobs": True}


def blob_listing(v):
    blobs = [b for b in list_blobs(v["workspaceId"]) if b["key"] > (v.get("after") or "")]
    return {"workspace": {"blobs": blobs[: v.get("first") or 1000]}}


def public_user(v):
    me = v.get("id") == USER_ID
    return {"publicUserById": {k: USER[k] for k in ("id", "name", "avatarUrl")} if me else None}


# ---------------------------------------------------------------- share links
# A published note can be read, never changed, by anyone who has its address.


def listed_notes(workspace_id):
    """Ids of the notes that are not in the trash. System docs are never listed."""
    return {doc_id for doc_id, _ in ai.workspace_notes(workspace_id)}


def public_mode(workspace_id, doc_id):
    """"page" or "edgeless" if the note is shared right now, otherwise None."""
    row = db.execute(
        """SELECT p.mode FROM published p JOIN docs d
             ON d.space_type='workspace' AND d.space_id=p.workspace_id AND d.doc_id=p.doc_id
           WHERE p.workspace_id=? AND p.doc_id=? AND d.trashed_at IS NULL""",
        (workspace_id, doc_id)).fetchone()
    return row[0] if row and doc_id in listed_notes(workspace_id) else None


def unshare(workspace_id, doc_id):
    db.execute("DELETE FROM published WHERE workspace_id=? AND doc_id=?",
               (workspace_id, doc_id))


def drop_unlisted_shares(workspace_id):
    """Trashing a note ends its link, so restoring it does not publish it again."""
    shared = db.execute("SELECT doc_id FROM published WHERE workspace_id=?",
                        (workspace_id,)).fetchall()
    if shared:
        listed = listed_notes(workspace_id)
        for (doc_id,) in shared:
            if doc_id not in listed:
                unshare(workspace_id, doc_id)


def publish_page(v):
    workspace_id, doc_id = v["workspaceId"], v["pageId"]
    if doc_id not in listed_notes(workspace_id) or not load_row("workspace", workspace_id, doc_id):
        raise ValueError("Note not found.")
    mode = "Edgeless" if str(v.get("mode")).lower() == "edgeless" else "Page"
    db.execute("INSERT OR REPLACE INTO published VALUES(?,?,?)",
               (workspace_id, doc_id, mode.lower()))
    return {"publishDoc": {"id": doc_id, "mode": mode}}


def revoke_page(v):
    unshare(v["workspaceId"], v["pageId"])
    return {"revokePublicDoc": {"id": v["pageId"], "mode": "Page", "public": False}}


def public_pages(v):
    rows = db.execute("SELECT doc_id, mode FROM published WHERE workspace_id=?",
                      (v["workspaceId"],)).fetchall()
    return {"workspace": {"publicDocs": [
        {"id": doc_id, "mode": mode.title()} for doc_id, mode in rows]}}


def share_state(workspace_id, doc_id):
    mode = public_mode(workspace_id, doc_id)
    return {"public": mode is not None, "mode": (mode or "page").title(),
            "defaultRole": "Manager"}


OPERATIONS = {
    "publishPage": publish_page,
    "revokePublicPage": revoke_page,
    "getWorkspacePublicPages": public_pages,
    "getPublicUserById": public_user,
    "workspaceBlobQuota": blob_quota,
    "createBlobUpload": create_blob_upload,
    "deleteBlob": delete_blob,
    "releaseDeletedBlobs": release_deleted_blobs,
    "listBlobs": blob_listing,
    "serverConfig": server_config,
    "getCurrentUser": lambda _: {"currentUser": USER},
    "createWorkspace": create_workspace,
    "getWorkspaces": get_workspaces,
    "getDocRolePermissions": doc_permissions,
}
PUBLIC_OPERATIONS = {"serverConfig", "getCurrentUser"}


@api.post("/graphql")
async def graphql(request: Request):
    # A custom header forces a CORS preflight, which blocks cross-site posts.
    if "x-affine-version" not in request.headers:
        return error(400, "BAD_REQUEST", "Missing client header.")
    upload = form = None
    if request.headers.get("content-type", "").startswith("multipart/"):
        form = await request.form(max_part_size=BLOB_LIMIT)
        body = json.loads(form["operations"])
        upload = form.get("0")
    else:
        body = await request.json()
    name = body.get("operationName") or body.get("name")
    authed = signed_in(request)
    if not authed and name == "getCurrentUser":
        return {"data": {"currentUser": None}}
    if not authed and name not in PUBLIC_OPERATIONS:
        return error(401, "AUTHENTICATION_REQUIRED", "Sign in first.")
    if name == "setBlob" and upload is not None:
        return await set_blob(body["variables"]["workspaceId"], upload)
    variables = body.get("variables") or {}
    if ai.ENABLED and (name == "createCopilotMessage" or name in ai.OPERATIONS):
        try:
            if name == "createCopilotMessage":
                files = [v for _, v in form.multi_items() if hasattr(v, "read")] if form else []
                return {"data": await ai.create_message(variables, files)}
            return {"data": ai.OPERATIONS[name](variables)}
        except ValueError as exc:
            return {"errors": [{"message": str(exc)}]}
    handler = OPERATIONS.get(name)
    if not handler:
        log.warning("unhandled graphql operation: %s", name)
        return {"errors": [{"message": f"Not available on AFFiNE Lite: {name}"}]}
    try:
        return {"data": handler(variables)}
    except ValueError as exc:
        return {"errors": [{"message": str(exc)}]}


def not_shared():
    return error(404, "DOC_NOT_FOUND", "This note is not shared.")


def public_root(workspace_id, doc_id):
    """A stand-in for the workspace index that names only the shared note.

    The real one lists the title of every note.
    """
    source = Doc()
    source.apply_update(load_row("workspace", workspace_id, workspace_id)[0])
    meta = source.get("meta", type=Map)
    page = next(p for p in meta["pages"] if p.get("id") == doc_id)
    out = Doc()
    target = out.get("meta", type=Map)
    target["name"] = str(meta.get("name") or "")
    target["pages"] = Array([Map({
        "id": doc_id, "title": str(page.get("title") or ""),
        "createDate": page.get("createDate") or 0, "tags": Array()})])
    return out.get_update()


def shared_files(workspace_id, doc_id):
    """Keys of the files placed in a shared note."""
    doc = Doc()
    doc.apply_update(load_row("workspace", workspace_id, doc_id)[0])
    blocks = doc.get("blocks", type=Map)
    return {blocks[b].get("prop:sourceId") for b in list(blocks.keys())} - {None}


@api.get("/api/workspaces/{workspace_id}/public-docs/{doc_id}/root-doc")
async def public_root_doc(workspace_id: str, doc_id: str):
    if not public_mode(workspace_id, doc_id):
        return not_shared()
    return Response(public_root(workspace_id, doc_id), media_type="application/octet-stream")


@api.api_route("/api/workspaces/{workspace_id}/public-docs/{doc_id}", methods=["GET", "HEAD"])
async def public_doc(workspace_id: str, doc_id: str):
    mode = public_mode(workspace_id, doc_id)
    if not mode:
        return not_shared()
    return Response(load_row("workspace", workspace_id, doc_id)[0],
                    media_type="application/octet-stream",
                    headers={"publish-mode": mode, "cache-control": "no-store"})


# ---------------------------------------------------------------- doc download


@api.get("/api/workspaces/{workspace_id}/docs/{doc_id}")
async def static_doc(request: Request, workspace_id: str, doc_id: str):
    if not signed_in(request):
        return error(401, "AUTHENTICATION_REQUIRED", "Sign in first.")
    row = load_row("workspace", workspace_id, doc_id)
    if not row:
        return error(404, "DOC_NOT_FOUND", "Document not found.")
    return Response(row[0], media_type="application/octet-stream")


# ---------------------------------------------------------------- file download
# One user owns everything, so each manifest offers all files in the workspace.


def manifest(workspace_id, doc_id):
    source = {"type": "currentDoc", "workspaceId": workspace_id, "docId": doc_id}
    return [b | {"source": source} for b in list_blobs(workspace_id)]


@api.get("/api/workspaces/{workspace_id}/blob-manifest/v1")
async def blob_manifest(request: Request, workspace_id: str, docId: str):
    if signed_in(request):
        return {"version": 1, "entries": manifest(workspace_id, docId)}
    if not public_mode(workspace_id, docId):
        return error(401, "AUTHENTICATION_REQUIRED", "Sign in first.")
    keys = shared_files(workspace_id, docId)
    return {"version": 1,
            "entries": [e for e in manifest(workspace_id, docId) if e["key"] in keys]}


@api.get("/api/workspaces/{workspace_id}/readable-blob-manifest/v1")
async def readable_blob_manifest(request: Request, workspace_id: str):
    if not signed_in(request):
        return error(401, "AUTHENTICATION_REQUIRED", "Sign in first.")
    return {"version": 1, "entries": manifest(workspace_id, workspace_id)}


@api.get("/api/workspaces/{workspace_id}/blobs/v1/{blob_key}")
@api.get("/api/workspaces/{workspace_id}/blobs/{blob_key}")
async def blob(request: Request, workspace_id: str, blob_key: str, docId: str = ""):
    # Without signing in, only files placed in a shared note can be read.
    if not signed_in(request) and not (
            public_mode(workspace_id, docId) and blob_key in shared_files(workspace_id, docId)):
        return error(401, "AUTHENTICATION_REQUIRED", "Sign in first.")
    row = db.execute("SELECT mime FROM blobs WHERE workspace_id=? AND key=?",
                     (workspace_id, blob_key)).fetchone()
    if not row:
        return error(404, "BLOB_NOT_FOUND", "File not found.")
    # Sandboxed, so an uploaded HTML or SVG file cannot script this site.
    return FileResponse(blob_path(workspace_id, blob_key), media_type=row[0], headers={
        "content-security-policy": "sandbox", "x-content-type-options": "nosniff"})


# ---------------------------------------------------------------- AI


def read_blob(workspace_id, key):
    row = db.execute("SELECT mime FROM blobs WHERE workspace_id=? AND key=?",
                     (workspace_id, key)).fetchone()
    return (row[0], blob_path(workspace_id, key).read_bytes()) if row else None


def doc_state(space_type, space_id, doc_id):
    row = load_row(space_type, space_id, doc_id)
    return row[0] if row else None


ai.init(db, doc_state, read_blob, signed_in)
api.include_router(ai.router)


# ---------------------------------------------------------------- templates
# AFFiNE's template files cannot be read by a page on another site, so this
# server fetches them for the signed-in user. Only that one folder is allowed.

TEMPLATE_SOURCE = "https://cdn.affine.pro/template-snapshots/"
TEMPLATE_ROUTE = "/api/template-snapshots/"
TEMPLATE_NAME = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*\.zip")


@api.get(TEMPLATE_ROUTE + "{name}")
async def template_snapshot(request: Request, name: str):
    if not signed_in(request):
        return error(401, "AUTHENTICATION_REQUIRED", "Sign in first.")
    if not TEMPLATE_NAME.fullmatch(name):
        return error(404, "NOT_FOUND", "Template not found.")
    data = bytearray()
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            async with client.stream("GET", TEMPLATE_SOURCE + name) as reply:
                if reply.status_code != 200:
                    return error(404, "NOT_FOUND", "Template not found.")
                async for chunk in reply.aiter_bytes():
                    data += chunk
                    if len(data) > BLOB_LIMIT:
                        return error(413, "CONTENT_TOO_LARGE", "Template is too large.")
    except httpx.HTTPError:
        log.exception("could not fetch template")
        return error(502, "BAD_GATEWAY", "Could not fetch the template.")
    return Response(bytes(data), media_type="application/zip")


def local_template_link(request: Request):
    """The same import link, with the template file fetched through this server."""
    url = request.query_params.get("snapshotUrl", "")
    name = url.removeprefix(TEMPLATE_SOURCE)
    if name == url or not TEMPLATE_NAME.fullmatch(name):
        return None
    query = dict(request.query_params) | {"snapshotUrl": TEMPLATE_ROUTE + name}
    return "/template/import?" + urlencode(query, quote_via=quote)


# ---------------------------------------------------------------- web app


@api.get("/{path:path}")
async def web(request: Request, path: str):
    if path == "template/import" and (link := local_template_link(request)):
        return RedirectResponse(link)
    if path.startswith("api/"):
        return error(404, "NOT_FOUND", "Not available on AFFiNE Lite.")
    root = WEB.resolve()
    target = (root / path).resolve()
    if path and target.is_relative_to(root) and target.is_file():
        return FileResponse(target)
    return FileResponse(root / "selfhost.html", headers={"cache-control": "no-cache"})


# ---------------------------------------------------------------- sync (socket.io)

class Server(socketio.AsyncServer):
    """The app can ask to connect twice while upgrading from polling.

    python-socketio answers the repeat with "Unable to connect", and the app then
    drops the working connection and stops syncing. Ignore the repeat instead.
    Overrides a private method, so recheck it when upgrading python-socketio.
    """

    async def _handle_connect(self, eio_sid, namespace, data):
        if self.manager.sid_from_eio_sid(eio_sid, namespace or "/") is not None:
            return
        await super()._handle_connect(eio_sid, namespace, data)


def allowed_origin(origin, environ):
    host = environ.get("HTTP_X_FORWARDED_HOST") or environ.get("HTTP_HOST", "")
    proto = environ.get("HTTP_X_FORWARDED_PROTO") or environ.get("wsgi.url_scheme", "http")
    same = f"{proto.split(',')[0].strip()}://{host.split(',')[0].strip()}"
    return origin in APP_ORIGINS or origin == same


sio = Server(async_mode="asgi", max_http_buffer_size=50_000_000,
             cors_allowed_origins=allowed_origin)


def room(data, doc_id=None):
    return f"{data['spaceType']}:{data['spaceId']}:{doc_id or ''}"


def key(data):
    return data["spaceType"], data["spaceId"], data["docId"]


def socket_error(name, message):
    return {"error": {"name": name, "message": message}}


@sio.event
async def connect(sid, environ, auth=None):
    if isinstance(auth, dict) and auth.get("token"):
        return None if access_problem(str(auth["token"])) is None else False
    cookies = SimpleCookie(environ.get("HTTP_COOKIE", ""))
    if COOKIE not in cookies or not valid_session(cookies[COOKIE].value):
        return False


@sio.on("space:join-batch")
async def join_batch(sid, data):
    for space in data["spaces"]:
        await sio.enter_room(sid, room(space))  # workspace-wide: doc updates
        if space.get("docId"):
            await sio.enter_room(sid, room(space, space["docId"]))  # presence
    return {"data": {"clientId": sid, "success": True,
                     "protocolVersion": data["protocolVersion"]}}


@sio.on("space:leave-batch")
async def leave_batch(sid, data):
    for doc_id in data.get("docIds") or []:
        await sio.leave_room(sid, room(data, doc_id))
    if not data.get("docIds"):
        await sio.leave_room(sid, room(data))


# Released apps (0.27.4) join one room at a time with these older messages.
@sio.on("space:join")
async def join(sid, data):
    await sio.enter_room(sid, room(data))
    return {"data": {"clientId": sid, "success": True}}


@sio.on("space:leave")
async def leave(sid, data):
    await sio.leave_room(sid, room(data))


@sio.on("space:join-awareness")
async def join_awareness(sid, data):
    await sio.enter_room(sid, room(data, data["docId"]))
    return {"data": {"clientId": sid, "success": True}}


@sio.on("space:leave-awareness")
async def leave_awareness(sid, data):
    await sio.leave_room(sid, room(data, data["docId"]))


@sio.on("space:load-doc")
async def load_doc(sid, data):
    row = load_row(*key(data))
    if not row:
        return socket_error("DOC_NOT_FOUND", "Document not found.")
    doc = Doc()
    doc.apply_update(row[0])
    vector = data.get("stateVector")
    missing = doc.get_update(base64.b64decode(vector)) if vector else doc.get_update()
    return {"data": {"missing": b64(missing), "state": b64(doc.get_state()),
                     "timestamp": row[1]}}


@sio.on("space:push-doc-update")
async def push_doc_update(sid, data):
    try:
        ts, created = merge_update(*key(data), base64.b64decode(data["update"]))
    except Exception:
        log.exception("could not apply update")
        return socket_error("BAD_REQUEST", "Update could not be applied.")
    await sio.emit(
        "space:broadcast-doc-updates",
        {"spaceType": data["spaceType"], "spaceId": data["spaceId"],
         "docId": data["docId"], "updates": [data["update"]],
         "timestamp": ts, "editor": USER_ID},
        room=room(data), skip_sid=sid,
    )
    return {"data": {"accepted": True, "timestamp": ts, "created": created}}


@sio.on("space:load-doc-timestamps")
async def load_doc_timestamps(sid, data):
    rows = db.execute(
        "SELECT doc_id, updated_at FROM docs WHERE space_type=? AND space_id=? AND updated_at>?",
        (data["spaceType"], data["spaceId"], data.get("timestamp") or 0),
    ).fetchall()
    return {"data": dict(rows)}


@sio.on("space:load-workspace-state")
async def load_workspace_state(sid, data):
    rows = db.execute(
        "SELECT doc_id, updated_at, trashed_at FROM docs WHERE space_type=? AND space_id=?",
        (data["spaceType"], data["spaceId"]),
    ).fetchall()
    return {"data": {
        "docs": [{"docId": d, "timestamp": t, "lifecycle": "trashed" if x else None,
                  "lifecycleChangedAt": x} for d, t, x in rows],
        "clocks": {d: t for d, t, _ in rows},
    }}


def delete_row(data, doc_id):
    if data["spaceType"] == "workspace":
        unshare(data["spaceId"], doc_id)
    db.execute("DELETE FROM docs WHERE space_type=? AND space_id=? AND doc_id=?",
               (data["spaceType"], data["spaceId"], doc_id))


@sio.on("space:delete-doc")
async def delete_doc(sid, data):
    delete_row(data, data["docId"])
    return {"data": {"success": True}}


@sio.on("space:doc-lifecycle")
async def doc_lifecycle(sid, data):
    doc_id = data.get("physicalDocId") or data["docId"]
    ts, deleted = now_ms(), []
    if data["lifecycle"] == "delete":
        delete_row(data, doc_id)
        deleted = [doc_id]
    else:
        if data["lifecycle"] == "trash" and data["spaceType"] == "workspace":
            unshare(data["spaceId"], doc_id)
        db.execute(
            "UPDATE docs SET trashed_at=? WHERE space_type=? AND space_id=? AND doc_id=?",
            (ts if data["lifecycle"] == "trash" else None,
             data["spaceType"], data["spaceId"], doc_id),
        )
    await sio.emit(
        "space:broadcast-doc-invalidation",
        {"spaceType": data["spaceType"], "spaceId": data["spaceId"],
         "timestamp": ts, "inventoryChanged": True},
        room=room(data), skip_sid=sid,
    )
    return {"data": {"timestamp": ts, "deletedDocIds": deleted}}


@sio.on("space:load-awarenesses")
async def load_awarenesses(sid, data):
    await sio.emit(
        "space:collect-awareness",
        {k: data[k] for k in ("spaceType", "spaceId", "docId")},
        room=room(data, data["docId"]), skip_sid=sid,
    )


@sio.on("space:update-awareness")
async def update_awareness(sid, data):
    await sio.emit(
        "space:broadcast-awareness-update",
        {k: data[k] for k in ("spaceType", "spaceId", "docId", "awarenessUpdate")},
        room=room(data, data["docId"]), skip_sid=sid,
    )


@sio.on("realtime:request")
async def realtime_request(sid, data):
    op = data.get("op")
    if op == "workspace.access.get":
        return {"data": {"access": {
            "role": "Owner", "team": False,
            "permissions": permissions("Workspace", WORKSPACE_PERMISSIONS)}}}
    if op == "user.profile.get":
        return {"data": {"user": USER}}
    if op == "notification.count.get":
        return {"data": {"count": 0}}
    quota = {
        "plan": "lite", "seatLimit": 1, "blobLimit": BLOB_LIMIT,
        "storageQuota": STORAGE_LIMIT, "usedStorageQuota": used_storage(),
        "historyPeriodSeconds": 0, "unlimitedCopilot": ai.ENABLED,
    }
    if op == "user.quota-state.get":
        return {"data": {"state": quota}}
    if op == "workspace.quota-state.get":
        return {"data": {"state": quota | {
            "ownerUserId": USER_ID, "usesOwnerQuota": True, "memberCount": 1,
            "overcapacityMemberCount": 0, "readonly": False, "readonlyReasons": []}}}
    if op == "workspace.config.get":
        return {"data": {"config": {
            "enableAi": ai.ENABLED, "enableSharing": True,
            "enableUrlPreview": False, "enableDocEmbedding": False}}}
    if op == "doc.share-state.get":
        asked = data.get("input") or {}
        return {"data": {"state": share_state(asked.get("workspaceId"), asked.get("docId"))}}
    if op == "doc.grants.get":
        return {"data": {"totalCount": 0, "edges": [],
                         "pageInfo": {"hasNextPage": False, "endCursor": None}}}
    log.warning("unhandled realtime request: %s", op)
    return socket_error("NOT_AVAILABLE", f"Not available on AFFiNE Lite: {op}")


@sio.on("realtime:subscribe")
async def realtime_subscribe(sid, data):
    return {"data": {"subscriptionId": data.get("subscriptionId") or str(uuid.uuid4())}}


@sio.on("realtime:unsubscribe")
async def realtime_unsubscribe(sid, data):
    return {"data": {"ok": True}}


@sio.on("telemetry:batch")
async def telemetry(sid, data):
    return {"data": {"ok": True, "accepted": 0, "dropped": 0}}


@sio.on("*")
async def unknown_event(event, sid, *args):
    # Answer, so a newer or older app fails loudly instead of waiting forever.
    log.warning("unhandled sync message: %s", event)
    return socket_error("NOT_AVAILABLE", f"Not available on AFFiNE Lite: {event}")


app = socketio.ASGIApp(sio, other_asgi_app=api)
