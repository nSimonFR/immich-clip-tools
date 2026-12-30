"""What auto-stack must remember, in its own SQLite file.

Its own file, not the album filter's `pending.sqlite`: that one holds hand-made
exclusions nothing can rebuild, and resetting stacks must never risk them.

* `arrivals`  uploads still to be looked at. Transient.
* `stacks`    stacks this tool made, so undo touches nothing else.
* `planned`   a create that was sent and not confirmed. Immich can finish a
              request whose reply timed out, and that stack must still be ours.
* `separated` pairs a person took apart. NOT reproducible: Immich logs only the
              id of a deleted stack, never what was in it, and prunes even that.
"""

import json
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
