#!/usr/bin/env python3
"""Stack bursts: photos taken moments apart that show the same thing.

    immich-clip-stack scan --owner me@example.com --since 2026-10-01 --review out.html
    immich-clip-stack scan --owner me@example.com --since 2026-10-01 --apply
    immich-clip-stack scan --owner me@example.com --since 2026-10-01 --queue --notify
    immich-clip-stack run --apply          # judge what the workflow step noted
    immich-clip-stack undo --all           # take back every stack this tool made
    immich-clip-stack reject ID,ID,...     # these are not the same shot, ever

Everything is a dry run without --apply, and a dry run works on an in-memory copy
of the state, so it leaves no trace. In between, `--queue` (or [stack] mode =
"review") puts the stacks on the review page, and `run` writes the approved ones.

An upload cannot be judged when it arrives: the rest of the burst may still be on
the phone, and the embedding is computed later. So the workflow step only notes
the photo, and `run`, on a timer, judges it once its surroundings have gone quiet
and every photo there is embedded.

Never touched: photos already in a stack this tool did not make, stacks it made
that somebody has edited since, and photos Immich's duplicate detection flagged
(it ignores stacked photos, so stacking would hide them from that review).

With [stack] copies on, the same picture saved twice is found first (copies.py) and
put on the review page, in every mode. Approving keeps one file and moves the others
to Immich's trash. Flagged photos that turn out to be a burst are then stacked.
"""

import argparse
import fcntl
import sqlite3
import sys
import time
import urllib.error
import uuid
from collections import namedtuple
from contextlib import contextmanager
from datetime import datetime, timezone
from itertools import combinations

from . import api, copies, notify, reviewserver, schema, stackreview, stackstate
from .config import load
from .drain import maybe_requeue_embeddings
from .logs import logger
from .stackgroup import Photo, Rules, cover, group, pairs_to_score, runs
from .store import connect_pg

log = logger("immich-clip-stack")

PAIRS_PER_QUERY = 5000
ARRIVALS_PER_PASS = 500
COPIES_PER_PASS = 100
#: Neighbourhood read around an upload: several times the longest stack, so what is
#: cut off a long outing is too far away to share one with it.
WINDOW = 600
#: How long a create that never answered may still complete inside Immich.
IN_FLIGHT = 900

#: `cover` first is what makes it the cover; `replaces` is our own stack it grows.
Proposal = namedtuple("Proposal", "photos cover replaces similarity")


class Refused(Exception):
    """Immich answered no. Asking again would get the same answer."""


def rules_of(cfg):
    return Rules(threshold=cfg.stack_threshold, average=cfg.stack_average, gap=cfg.stack_gap,
                 span=cfg.stack_span, max_size=cfg.stack_max_size)


# ── reading Immich ───────────────────────────────────────────────────────────
def find_owner(cur, who):
    """(id, email) for an email or a user id."""
    cur.execute('SELECT id, email FROM "user" WHERE lower(email) = lower(%s) '
                'OR id::text = %s', (who, who))
    row = cur.fetchone()
    if not row:
        raise SystemExit(f"no Immich user {who!r}")
    return str(row[0]), row[1]


def load_photos(cur, owner_id, start, end):
    """One owner's timeline photos taken in [start, end], oldest first.

    Archived, hidden and locked photos are left out: screenshots and saved chat
    pictures live there, and they pass a similarity test without being bursts.
    """
    cur.execute(
        'SELECT a.id, extract(epoch FROM a."fileCreatedAt"), '
        'extract(epoch FROM a."createdAt"), a."isFavorite", '
        's."assetId" IS NOT NULL, a."duplicateId" IS NOT NULL, a."stackId", '
        'a."originalFileName" '
        'FROM asset a LEFT JOIN smart_search s ON s."assetId" = a.id '
        'WHERE a."ownerId" = %s AND a.type = \'IMAGE\' AND a.visibility = \'timeline\' '
        'AND a."deletedAt" IS NULL AND NOT a."isOffline" '
        'AND a."fileCreatedAt" BETWEEN to_timestamp(%s) AND to_timestamp(%s) '
        'ORDER BY a."fileCreatedAt", a.id',
        (owner_id, start, end))
    return [Photo(id=str(r[0]), at=float(r[1]), uploaded=float(r[2]), favorite=bool(r[3]),
                  embedded=bool(r[4]), duplicate=bool(r[5]), stack=str(r[6] or ""),
                  name=r[7] or "")
            for r in cur.fetchall()]


