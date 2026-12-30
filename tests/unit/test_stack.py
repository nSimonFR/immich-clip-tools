"""Auto-stack against a pretend Immich that behaves like the real one.

`World` stands in for the database and the stack endpoints, including the parts
that bite: a create absorbs any stack whose cover is in the list, and strips the
members of any other. The SQL itself is covered by the integration suite.
"""

import io
import json
import re
import sqlite3
import urllib.error
import uuid

import pytest

from fakes import ASSET, FakeConn, settings
from immich_clip import sidecar, stack, stackreview, stackstate
from immich_clip.stackgroup import Photo

ME = "me@example.com"
MODEL = "ViT-H-14-378-quickgelu__dfn5b"
NOW = 1_000_000.0


class World:
    """Photos, looks and stacks. Two photos are alike when their `look` matches."""

    def __init__(self):
        self.photos, self.look, self.stacks = {}, {}, {}
        self.creates, self.fail = [], None
        self.gone = set()

    def add(self, at, look="same", uploaded=0.0, **kw):
        i = str(uuid.UUID(int=len(self.photos) + 1))
        self.photos[i] = Photo(id=i, at=float(at), uploaded=uploaded, **kw)
        self.look[i] = look
        return i

    def put(self, i, **kw):
        self.photos[i] = Photo(**{**self.photos[i].__dict__, **kw})

    def live(self):
        return {i: p for i, p in self.photos.items() if i not in self.gone}

    # ── what stack.py reads ──
    def load_photos(self, cur, owner, start, end):
        return [p for p in self.live().values() if start <= p.at <= end]

    def similarities(self, cur, pairs):
        return {frozenset(p): 0.95 if self.look[p[0]] == self.look[p[1]] else 0.3
                for p in pairs}

    def current(self, cur, ids):
        return {i: self.photos[i].stack for i in ids if i in self.live()}

    def covers(self, cur, ids):
        return {s: self.stacks[s] for s in ids if s in self.stacks}

    def members_of(self, cur, ids):
        out = {}
        for i, p in self.live().items():
            if p.stack in ids:
                out.setdefault(p.stack, set()).add(i)
        return out

    # ── what Immich does ──
    def create(self, ids):
        absorbed = {s for s, c in self.stacks.items() if c in ids}
        ids = list(ids) + [i for i, p in self.photos.items()
                           if p.stack in absorbed and i not in ids]
        for s in absorbed:
            del self.stacks[s]
        s = str(uuid.uuid4())
        self.stacks[s] = ids[0]
        for i in ids:
            self.put(i, stack=s)
        return s, ids

    def unstack(self, s):
        del self.stacks[s]
        for i, p in list(self.photos.items()):
            if p.stack == s:
                self.put(i, stack="")

    def create_stack(self, cfg, ids, owner, opener=None):
        self.creates.append(list(ids))
        if self.fail:
            raise self.fail
        return self.create(ids)

    def delete_stacks(self, cfg, ids, owner, opener=None):
        for s in ids:
            self.unstack(s)

    def groups(self):
        return sorted(sorted(m) for m in self.members_of(None, list(self.stacks)).values())


class Cur:
    """The two statements stack.py runs outside its helpers."""

    def __init__(self, world):
        self.w, self.rows = world, []

    def execute(self, sql, params=()):
        if 'FROM asset a JOIN "user"' in sql:
            self.rows = [(i, "owner-1", ME, self.w.photos[i].at)
                         for i in params[0] if i in self.w.live()]
        elif 'FROM "user"' in sql:
            self.rows = [("owner-1", ME)]
        elif '"primaryAssetId" = %s' in sql:
            self.rows = [(s,) for s, c in self.w.stacks.items() if c == params[0]]
        elif '"createdAt" > to_timestamp' in sql:
            self.rows = [(i,) for i, p in self.w.live().items()
                         if not p.stack and p.uploaded > params[1]]
        else:
            raise AssertionError(sql)

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return self.rows


@pytest.fixture
def world(monkeypatch):
    w = World()
    for name in ("load_photos", "similarities", "current", "covers", "members_of"):
        monkeypatch.setattr(stack, name, getattr(w, name))
    monkeypatch.setattr(stack.api, "create_stack", w.create_stack)
    monkeypatch.setattr(stack.api, "delete_stacks", w.delete_stacks)
    return w


@pytest.fixture
def state():
    return stackstate.connect(":memory:")


@pytest.fixture
def cfg():
    return settings(api_key="k", model=MODEL, stack_owners=(ME,))


def go(world, state, cfg, arrived=(), now=NOW, apply=True, **kw):
    stackstate.arrive(state, arrived, now)
    logs = []
    stack.run_once(cfg, state, Cur(world), apply=apply, now=now, log=logs.append, **kw)
    return "\n".join(logs)


