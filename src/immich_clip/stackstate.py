"""What auto-stack must remember, in its own SQLite file.

Its own file, not the album filter's `pending.sqlite`: that one holds hand-made
exclusions nothing can rebuild, and resetting stacks must never risk them.

* `arrivals`  uploads still to be looked at. Transient.
* `stacks`    stacks this tool made, so undo touches nothing else.
* `planned`   a create that was sent and not confirmed. Immich can finish a
              request whose reply timed out, and that stack must still be ours.
* `separated` pairs a person took apart. NOT reproducible: Immich logs only the
              id of a deleted stack, never what was in it, and prunes even that.
* `proposals` stacks waiting for a person: pending, then approved. Transient.
* `links`     the secret in each owner's review address.
"""

import json
import secrets
import sqlite3
import time
import uuid
from itertools import combinations

SCHEMA = """
CREATE TABLE IF NOT EXISTS arrivals (
    assetId  TEXT PRIMARY KEY,
    since    INTEGER NOT NULL,
    retryAt  INTEGER NOT NULL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS stacks (
    stackId   TEXT PRIMARY KEY,
    owner     TEXT NOT NULL,
    cover     TEXT NOT NULL,
    members   TEXT NOT NULL,
    createdAt INTEGER NOT NULL,
    status    TEXT NOT NULL DEFAULT 'ours'
);
CREATE TABLE IF NOT EXISTS planned (
    cover   TEXT PRIMARY KEY,
    owner   TEXT NOT NULL,
    members TEXT NOT NULL,
    at      INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS separated (
    a TEXT NOT NULL,
    b TEXT NOT NULL,
    since INTEGER NOT NULL,
    PRIMARY KEY (a, b)
);
CREATE TABLE IF NOT EXISTS proposals (
    id         TEXT PRIMARY KEY,
    owner      TEXT NOT NULL,
    body       TEXT NOT NULL,
    status     TEXT NOT NULL DEFAULT 'pending',
    createdAt  INTEGER NOT NULL,
    notifiedAt INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS links (
    owner TEXT PRIMARY KEY,
    token TEXT NOT NULL UNIQUE
);
"""


def connect(path):
    conn = sqlite3.connect(path, timeout=30)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.executescript(SCHEMA)
    conn.commit()
    return conn


# ── arrivals ─────────────────────────────────────────────────────────────────
def arrive(conn, asset_ids, now):
    """Note uploads to look at. A repeat changes nothing."""
    conn.executemany(
        "INSERT OR IGNORE INTO arrivals (assetId, since) VALUES (?, ?)",
        [(a, int(now)) for a in asset_ids])
    conn.commit()


def note(cfg, req, now=None, state=None):
    """POST /stack {"assetId"}: remember an upload. Never decides, never waits."""
    try:
        # One malformed id would make Postgres refuse every later batch it is in.
        asset_id = str(uuid.UUID(str(req.get("assetId"))))
    except ValueError:
        return {"noted": False, "reason": "bad assetId"}
    conn = state or connect(cfg.stack_db)
    try:
        arrive(conn, [asset_id], time.time() if now is None else now)
        return {"noted": True}
    finally:
        if state is None:
            conn.close()


def due(conn, now, limit):
    return [r[0] for r in conn.execute(
        "SELECT assetId FROM arrivals WHERE retryAt <= ? ORDER BY since, assetId LIMIT ?",
        (int(now), limit))]


def done(conn, asset_ids):
    conn.executemany("DELETE FROM arrivals WHERE assetId = ?", [(a,) for a in asset_ids])
    conn.commit()


def postpone(conn, asset_ids, now, base=300, ceiling=6 * 3600):
    """Try again later, waiting longer each time so a stuck photo stays cheap."""
    for a in asset_ids:
        row = conn.execute(
            "SELECT attempts FROM arrivals WHERE assetId = ?", (a,)).fetchone()
        if row:
            delay = min(base * 2 ** min(row[0], 20), ceiling)
            conn.execute(
                "UPDATE arrivals SET attempts = attempts + 1, retryAt = ? WHERE assetId = ?",
                (int(now) + delay, a))
    conn.commit()


def expire(conn, max_age_days, now):
    """Stop waiting for photos that will never be embedded. Returns the count."""
    n = conn.execute(
        "DELETE FROM arrivals WHERE since < ?",
        (int(now) - int(max_age_days) * 86400,)).rowcount
    conn.commit()
    return n


def waiting(conn):
    return conn.execute("SELECT count(*) FROM arrivals").fetchone()[0]


# ── stacks we made ───────────────────────────────────────────────────────────
def plan(conn, owner, cover, members, now):
    conn.execute("INSERT OR REPLACE INTO planned VALUES (?, ?, ?, ?)",
                 (cover, owner, json.dumps(sorted(members)), int(now)))
    conn.commit()


def planned(conn):
    return [{"cover": r[0], "owner": r[1], "members": json.loads(r[2]), "at": r[3]}
            for r in conn.execute("SELECT cover, owner, members, at FROM planned")]


def unplan(conn, cover):
    conn.execute("DELETE FROM planned WHERE cover = ?", (cover,))
    conn.commit()


def record(conn, stack_id, owner, cover, members, now, replaces=""):
    """One transaction, so a crash cannot leave a stack both planned and unowned."""
    with conn:
        if replaces:
            conn.execute("DELETE FROM stacks WHERE stackId = ?", (replaces,))
        conn.execute(
            "INSERT OR REPLACE INTO stacks (stackId, owner, cover, members, createdAt) "
            "VALUES (?, ?, ?, ?, ?)",
            (stack_id, owner, cover, json.dumps(sorted(members)), int(now)))
        conn.execute("DELETE FROM planned WHERE cover = ?", (cover,))