def similarities(cur, pairs):
    """{frozenset(pair): cosine similarity}.

    Joined by primary key with no ORDER BY, so the approximate vector index is
    never involved and every value is exact.
    """
    out = {}
    for i in range(0, len(pairs), PAIRS_PER_QUERY):
        chunk = pairs[i:i + PAIRS_PER_QUERY]
        cur.execute(
            'SELECT p.x, p.y, 1 - (s.embedding <=> t.embedding) '
            'FROM unnest(%s::uuid[], %s::uuid[]) AS p(x, y) '
            'JOIN smart_search s ON s."assetId" = p.x '
            'JOIN smart_search t ON t."assetId" = p.y',
            ([a for a, _ in chunk], [b for _, b in chunk]))
        for x, y, s in cur.fetchall():
            out[frozenset((str(x), str(y)))] = float(s)
    return out


def current(cur, asset_ids):
    """{id: stackId or ""} for photos that are still eligible right now."""
    cur.execute(
        'SELECT id, "stackId" FROM asset WHERE id = ANY(%s::uuid[]) '
        'AND "deletedAt" IS NULL AND visibility = \'timeline\'', (list(asset_ids),))
    return {str(r[0]): str(r[1] or "") for r in cur.fetchall()}


def covers(cur, stack_ids):
    cur.execute('SELECT id, "primaryAssetId" FROM stack WHERE id = ANY(%s::uuid[])',
                (list(stack_ids),))
    return {str(r[0]): str(r[1]) for r in cur.fetchall()}


def members_of(cur, stack_ids):
    """{stackId: member ids}, trashed photos left out."""
    cur.execute('SELECT "stackId", id FROM asset WHERE "stackId" = ANY(%s::uuid[]) '
                'AND "deletedAt" IS NULL', (list(stack_ids),))
    out = {}
    for s, a in cur.fetchall():
        out.setdefault(str(s), set()).add(str(a))
    return out


# ── learning what a person changed ───────────────────────────────────────────
def reconcile(state, cur, now, log=log):
    """Compare the stacks we made with what they are now.

    A photo taken out, or a whole stack undone, is a decision: those photos are
    never stacked together again. A stack edited in any way stops being ours.
    """
    for p in stackstate.planned(state):
        cur.execute('SELECT id FROM stack WHERE "primaryAssetId" = %s', (p["cover"],))
        row = cur.fetchone()
        if row and members_of(cur, [row[0]]).get(str(row[0])) == set(p["members"]):
            stackstate.record(state, str(row[0]), p["owner"], p["cover"], p["members"], now)
            log(f"adopted stack {row[0]}: Immich made it after we stopped waiting")
        elif row or now - p["at"] > IN_FLIGHT:
            stackstate.unplan(state, p["cover"])

    ours = stackstate.ours(state)
    if not ours:
        return
    cover_now, members_now = covers(cur, ours), members_of(cur, ours)
    where = current(cur, {a for s in ours.values() for a in s["members"]})
    for stack_id, s in ours.items():
        was, still = set(s["members"]), members_now.get(stack_id, set())
        # Deleting one frame of a burst is housekeeping, not a verdict on the stack.
        trashed = {a for a in was - still if a not in where}
        if (cover_now.get(stack_id) == s["cover"] and still == was - trashed):
            continue
        # Only photos that are loose now were taken out. A trashed photo, or one
        # moved to another stack, says nothing about likeness.
        loose = {a for a in was if where.get(a) == ""}
        stackstate.separate(
            state,
            [p for p in combinations(sorted(loose | (still & was)), 2) if loose & set(p)],
            now)
        gone = stack_id not in cover_now
        stackstate.mark(state, stack_id, "undone" if gone else "edited")
        log(f"stack {stack_id} was {'undone' if gone else 'edited'} by hand, leaving it alone")


