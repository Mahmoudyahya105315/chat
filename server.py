"""
TmlyChat Pro — Real-time Arabic Ultra-Compact Messaging Server
Stack: FastAPI + WebSockets + SQLite + MmapArabicCodec (3.48M words, ~12 KB RAM)
"""

from __future__ import annotations

import lzma
import os
import sqlite3
import time
from typing import Dict, Set

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel

from arabic_codec import MmapArabicCodec, build_binary_index, build_ordered_dictionary

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SRC_WORDS = os.path.join(BASE_DIR, "arabic-words.txt")
ORDERED_WORDS = os.path.join(BASE_DIR, "arabic-words-ordered.txt")
ORDERED_WORDS_XZ = os.path.join(BASE_DIR, "arabic-words-ordered.txt.xz")
INDEX_BIN = os.path.join(BASE_DIR, "arabic-index.bin")
DB_PATH = os.path.join(BASE_DIR, "chat.db")
HTML_PATH = os.path.join(BASE_DIR, "index.html")


def ensure_index() -> MmapArabicCodec:
    if not os.path.exists(INDEX_BIN):
        if not os.path.exists(ORDERED_WORDS):
            if os.path.exists(ORDERED_WORDS_XZ):
                with lzma.open(ORDERED_WORDS_XZ, "rb") as f_in, open(ORDERED_WORDS, "wb") as f_out:
                    while chunk := f_in.read(1024 * 1024):
                        f_out.write(chunk)
            elif os.path.exists(SRC_WORDS):
                build_ordered_dictionary(SRC_WORDS, ORDERED_WORDS, drop_triple_repeats=True)
            else:
                raise RuntimeError("Missing dictionary files")
        build_binary_index(ORDERED_WORDS, INDEX_BIN)
    return MmapArabicCodec(INDEX_BIN)


codec = ensure_index()

app = FastAPI(title="TmlyChat Pro")


def get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with get_db() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                username TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                created_at INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                sender TEXT NOT NULL,
                receiver TEXT NOT NULL,
                compressed BLOB NOT NULL,
                raw_bytes INTEGER NOT NULL,
                sent_bytes INTEGER NOT NULL,
                ts INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_msg_pair ON messages(sender, receiver, id)"
        )


init_db()


def normalize_username(raw: str) -> str:
    u = raw.strip().lstrip("@").lower()
    return "".join(ch for ch in u if ch.isalnum() or ch in ("_", "."))


# Active WebSocket connections per username
connections: Dict[str, Set[WebSocket]] = {}


async def push_to_user(username: str, payload: dict) -> None:
    sockets = list(connections.get(username, set()))
    for ws in sockets:
        try:
            await ws.send_json(payload)
        except Exception:
            connections.get(username, set()).discard(ws)


class RegisterReq(BaseModel):
    username: str
    name: str = ""


@app.get("/")
def serve_home():
    return FileResponse(HTML_PATH)


@app.get("/api/status")
def status():
    return {
        "ok": True,
        "mode": "WebSocket + SQLite",
        "dict_words": codec.count,
        "online_users": len(connections),
    }


@app.post("/api/register")
def register(req: RegisterReq):
    uname = normalize_username(req.username)
    if len(uname) < 2:
        raise HTTPException(
            status_code=400,
            detail="اسم المستخدم يجب أن يكون حرفين على الأقل (حروف إنجليزية/أرقام)",
        )
    name = (req.name.strip() or uname)[:30]
    with get_db() as conn:
        row = conn.execute(
            "SELECT username, name FROM users WHERE username = ?", (uname,)
        ).fetchone()
        if row:
            return {"ok": True, "user": {"username": row["username"], "name": row["name"]}}
        conn.execute(
            "INSERT INTO users (username, name, created_at) VALUES (?, ?, ?)",
            (uname, name, int(time.time())),
        )
    return {"ok": True, "user": {"username": uname, "name": name}}


@app.get("/api/users")
def list_users(q: str = "", me: str = ""):
    q_norm = normalize_username(q)
    me_norm = normalize_username(me)
    with get_db() as conn:
        rows = conn.execute("SELECT username, name FROM users ORDER BY created_at DESC").fetchall()
    users = []
    for r in rows:
        u = r["username"]
        if u == me_norm:
            continue
        if not q_norm or q_norm in u or q_norm in r["name"].lower():
            users.append(
                {
                    "username": u,
                    "name": r["name"],
                    "online": u in connections and len(connections[u]) > 0,
                }
            )
    return {"ok": True, "users": users}


@app.get("/api/messages")
def get_messages(me: str, peer: str):
    me_n = normalize_username(me)
    peer_n = normalize_username(peer)
    with get_db() as conn:
        rows = conn.execute(
            """
            SELECT id, sender, receiver, compressed, raw_bytes, sent_bytes, ts
            FROM messages
            WHERE (sender = ? AND receiver = ?) OR (sender = ? AND receiver = ?)
            ORDER BY id ASC
            LIMIT 200
            """,
            (me_n, peer_n, peer_n, me_n),
        ).fetchall()

    msgs = []
    for r in rows:
        msgs.append(
            {
                "id": r["id"],
                "from": r["sender"],
                "to": r["receiver"],
                "text": codec.decode(bytes(r["compressed"])),
                "raw_bytes": r["raw_bytes"],
                "sent_bytes": r["sent_bytes"],
                "ts": r["ts"],
            }
        )
    return {"ok": True, "messages": msgs}


@app.websocket("/ws/{username}")
async def ws_endpoint(websocket: WebSocket, username: str):
    uname = normalize_username(username)
    await websocket.accept()
    connections.setdefault(uname, set()).add(websocket)
    try:
        while True:
            data = await websocket.receive_json()
            peer = normalize_username(data.get("to", ""))
            text = data.get("text", "")
            if not peer or not text:
                continue

            raw_bytes = len(text.encode("utf-8"))
            compressed = codec.encode(text)
            sent_bytes = len(compressed)
            ts = int(time.time())

            with get_db() as conn:
                cur = conn.execute(
                    """
                    INSERT INTO messages (sender, receiver, compressed, raw_bytes, sent_bytes, ts)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (uname, peer, sqlite3.Binary(compressed), raw_bytes, sent_bytes, ts),
                )
                msg_id = cur.lastrowid

            msg_obj = {
                "type": "message",
                "id": msg_id,
                "from": uname,
                "to": peer,
                "text": text,
                "raw_bytes": raw_bytes,
                "sent_bytes": sent_bytes,
                "ts": ts,
            }
            await push_to_user(uname, msg_obj)
            if peer != uname:
                await push_to_user(peer, msg_obj)
    except WebSocketDisconnect:
        pass
    finally:
        connections.get(uname, set()).discard(websocket)
        if uname in connections and not connections[uname]:
            del connections[uname]


if __name__ == "__main__":
    import uvicorn

    port = int(os.environ.get("PORT", "8000"))
    uvicorn.run(app, host="0.0.0.0", port=port)