# ── the live path ────────────────────────────────────────────────────────────
def test_a_burst_becomes_a_stack_with_its_first_photo_as_the_cover(world, state, cfg):
    a, b, c = world.add(0), world.add(1), world.add(2)
    go(world, state, cfg, [a, b, c])
    assert world.groups() == [sorted([a, b, c])]
    assert list(world.stacks.values()) == [a]
    assert stackstate.waiting(state) == 0


def test_a_burst_still_arriving_is_left_until_it_goes_quiet(world, state, cfg):
    a, b = world.add(0, uploaded=NOW - 10), world.add(1, uploaded=NOW - 10)
    go(world, state, cfg, [a, b])
    assert not world.stacks and stackstate.waiting(state) == 2
    go(world, state, cfg, now=NOW + 400)
    assert world.groups() == [sorted([a, b])]


def test_a_burst_missing_an_embedding_waits_whole_rather_than_stacking_part(world, state, cfg):
    a, b, c = world.add(0), world.add(1), world.add(2, embedded=False, uploaded=NOW - 900)
    go(world, state, cfg, [a, b, c])
    assert not world.stacks and stackstate.waiting(state) == 3
    world.put(c, embedded=True)
    go(world, state, cfg, now=NOW + 3600)
    assert world.groups() == [sorted([a, b, c])]


def test_a_photo_that_will_never_be_embedded_stops_blocking_its_burst(world, state, cfg):
    a, b = world.add(0), world.add(1)
    world.add(2, embedded=False, uploaded=NOW - 40 * 86400)
    go(world, state, cfg, [a, b])
    assert world.groups() == [sorted([a, b])]


def test_a_late_photo_joins_and_the_cover_stays(world, state, cfg):
    a, b = world.add(5), world.add(6)
    go(world, state, cfg, [a, b])
    late = world.add(1)     # taken BEFORE the current cover
    go(world, state, cfg, [late], now=NOW + 1000)
    assert world.groups() == [sorted([a, b, late])]
    assert list(world.stacks.values()) == [a]
    assert len(stackstate.ours(state)) == 1


def test_a_repeated_upload_event_changes_nothing(world, state, cfg):
    a, b = world.add(0), world.add(1)
    go(world, state, cfg, [a, b])
    go(world, state, cfg, [a, b, a], now=NOW + 1000)
    assert len(world.creates) == 1


def test_a_dry_run_writes_nothing(world, state, cfg):
    a, b = world.add(0), world.add(1)
    assert "1 stacks proposed (dry run)" in go(world, state, cfg, [a, b], apply=False)
    assert not world.creates


def test_an_import_is_written_a_batch_at_a_time(world, state, cfg):
    ids = [world.add(100 * n + k) for n in range(5) for k in (0, 1)]
    cfg = cfg.with_(stack_batch=2)
    go(world, state, cfg, ids)
    assert len(world.stacks) == 2
    for n in range(1, 4):
        go(world, state, cfg, now=NOW + n * 86400)
    assert len(world.stacks) == 5


def test_the_daily_pass_finds_what_the_step_missed(world, state, cfg):
    a, b = world.add(0, uploaded=NOW - 9000), world.add(1, uploaded=NOW - 9000)
    go(world, state, cfg, recent_days=3)
    assert world.groups() == [sorted([a, b])]


# ── what must never be touched ───────────────────────────────────────────────
def test_a_stack_made_by_hand_is_never_absorbed_or_stripped(world, state, cfg):
    mine = [world.add(0), world.add(1)]
    s, _ = world.create(mine)
    a, b = world.add(2), world.add(3)
    go(world, state, cfg, [a, b])
    assert world.members_of(None, [s])[s] == set(mine)
    assert world.groups() == sorted([sorted(mine), sorted([a, b])])


def test_flagged_duplicates_are_held_back(world, state, cfg):
    a, b = world.add(0, duplicate=True), world.add(1, duplicate=True)
    go(world, state, cfg, [a, b])
    assert not world.stacks


def test_an_import_without_real_dates_is_skipped(world, state, cfg):
    ids = [world.add(n * 0.2) for n in range(30)]
    go(world, state, cfg, ids)
    assert not world.stacks and stackstate.waiting(state) == 0


def test_a_photo_stacked_by_hand_between_judging_and_writing_is_left(world, state, cfg):
    a, b = world.add(0), world.add(1)
    [p], _ = stack.judge(None, state, list(world.photos.values()), stack.rules_of(cfg))
    s, _ = world.create([b, world.add(500)])
    assert stack.write(cfg, state, None, ME, p, NOW) is None
    assert world.photos[b].stack == s and not world.creates