# ── deciding ─────────────────────────────────────────────────────────────────
def judge(cur, state, photos, rules, now=None, quiet=0, patience=0, only=None,
          looked=frozenset()):
    """(proposals, verdict per photo id) for one owner's photos.

    Verdicts: single, alike, bulk, duplicates, settling, waiting, proposed.
    `now` is None for a scan of the past, where nothing is still arriving. `looked`
    are flagged photos already compared with their duplicates.
    """
    ours = stackstate.ours(state)
    separated = stackstate.separated(state)
    in_flight = {a for p in stackstate.planned(state) for a in p["members"]}
    held = stackstate.undecided_copies(state)
    verdict, todo, pairs = {}, [], []

    def say(ps, word):
        verdict.update((p.id, word) for p in ps)

    bulk = {p.id for r in runs(photos, rules.bulk_gap) if len(r) >= rules.bulk_run for p in r}
    for run in runs(photos, rules.gap):
        if only is not None and not any(p.id in only for p in run):
            continue
        say(run, "single")
        if len(run) < 2:
            continue
        say([p for p in run if p.id in bulk], "bulk")
        run = [p for p in run if p.id not in bulk]
        if len(run) < 2:
            continue
        if now is not None and now - max(p.uploaded for p in run) < quiet:
            say(run, "settling")
            continue
        if any(p.id in in_flight for p in run) or (now is not None and any(
                not p.embedded and now - p.uploaded < patience for p in run)):
            say(run, "waiting")
            continue
        candidates = [p for p in run if p.embedded and (not p.stack or p.stack in ours)]
        if len(candidates) > 1:
            todo.append(candidates)
            pairs += pairs_to_score(candidates, rules)

    likeness = similarities(cur, pairs)
    proposals = []
    for run in todo:
        near = {k: likeness[k] for k in map(frozenset, pairs_to_score(run, rules))
                if k in likeness}
        seeds = [ours[s]["members"] for s in sorted({p.stack for p in run if p.stack})]
        for g in group(run, near, rules, separated, seeds):
            new = [p for p in g if not p.stack]
            if not new:
                say(g, "alike")
                continue
            if any(p.id in held or (p.duplicate and p.id not in looked) for p in new):
                say(g, "duplicates")
                continue
            old = next((p.stack for p in g if p.stack), "")
            scores = [near[k] for k in map(frozenset, combinations([p.id for p in g], 2))
                      if k in near]
            proposals.append(Proposal(
                g, ours[old]["cover"] if old else cover(g), old,
                min(scores) if scores else 0.0))
            say(g, "proposed")
    return proposals, verdict


def look_for_copies(cfg, state, cur, owner, photos, now, opener=None):
    """Queue the pictures saved twice. Returns (how many are new, flagged ids seen)."""
    held, ours = stackstate.undecided_copies(state), stackstate.ours(state)
    shots = [s for s in copies.load(cur, [p.id for p in photos])
             if s.id not in held and (not s.stack or s.stack in ours)]
    try:
        groups, looked = copies.find(
            shots, lambda i: api.thumbnail(cfg, i, owner, opener),
            stackstate.separated(state, "notcopies"))
    except api.NoKeyForOwner:   # nothing could be trashed for them either
        return 0, frozenset()
    new = [stackstate.propose(state, owner, copies.row(g), now, "copies")
           for g in groups].count("new")
    return new, looked


# ── writing ──────────────────────────────────────────────────────────────────
def write(cfg, state, cur, owner, proposal, now, opener=None):
    """Create one stack. Returns its id, or None when the photos changed since."""
    ids = [proposal.cover] + [p.id for p in proposal.photos if p.id != proposal.cover]
    # Looked up again right before writing: creating a stack absorbs any other
    # whose cover is in the list, and strips the rest, without a word.
    if current(cur, ids) != {p.id: p.stack for p in proposal.photos}:
        return None
    if proposal.replaces:
        # The old cover, not the new one: a person may have picked another.
        old = stackstate.ours(state).get(proposal.replaces)
        if not old or covers(cur, [proposal.replaces]).get(proposal.replaces) != old["cover"]:
            return None
        if not members_of(cur, [proposal.replaces]).get(proposal.replaces, set()) <= set(ids):
            return None
    stackstate.plan(state, owner, proposal.cover, ids, now)
    try:
        stack_id, got = api.create_stack(cfg, ids, owner, opener=opener)
    except api.NoKeyForOwner as e:
        stackstate.unplan(state, proposal.cover)
        raise Refused(str(e))
    except urllib.error.HTTPError as e:
        if refusal(e):
            stackstate.unplan(state, proposal.cover)
            raise Refused(f"HTTP {e.code} (does the key belong to {owner} and allow "
                          "asset.update?)")
        raise
    stackstate.record(state, stack_id, owner, proposal.cover, got or ids, now,
                      replaces=proposal.replaces)
    return stack_id