def ours(conn):
    """{stackId: {...}} for stacks we made that nobody has touched since."""
    return {r[0]: {"owner": r[1], "cover": r[2], "members": json.loads(r[3])}
            for r in conn.execute(
                "SELECT stackId, owner, cover, members FROM stacks WHERE status = 'ours'")}


def mark(conn, stack_id, status):
    conn.execute("UPDATE stacks SET status = ? WHERE stackId = ?", (status, stack_id))
    conn.commit()


# ── what a person decided ────────────────────────────────────────────────────
def separate(conn, pairs, now):
    conn.executemany(
        "INSERT OR IGNORE INTO separated VALUES (?, ?, ?)",
        [(*sorted(p), int(now)) for p in pairs])
    conn.commit()


def separate_all(conn, ids, now):
    separate(conn, combinations(sorted(set(ids)), 2), now)


def separated(conn):
    return frozenset(
        frozenset(r) for r in conn.execute("SELECT a, b FROM separated"))


# ── waiting for a person ─────────────────────────────────────────────────────
def proposals(conn, status, owner=None):
    """Newest shots first: those are the ones somebody still remembers."""
    rows = [dict(json.loads(r[2]), id=r[0], owner=r[1]) for r in conn.execute(
        "SELECT id, owner, body FROM proposals WHERE status = ? AND (? IS NULL OR owner = ?)",
        (status, owner, owner))]
    return sorted(rows, key=lambda p: -p["photos"][0]["at"])


def propose(conn, owner, row, now):
    """Queue one stack for review. Replaces a pending one it shares photos with, as
    when a late photo joins a burst. Returns "new", "known" when it was already
    there, or "busy" when such a stack is approved and about to be written."""
    ids = {p["id"] for p in row["photos"]}
    # Takes the write lock before reading, so an approval cannot land in between.
    conn.execute("BEGIN IMMEDIATE")
    with conn:
        old = [(i, s) for i, s, b in conn.execute("SELECT id, status, body FROM proposals")
               if ids & {p["id"] for p in json.loads(b)["photos"]}]
        if any(s == "approved" for _, s in old):
            return "busy"
        if any(i == row["id"] for i, _ in old):
            return "known"
        conn.executemany("DELETE FROM proposals WHERE id = ?", [(i,) for i, _ in old])
        conn.execute("INSERT INTO proposals (id, owner, body, createdAt) VALUES (?, ?, ?, ?)",
                     (row["id"], owner, json.dumps(row), int(now)))
    return "new"


def drop(conn, proposal_id):
    conn.execute("DELETE FROM proposals WHERE id = ?", (proposal_id,))
    conn.commit()


def edited(proposal, edit):
    """(proposal as the person wants it, ids they took out).

    Ids that are not in the stack are ignored. A stack being grown keeps its
    photos: Immich merges the old one whole.
    """
    photos = proposal["photos"]
    out = set() if proposal["replaces"] else (
        set(edit.get("remove") or ()) & {p["id"] for p in photos})
    kept = [p for p in photos if p["id"] not in out]
    ids = [p["id"] for p in kept]
    cover = next((c for c in (edit.get("cover"), proposal["cover"]) if c in ids),
                 ids[0] if ids else "")
    return dict(proposal, photos=kept, cover=cover), out


def decide(conn, owner, approve, wrong, now, edits=None):
    """Record a review. Only what is still pending counts: a stack that changed
    after the page was loaded has a new id, and is shown again.

    `edits` is {id: {"cover": photo, "remove": [photo]}} for approved stacks. A
    photo taken out never shares a stack with the ones that stayed."""
    edits = edits or {}
    conn.execute("BEGIN IMMEDIATE")
    with conn:
        waiting = {p["id"]: p for p in proposals(conn, "pending", owner)}
        wrong = [i for i in dict.fromkeys(wrong) if i in waiting]
        approve = [i for i in dict.fromkeys(approve) if i in waiting and i not in wrong]
        for i in list(approve):
            stack, out = edited(waiting[i], edits.get(i) or {})
            kept = [p["id"] for p in stack["photos"]]
            if len(kept) < 2:
                approve.remove(i)
                wrong.append(i)
                continue
            conn.executemany("INSERT OR IGNORE INTO separated VALUES (?, ?, ?)",
                             [(*sorted((a, b)), int(now)) for a in out for b in kept])
            conn.execute("UPDATE proposals SET status = 'approved', body = ? WHERE id = ?",
                         (json.dumps(stack), i))
        for i in wrong:
            ids = sorted(p["id"] for p in waiting[i]["photos"])
            conn.executemany("INSERT OR IGNORE INTO separated VALUES (?, ?, ?)",
                             [(a, b, int(now)) for a, b in combinations(ids, 2)])
            conn.execute("DELETE FROM proposals WHERE id = ?", (i,))
    return {"approved": len(approve), "wrong": len(wrong)}


def unannounced(conn):
    """{owner: how many pending stacks they have not been told about}"""
    return dict(conn.execute("SELECT owner, count(*) FROM proposals "
                             "WHERE status = 'pending' AND notifiedAt = 0 GROUP BY owner"))


def announced(conn, owner, now):
    conn.execute("UPDATE proposals SET notifiedAt = ? WHERE owner = ? AND notifiedAt = 0",
                 (int(now), owner))
    conn.commit()


def token_for(conn, owner):
    conn.execute("INSERT OR IGNORE INTO links VALUES (?, ?)", (owner, secrets.token_urlsafe(24)))
    conn.commit()
    return conn.execute("SELECT token FROM links WHERE owner = ?", (owner,)).fetchone()[0]


def owner_of(conn, token):
    row = conn.execute("SELECT owner FROM links WHERE token = ?", (token,)).fetchone()
    return row[0] if row else None