# ── what a person decided ────────────────────────────────────────────────────
def test_an_undone_stack_is_never_made_again(world, state, cfg):
    a, b = world.add(0), world.add(1)
    go(world, state, cfg, [a, b])
    world.unstack(next(iter(world.stacks)))
    go(world, state, cfg, [a, b], now=NOW + 1000)
    assert not world.stacks


def test_a_photo_taken_out_stays_out_and_the_rest_is_left_alone(world, state, cfg):
    a, b, c = world.add(0), world.add(1), world.add(2)
    go(world, state, cfg, [a, b, c])
    world.put(c, stack="")
    go(world, state, cfg, [c], now=NOW + 1000)
    assert world.groups() == [sorted([a, b])]
    assert not stackstate.ours(state)


def test_a_changed_cover_makes_the_stack_theirs(world, state, cfg):
    a, b = world.add(0), world.add(1)
    go(world, state, cfg, [a, b])
    world.stacks[next(iter(world.stacks))] = b
    late = world.add(2)
    go(world, state, cfg, [late], now=NOW + 1000)
    assert list(world.stacks.values()) == [b] and world.photos[late].stack == ""


def test_deleting_one_photo_is_not_a_verdict_on_the_others(world, state, cfg):
    a, b, c = world.add(0), world.add(1), world.add(2)
    go(world, state, cfg, [a, b, c])
    world.gone.add(c)
    go(world, state, cfg, now=NOW + 1000)
    assert len(stackstate.ours(state)) == 1
    assert not stackstate.separated(state)


# ── failures ─────────────────────────────────────────────────────────────────
def http_error(code):
    return urllib.error.HTTPError("u", code, "no", {}, io.BytesIO(b""))


def test_a_refusal_is_not_asked_again(world, state, cfg):
    a, b = world.add(0), world.add(1)
    world.fail = http_error(400)
    assert "NOT stacked" in go(world, state, cfg, [a, b])
    go(world, state, cfg, now=NOW + 86400)
    assert len(world.creates) == 1 and stackstate.waiting(state) == 0


def test_a_server_that_is_down_ends_the_pass_and_is_retried_later(world, state, cfg):
    ids = [world.add(100 * n + k) for n in range(3) for k in (0, 1)]
    world.fail = http_error(503)
    go(world, state, cfg, ids)
    assert len(world.creates) == 1 and stackstate.waiting(state) == 6
    world.fail = None
    go(world, state, cfg, now=NOW + 60)          # too soon
    assert len(world.creates) == 1
    go(world, state, cfg, now=NOW + 86400)
    assert len(world.stacks) == 3


def test_a_stack_immich_finished_after_a_timeout_is_still_ours(world, state, cfg):
    a, b = world.add(0), world.add(1)
    world.fail = TimeoutError("slow")
    go(world, state, cfg, [a, b])
    world.fail = None
    s, _ = world.create([a, b])
    go(world, state, cfg, now=NOW + 1000)
    assert list(stackstate.ours(state)) == [s]
    assert len(world.creates) == 1


def test_nothing_is_written_when_the_clip_model_changed(world, state, cfg):
    a, b = world.add(0), world.add(1)
    with pytest.raises(SystemExit, match="measured on"):
        go(world, state, cfg.with_(model="ViT-B-32__openai"), [a, b])
    assert not world.creates and stackstate.waiting(state) == 2


# ── undo, scan, review ───────────────────────────────────────────────────────
def test_undo_takes_back_ours_and_only_ours(world, state, cfg):
    theirs = [world.add(500), world.add(501)]
    world.create(theirs)
    a, b = world.add(0), world.add(1)
    go(world, state, cfg, [a, b])
    out = []
    stack.undo(cfg, state, Cur(world), now=NOW, out=out.append)
    assert len(world.stacks) == 2           # dry run
    stack.undo(cfg, state, Cur(world), apply=True, now=NOW, out=out.append)
    assert world.groups() == [sorted(theirs)]
    go(world, state, cfg, [a, b], now=NOW + 1000)
    assert world.groups() == [sorted(theirs)]


def test_undo_again_allows_restacking_after_a_retune(world, state, cfg):
    a, b = world.add(0), world.add(1)
    go(world, state, cfg, [a, b])
    stack.undo(cfg, state, Cur(world), again=True, apply=True, now=NOW, out=lambda m: None)
    go(world, state, cfg, [a, b], now=NOW + 1000)
    assert world.groups() == [sorted([a, b])]