def write_all(cfg, state, cur, owner, proposals, now, opener=None, log=log):
    """Write up to one batch. Returns (written, ids left for later, server down).

    A refused group is dropped, not retried: it would wake the server for the same
    no every time. A scan picks it up once the key is fixed.
    """
    written, later = 0, set()
    for n, p in enumerate(proposals):
        ids = {x.id for x in p.photos}
        if n >= cfg.stack_batch:
            later |= ids
            continue
        try:
            stack_id = write(cfg, state, cur, owner, p, now, opener=opener)
        except Refused as e:
            log(f"NOT stacked ({len(ids)} photos): {e}")
            continue
        except Exception as e:  # noqa: BLE001 - the server is down or overloaded:
            # stop here, since the rest would only add to its load.
            log(f"Immich did not answer, stopping this pass: {e}")
            for rest in proposals[n:]:
                later |= {x.id for x in rest.photos}
            return written, later, True
        if stack_id is None:
            later |= ids
            log("photos changed since they were judged, looking again next time")
            continue
        written += 1
        log(f"stack {stack_id}: {len(ids)} photos, similarity {p.similarity:.3f}"
            f"{' (grown)' if p.replaces else ''}")
    return written, later, False


def refusal(e):
    """Did Immich say no, rather than nothing?"""
    return isinstance(e, api.NoKeyForOwner) or (
        isinstance(e, urllib.error.HTTPError) and 400 <= e.code < 500
        and e.code not in (408, 429))


def settle_copies(cfg, state, cur, now, opener=None, log=log):
    """Trash the copies a person approved. Returns (refused, server down)."""
    def forget(q, why):
        ids = [p["id"] for p in q["photos"]]
        stackstate.drop(state, q["id"], "copies")
        stackstate.arrive(state, list(current(cur, ids)), now)
        log(f"copies {q['id']}: {why}, looking again")

    asked = stackstate.proposals(state, "pending", table="copies")
    where = current(cur, {p["id"] for q in asked for p in q["photos"]}) if asked else {}
    fine = {"", *stackstate.ours(state), *stackstate.taken_apart(state)}
    for q in asked:
        if any(where.get(p["id"]) not in fine for p in q["photos"]):
            forget(q, "photos changed")
    todo = stackstate.proposals(state, "approved", table="copies")[:COPIES_PER_PASS]
    if not todo:
        return 0, False
    try:
        if not api.trash_enabled(cfg, opener):
            log("copies NOT trashed: Immich's trash is off, so it would be for good")
            return len(todo), False
    except Exception as e:  # noqa: BLE001
        log(f"copies wait, could not ask Immich about its trash: {e}")
        return (len(todo), False) if refusal(e) else (0, True)
    refused = 0
    for q in todo:
        keep, ids = q["cover"], [p["id"] for p in q["photos"]]
        trash = [i for i in ids if i != keep]
        where = current(cur, ids)
        stacks = {s for s in where.values() if s}
        if set(where) == {keep}:        # done before, only the answer was lost
            stackstate.copies_gone(state, q, trash, now)
            continue
        ours = stackstate.ours(state)
        if len(where) < len(ids) or not stacks <= set(ours) | stackstate.taken_apart(state):
            forget(q, "photos changed")
            continue
        try:
            for s in stacks & set(ours):
                there = current(cur, ours[s]["members"])
                stackstate.take_apart(state, s, [i for i in ours[s]["members"] if i in there],
                                      q["photos"][0]["at"], now)
            if stacks:
                try:
                    api.delete_stacks(cfg, sorted(stacks), q["owner"], opener=opener)
                except Exception as e:
                    if refusal(e):
                        for s in stacks:
                            stackstate.put_together(state, s)
                    raise
            why = api.resolve_copies(cfg, keep, trash, q["owner"], opener=opener)
            if not why and set(current(cur, ids)) != {keep}:
                why = "Immich said yes, but the photos did not move"
        except Exception as e:  # noqa: BLE001
            if not refusal(e):      # still approved, so tried next pass
                log(f"Immich did not answer, stopping this pass: {e}")
                return refused, True
            why = str(e)
        if why:     # asked again on the page: only a person can tell what to do now
            refused += 1
            forget(q, f"NOT trashed: {why}")
            continue
        stackstate.copies_gone(state, q, trash, now)
        log(f"copies {q['id']}: kept {keep}, {len(trash)} to the trash")
    return refused, False


def settle_reviews(cfg, state, cur, now, opener=None, log=log):
    """Write what a person approved. Returns how many Immich refused.

    A stack whose photos changed since it was proposed is dropped, approved or not,
    and its photos are judged again: the answer was about a different stack.
    """
    queued = stackstate.proposals(state, "pending") + stackstate.proposals(state, "approved")
    if not queued:
        return 0
    where = current(cur, {p["id"] for q in queued for p in q["photos"]})

    def drop(q, why):
        stackstate.drop(state, q["id"])
        stackstate.arrive(state, [p["id"] for p in q["photos"]], now)
        log(f"review {q['id']}: {why}, looking again")

    def changed(q):
        return any(where.get(p["id"]) not in ("", q["replaces"]) for p in q["photos"])

    for q in stackstate.proposals(state, "pending"):
        if changed(q):
            drop(q, "photos changed")
    in_flight = {a for p in stackstate.planned(state) for a in p["members"]}
    refused = 0
    for q in stackstate.proposals(state, "approved")[:cfg.stack_batch]:
        if any(p["id"] in in_flight for p in q["photos"]):
            continue
        if changed(q):
            drop(q, "photos changed")
            continue
        p = Proposal([Photo(id=x["id"], at=x["at"], stack=where[x["id"]]) for x in q["photos"]],
                     q["cover"], q["replaces"], q["similarity"])
        try:
            stack_id = write(cfg, state, cur, q["owner"], p, now, opener=opener)
        except Refused as e:
            stackstate.drop(state, q["id"])
            refused += 1
            log(f"approved stack {q['id']} NOT written: {e}")
            continue
        except Exception as e:  # noqa: BLE001 - still approved, so tried next pass
            log(f"Immich did not answer, stopping this pass: {e}")
            break
        if stack_id is None:
            drop(q, "photos changed")
            continue
        stackstate.drop(state, q["id"])
        log(f"stack {stack_id}: {len(p.photos)} photos, approved")
    return refused


def announce(cfg, state, now, opener=None, send=notify.send, log=log):
    """One message per owner with stacks they have not heard of. Returns failures."""
    failed = 0
    fresh = {t: stackstate.unannounced(state, t) for t in stackstate.NO}
    for owner in sorted(set().union(*fresh.values())):
        new = sum(f.get(owner, 0) for f in fresh.values())
        if not notify.configured(cfg):
            log(f"{new} new stacks to review, and no [notify] to say so")
            continue
        bursts, twice = (len(stackstate.proposals(state, "pending", owner, t))
                         for t in ("proposals", "copies"))
        total = bursts + twice
        body = " and ".join(
            f"{n} {word}{'' if n == 1 else 's'}"
            for n, word in ((bursts, "burst"), (twice, "photo")) if n) + (
            " saved twice" if twice else "") + " to review"
        if new < total:
            body += f", {new} new"
        try:
            send(cfg, {"event": "stacks_to_review", "title": "Photo stacks", "body": body,
                       "url": reviewserver.link(cfg, state, owner),
                       "owner": owner, "count": total}, opener=opener)
        except Exception as e:  # noqa: BLE001 - not marked as told, so tried again
            log(f"could not notify: {e}")
            failed += 1
            continue
        stackstate.announced(state, owner, now)
        log(f"notified: {body}")
    return failed


def check_model(cfg, opener=None):
    """A threshold measured on one CLIP model means nothing on another."""
    live = api.clip_model(cfg, opener=opener)
    if live != cfg.stack_calibrated_for:
        raise SystemExit(
            f"Immich runs CLIP model {live!r}, but the stacking threshold was measured on "
            f"{cfg.stack_calibrated_for!r}. Review a dry run, then set [stack] threshold "
            "and calibrated_for.")