def test_a_scan_is_a_dry_run_unless_told_otherwise(world, state, cfg, tmp_path, monkeypatch):
    world.add(0, name="<b>.jpg"), world.add(1)
    monkeypatch.setattr(stack.api, "thumbnail", lambda *a: ("image/webp", b"x"))
    page = tmp_path / "r.html"
    out = []
    stack.scan(cfg, state, Cur(world), ME, 0, NOW, review=str(page), out=out.append,
               log=lambda m: None, now=NOW)
    assert not world.creates and "1 stacks proposed" in out[0]
    text = page.read_text()
    assert "&lt;b&gt;.jpg" in text and "<b>.jpg" not in text
    assert page.stat().st_mode & 0o077 == 0
    stack.scan(cfg, state, Cur(world), ME, 0, NOW, apply=True, out=out.append,
               log=lambda m: None, now=NOW)
    assert len(world.stacks) == 1


def test_a_missing_thumbnail_does_not_lose_the_page():
    p = stack.Proposal([Photo("a", 0.0), Photo("b", 1.0)], "a", "", 0.9)

    def broken(i):
        raise OSError("gone")
    assert stackreview.render([p], broken).count("<figure") == 2


# ── the route and the command line ───────────────────────────────────────────
def test_the_route_notes_an_upload_and_refuses_anything_that_is_not_an_id(tmp_path):
    cfg = settings(state_dir=str(tmp_path))
    note = sidecar.routes(cfg)["/stack"]
    assert note({"assetId": ASSET}) == {"noted": True}
    assert note({"assetId": ASSET.upper()}) == {"noted": True}
    assert note({"assetId": "'; drop"})["noted"] is False
    assert note({})["noted"] is False
    assert stackstate.waiting(stackstate.connect(cfg.stack_db)) == 1


def test_a_dry_run_leaves_the_state_file_as_it_was(tmp_path):
    cfg = settings(state_dir=str(tmp_path))
    with stack.open_state(cfg, writable=False) as s:
        stackstate.arrive(s, [ASSET], 0)
    assert not (tmp_path / "stacks.sqlite").exists()
    with stack.open_state(cfg, writable=True) as s:
        stackstate.arrive(s, [ASSET], 0)
    with stack.open_state(cfg, writable=False) as s:
        assert stackstate.waiting(s) == 1
        stackstate.done(s, [ASSET])
    real = sqlite3.connect(cfg.stack_db)
    assert real.execute("SELECT count(*) FROM arrivals").fetchone()[0] == 1


def test_only_the_timer_command_writes_because_the_config_says_so(tmp_path, monkeypatch):
    seen = {}
    monkeypatch.setattr(stack.schema, "check", lambda *a: None)
    monkeypatch.setattr(stack, "scan", lambda c, s, cur, o, a, b, apply, *r, **k:
                        seen.update(scan=apply) or 0)
    monkeypatch.setattr(stack, "run_once", lambda c, s, cur, apply, *r, **k:
                        seen.update(run=apply) or 0)
    env = {"IMMICH_CLIP_STACK_MODE": "auto", "IMMICH_API_KEY": "k",
           "IMMICH_CLIP_STATE_DIR": str(tmp_path)}
    connect = lambda cfg: FakeConn()  # noqa: E731
    stack.main(["scan", "--owner", ME], env=env, connect=connect)
    stack.main(["run"], env=env, connect=connect)
    assert seen == {"scan": False, "run": True}
    stack.main(["run", "--dry-run"], env=env, connect=connect)
    assert seen["run"] is False


def test_reject_records_the_groups_copied_from_the_review_page(tmp_path):
    a, b, c = (str(uuid.UUID(int=n)) for n in (1, 2, 3))
    env = {"IMMICH_CLIP_STATE_DIR": str(tmp_path)}
    stack.main(["reject", f"{a},{b},{c}"], env=env)
    apart = stackstate.separated(stackstate.connect(str(tmp_path / "stacks.sqlite")))
    assert len(apart) == 3


def test_the_api_puts_the_cover_first_and_uses_the_owners_key():
    from fakes import FakeOpener, json_reply
    from immich_clip import api
    opener = FakeOpener([json_reply({"id": "s", "assets": [{"id": "a"}, {"id": "b"}]}, 201)])
    assert api.create_stack(settings(api_key="k"), ["a", "b"], ME, opener) == ("s", ["a", "b"])
    assert opener.last.full_url.endswith("/api/stacks")
    assert opener.body_of() == {"assetIds": ["a", "b"]}
    assert re.search("x-api-key", json.dumps(dict(opener.last.header_items())), re.I)


def test_a_long_outing_is_not_mistaken_for_an_import(world, state, cfg):
    ids = [world.add(30 * i, look=str(i // 2)) for i in range(30)]
    copied = [world.add(100_000 + i) for i in range(30)]
    go(world, state, cfg, ids + copied)
    assert len(world.stacks) == 15 and not any(world.photos[i].stack for i in copied)