# ── commands ─────────────────────────────────────────────────────────────────
def scan(cfg, state, cur, owner, since, until, apply=False, review="", limit=0,
         now=None, opener=None, log=log, out=print, queue=False, only_copies=False):
    """Judge a stretch of the past."""
    now = time.time() if now is None else now
    owner_id, email = find_owner(cur, owner)
    reconcile(state, cur, now, log=log)
    photos = load_photos(cur, owner_id, since, until)
    looked = frozenset()
    if cfg.stack_copies:
        new, looked = look_for_copies(cfg, state, cur, email, photos, now, opener)
        out(f"  {new} pictures saved twice{' added to the review page' if queue or apply else ''}")
        if only_copies:
            # What Immich flagged and is no copy may be a burst: `run` judges it now.
            free = looked - stackstate.undecided_copies(state)
            stackstate.arrive(state, sorted(free), now)
            out(f"  {len(free)} flagged photos are not copies, to judge as bursts")
            return 0
    proposals, verdict = judge(cur, state, photos, rules_of(cfg), looked=looked)
    counts = {}
    for word in verdict.values():
        counts[word] = counts.get(word, 0) + 1
    out(f"  {len(photos)} photos, {len(proposals)} stacks proposed "
        f"({counts.get('proposed', 0)} photos)")
    for word, text in (("bulk", "in imports without real capture times"),
                       ("duplicates", "held back: there may be duplicates among them")):
        if counts.get(word):
            out(f"  {counts[word]} photos {text}")
    if limit:
        proposals = proposals[:limit]
    if review:
        stackreview.save(review, proposals, lambda i: api.thumbnail(cfg, i, email, opener))
        out(f"  review page: {review} (contains your photos)")
    if queue and not apply:
        check_model(cfg, opener)
        new = [stackstate.propose(state, email, stackreview.row(p), now)
               for p in proposals].count("new")
        out(f"  {new} stacks added to the review page")
        return 0
    if not apply:
        out("  dry run, nothing written")
        return 0
    check_model(cfg, opener)
    total = 0
    for i in range(0, len(proposals), max(cfg.stack_batch, 1)):
        part = proposals[i:i + cfg.stack_batch]
        written, _, down = write_all(cfg, state, cur, email, part, now, opener, log)
        total += written
        if down:
            break
    out(f"  {total} stacks written")
    return 0


def run_once(cfg, state, cur, apply=False, recent_days=0, now=None, opener=None, log=log,
             review=False):
    """Judge what arrived. With `recent_days`, first re-note recent uploads, which
    catches anything the workflow step missed."""
    now = time.time() if now is None else now
    if recent_days:
        for who in cfg.stack_owners:
            owner_id, _ = find_owner(cur, who)
            cur.execute(
                'SELECT id FROM asset WHERE "ownerId" = %s AND type = \'IMAGE\' '
                'AND visibility = \'timeline\' AND "deletedAt" IS NULL '
                'AND "stackId" IS NULL AND "createdAt" > to_timestamp(%s)',
                (owner_id, now - recent_days * 86400))
            stackstate.arrive(state, [str(r[0]) for r in cur.fetchall()], now)
    aged = stackstate.expire(state, cfg.max_age_days, now)
    if aged:
        log(f"gave up on {aged} photos never embedded in {cfg.max_age_days}d")
    # Before the early exit: an undone stack has to be learned while Immich still
    # has its photos where the person left them, not at the next upload.
    reconcile(state, cur, now, log=log)
    refused = 0
    if apply or review:
        refused, down = settle_copies(cfg, state, cur, now, opener, log)
        if not down:    # an approved stack may be waiting for the one it replaces to go
            refused += settle_reviews(cfg, state, cur, now, opener, log)
    asked = stackstate.due(state, now, ARRIVALS_PER_PASS)
    if not asked:
        log("nothing to look at")
        return 1 if refused else 0
    cur.execute(
        'SELECT a.id, a."ownerId", u.email, extract(epoch FROM a."fileCreatedAt") '
        'FROM asset a JOIN "user" u ON u.id = a."ownerId" '
        'WHERE a.id = ANY(%s::uuid[]) AND a."deletedAt" IS NULL', (asked,))
    by_owner, known = {}, set()
    for asset_id, owner_id, email, at in cur.fetchall():
        by_owner.setdefault((str(owner_id), email), []).append((float(at), str(asset_id)))
        known.add(str(asset_id))
    stackstate.done(state, [a for a in asked if a not in known])

    total, waiting, model_ok = 0, set(), False
    for (owner_id, email), arrived in sorted(by_owner.items()):
        only = {a for _, a in arrived}
        photos = {}
        for start, end in windows([at for at, _ in arrived], WINDOW):
            photos.update((p.id, p) for p in load_photos(cur, owner_id, start, end))
        looked = frozenset()
        if cfg.stack_copies:
            try:
                new, looked = look_for_copies(
                    cfg, state, cur, email, list(photos.values()), now, opener)
            except Exception as e:  # noqa: BLE001 - no pictures, no verdict
                log(f"could not compare photos, looking again later: {e}")
                stackstate.postpone(state, only, now)
                continue
            if new:
                log(f"{new} pictures saved twice, to review")
        proposals, verdict = judge(
            cur, state, list(photos.values()), rules_of(cfg), now=now,
            quiet=cfg.stack_quiet, patience=cfg.max_age_days * 86400, only=only,
            looked=looked)
        later = set()
        if apply and proposals:
            if not model_ok:
                check_model(cfg, opener)
                model_ok = True
            written, later, _ = write_all(cfg, state, cur, email, proposals, now, opener, log)
            total += written
        elif proposals and review:
            if not model_ok:
                check_model(cfg, opener)
                model_ok = True
            for p in proposals:
                got = stackstate.propose(state, email, stackreview.row(p), now)
                total += got == "new"
                if got == "busy":
                    later |= {x.id for x in p.photos}
        elif proposals:
            total += len(proposals)
            later = {p.id for x in proposals for p in x.photos}
        held = {a for a in only if verdict.get(a) == "waiting"}
        waiting |= held
        settling = {a for a in only if verdict.get(a) == "settling"}
        # A database look-up is cheap, so photos waiting for an embedding come back
        # within the half hour; a server that failed is given longer.
        stackstate.postpone(state, held, now, ceiling=1800)
        stackstate.postpone(state, only & later, now)
        stackstate.done(state, only - held - settling - later)
    if recent_days and waiting:
        # Only on the daily pass: this asks Immich a question, which wakes it.
        log(maybe_requeue_embeddings(cfg.with_(apply=apply or review), sorted(waiting), now, opener))
    did = "written" if apply else "to review" if review else "proposed (dry run)"
    log(f"{total} stacks {did}, {stackstate.waiting(state)} photos still to judge")
    return 1 if refused else 0


def windows(times, margin):
    """Merge [t - margin, t + margin] around every time into disjoint spans."""
    out = []
    for t in sorted(times):
        if out and t - margin <= out[-1][1]:
            out[-1][1] = t + margin
        else:
            out.append([t - margin, t + margin])
    return [tuple(w) for w in out]


def undo(cfg, state, cur, stack_ids=None, again=False, apply=False, now=None,
         opener=None, log=log, out=print):
    """Delete stacks we made and nobody edited. The photos stay where they are."""
    now = time.time() if now is None else now
    reconcile(state, cur, now, log=log)
    ours = stackstate.ours(state)
    chosen = list(ours) if stack_ids is None else [s for s in stack_ids if s in ours]
    for s in stack_ids or ():
        if s not in ours:
            out(f"  {s}: not ours, or edited since, left alone")
    if not apply:
        out(f"  would undo {len(chosen)} stacks (dry run)")
        return 0
    by_owner = {}
    for s in chosen:
        by_owner.setdefault(ours[s]["owner"], []).append(s)
    for owner, ids in sorted(by_owner.items()):
        for i in range(0, len(ids), 100):
            part = ids[i:i + 100]
            api.delete_stacks(cfg, part, owner, opener=opener)
            for s in part:
                stackstate.mark(state, s, "undone")
                if not again:
                    stackstate.separate_all(state, ours[s]["members"], now)
    if stack_ids is None:
        # Taken apart to trash a copy and not written again yet: do not bring it back.
        for q in stackstate.proposals(state, "approved"):
            if q["id"] in stackstate.taken_apart(state):
                stackstate.drop(state, q["id"])
                if not again:
                    stackstate.separate_all(state, [p["id"] for p in q["photos"]], now)
    out(f"  undid {len(chosen)} stacks"
        f"{'' if again else '; those photos will not be stacked together again'}")
    return 0


# ── entry point ──────────────────────────────────────────────────────────────
@contextmanager
def open_state(cfg, writable):
    """The real state under a lock, or a throwaway copy of it for a dry run."""
    if writable:
        with open(f"{cfg.stack_db}.lock", "w") as lock:
            # Waits: the daily pass and the five-minute one may meet.
            fcntl.flock(lock, fcntl.LOCK_EX)
            conn = stackstate.connect(cfg.stack_db)
            try:
                yield conn
            finally:
                conn.close()
        return
    copy = stackstate.connect(":memory:")
    try:
        try:
            real = sqlite3.connect(f"file:{cfg.stack_db}?mode=ro", uri=True)
        except sqlite3.OperationalError:
            real = None   # no state yet: a first dry run
        if real is not None:
            real.backup(copy)
            real.close()
        yield copy
    finally:
        copy.close()


def _day(text):
    try:
        return datetime.fromisoformat(text).replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a date: {text!r} (try 2026-10-01)")


def parse_args(argv):
    ap = argparse.ArgumentParser(prog="immich-clip-stack")
    ap.add_argument("--config", default=None, help="path to config.toml")
    sub = ap.add_subparsers(dest="command", required=True)

    def command(name, text):
        p = sub.add_parser(name, help=text)
        p.add_argument("--apply", action="store_true", help="write (default: dry run)")
        p.add_argument("--dry-run", action="store_true", help="overrides the config")
        return p
    s = command("scan", "judge photos already in the library")
    s.add_argument("--owner", required=True, help="email or user id")
    s.add_argument("--since", type=_day, default=0.0, help="taken from this day (UTC)")
    s.add_argument("--until", type=_day, default=None, help="taken before this day (UTC)")
    s.add_argument("--limit", type=int, default=0, help="keep the first N stacks")
    s.add_argument("--review", default="", metavar="FILE.html",
                   help="write a page showing every proposed stack")
    s.add_argument("--queue", action="store_true",
                   help="put the stacks on the review page instead of writing them")
    s.add_argument("--copies", action="store_true",
                   help="only look for pictures saved twice ([stack] copies = true)")
    r = command("run", "judge what the workflow step noted")
    r.add_argument("--recent-days", type=int, default=0,
                   help="also look at everything uploaded in the last N days")
    for p in (s, r):
        p.add_argument("--notify", action="store_true",
                       help="then tell people about stacks waiting for their review")
    u = command("undo", "take back stacks this tool made")
    which = u.add_mutually_exclusive_group(required=True)
    which.add_argument("--all", action="store_true")
    which.add_argument("--stack", action="append", metavar="ID")
    u.add_argument("--again", action="store_true",
                   help="allow stacking the same photos again (after a retune)")
    j = sub.add_parser("reject", help="never stack these photos together")
    j.add_argument("groups", nargs="+", metavar="ID,ID,...")
    return ap.parse_args(argv)


def main(argv=None, env=None, connect=None, opener=None):
    args = parse_args(sys.argv[1:] if argv is None else argv)
    cfg = load(args.config, env=env)
    if args.command == "reject":
        with open_state(cfg, True) as state:
            for g in args.groups:
                stackstate.separate_all(
                    state, [str(uuid.UUID(i)) for i in g.split(",")], time.time())
        print(f"  {len(args.groups)} groups will not be stacked")
        return 0
    if getattr(args, "copies", False) and not cfg.stack_copies:
        raise SystemExit("--copies needs [stack] copies = true")
    # Only the timer's command takes its default from the configuration: a scan or
    # an undo typed by hand writes when told to, never because a file said so.
    mode = ("off" if args.dry_run else "auto" if args.apply
            else cfg.stack_mode if args.command == "run"
            else "review" if getattr(args, "queue", False) else "off")
    apply, review = mode == "auto", mode == "review"
    if (apply or review) and not cfg.keys:
        raise SystemExit("no Immich API key — set IMMICH_API_KEY, or [[immich.keys]]")
    conn = (connect or connect_pg)(cfg)
    try:
        conn.autocommit = True
        cur = conn.cursor()
        if cfg.check_schema:
            schema.check(cur, schema.STACK_REQUIRED)
            if cfg.stack_copies:
                schema.check(cur, schema.COPIES_REQUIRED)
        with open_state(cfg, apply or review) as state:
            if args.command == "scan":
                until = time.time() if args.until is None else args.until
                code = scan(cfg, state, cur, args.owner, args.since, until, apply,
                            args.review, args.limit, opener=opener, queue=review,
                            only_copies=args.copies)
            elif args.command == "undo":
                return undo(cfg, state, cur, None if args.all else args.stack,
                            args.again, apply, opener=opener)
            else:
                code = run_once(cfg, state, cur, apply, args.recent_days, opener=opener,
                                review=review)
            if args.notify and (review or (apply and cfg.stack_copies)) and announce(cfg, state, time.time(), opener):
                code = 1
            return code
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
