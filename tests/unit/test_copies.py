"""The same picture saved twice: finding it, asking, and moving one to the trash."""

import io
import json
import math
import random
import urllib.error

import pytest
from PIL import Image, ImageOps

from fakes import FakeOpener, json_reply, settings
from immich_clip import api, config, copies, reviewserver, stack, stackstate
from immich_clip.copies import Shot
from test_stack import ME, MODEL, NOW, Cur, World, go, state, world  # noqa: F401


def scene(seed, size=(400, 300)):
    """A smooth made-up picture; another seed is another picture."""
    r = random.Random(seed)
    tiny = Image.new("RGB", (6, 5))
    tiny.putdata([tuple(r.randrange(256) for _ in "rgb") for _ in range(30)])
    return tiny.resize(size, Image.Resampling.BICUBIC)


def encoded(im, quality=85):
    out = io.BytesIO()
    im.save(out, "JPEG", quality=quality)
    return out.getvalue()


def thumbhash(im):
    """The reference encoder (github.com/evanw/thumbhash), opaque pictures only."""
    im = ImageOps.contain(im, (100, 100))
    w, h = im.size
    raw = im.tobytes()
    px = [tuple(c / 255 for c in raw[i:i + 3]) for i in range(0, len(raw), 3)]
    chans = {"l": [sum(p) / 3 for p in px], "p": [(p[0] + p[1]) / 2 - p[2] for p in px],
             "q": [p[0] - p[1] for p in px]}

    def encode(ch, nx, ny):
        ac = []
        for cy in range(ny):
            for cx in range(nx):
                if cx * ny >= nx * (ny - cy):
                    continue
                f = sum(v * math.cos(math.pi / w * cx * (i % w + .5))
                        * math.cos(math.pi / h * cy * (i // w + .5))
                        for i, v in enumerate(chans[ch])) / (w * h)
                if cx or cy:
                    ac.append(f)
                else:
                    dc = f
        scale = max(map(abs, ac))
        return dc, [.5 + .5 / scale * a if scale else .5 for a in ac], scale
    n = max(w, h)
    lx, ly = max(1, round(7 * w / n)), max(1, round(7 * h / n))
    (ld, la, ls), (pd, pa, ps), (qd, qa, qs) = (
        encode("l", max(3, lx), max(3, ly)), encode("p", 3, 3), encode("q", 3, 3))
    head = (round(63 * ld) | round(31.5 + 31.5 * pd) << 6 | round(31.5 + 31.5 * qd) << 12
            | round(31 * ls) << 18)
    wide = w > h
    tail = (ly if wide else lx) | round(63 * ps) << 3 | round(63 * qs) << 9 | wide << 15
    nib = [round(15 * a) for a in la + pa + qa]
    nib += [0] * (len(nib) % 2)
    return head.to_bytes(3, "little") + tail.to_bytes(2, "little") + bytes(
        a | b << 4 for a, b in zip(nib[::2], nib[1::2]))


# ── same picture or not ──────────────────────────────────────────────────────
def look(*pictures, **kw):
    """Shots 'a', 'b', ... of these pictures, and what `find` says about them."""
    shots = [Shot(chr(97 + i), 0.0, sketch=thumbhash(im), **{k: v[i] for k, v in kw.items()})
             for i, im in enumerate(pictures)]
    data = {s.id: encoded(im) for s, im in zip(shots, pictures)}
    groups, looked = copies.find(shots, lambda i: ("image/jpeg", data[i]))
    return [[s.id for s in g] for g in groups], looked


def test_a_resized_copy_is_found_and_another_picture_is_not():
    a, b = scene(1), scene(2)
    small = Image.open(io.BytesIO(encoded(a.resize((200, 150)), 40)))
    assert look(a, small, b)[0] == [["a", "b"]]


def test_a_black_and_white_version_is_not_a_copy():
    a = scene(1)
    grey = a.convert("L").convert("RGB")
    assert look(a, grey)[0] == []
    assert not copies.same_picture(copies.shrink(encoded(a)), copies.shrink(encoded(grey)))


def test_a_raw_file_and_its_jpeg_are_both_kept():
    a = scene(1)
    assert look(a, a, name=["x.NEF", "x.jpg"])[0] == []
    assert look(a, a, name=["x.png", "x.jpg"])[0] == [["a", "b"]]


def test_time_or_immich_has_to_bring_them_together():
    a = scene(1)
    data = encoded(a)

    def shots(at, group=""):
        return [Shot("a", 0, sketch=thumbhash(a), group=group),
                Shot("b", at, sketch=thumbhash(a), group=group)]
    fetch = lambda i: ("image/jpeg", data)  # noqa: E731
    assert copies.find(shots(3600), fetch) == ([], set())
    groups, looked = copies.find(shots(3600, "g"), fetch)
    assert len(groups) == 1 and looked == {"a", "b"}
    assert copies.find(shots(3600, "g"), fetch, {frozenset("ab")}) == ([], {"a", "b"})


def test_a_huge_group_is_not_looked_at_and_stays_flagged():
    a = scene(1)
    many = [Shot(f"{n:03}", n * 0.2, sketch=thumbhash(a), group="g") for n in range(31)]
    assert copies.find(many, None) == ([], set())


def test_a_missing_thumbnail_is_no_verdict_and_a_busy_server_is_an_error():
    a = thumbhash(scene(1))
    shots = [Shot("a", 0, sketch=a, group="g"), Shot("b", 0, sketch=a, group="g")]

    def answer(code):
        def fetch(i):
            raise urllib.error.HTTPError("u", code, "no", {}, None)
        return fetch
    assert copies.find(shots, answer(404)) == ([], set())
    assert copies.find(shots, lambda i: ("image/webp", b"torn")) == ([], set())
    with pytest.raises(urllib.error.HTTPError):
        copies.find(shots, answer(503))


def test_the_file_to_keep():
    big = Shot("a", 0, width=4000, height=3000, size=10, camera="X")
    assert copies.keeper([big, Shot("b", 0, width=800, height=600, size=99)]) == big
    assert copies.keeper([big, Shot("c", 0, width=4000, height=3000, size=99)]) == big
    live = Shot("d", 0, width=4000, height=3000, motion=True)
    assert copies.keeper([big, live]) == live


# ── the whole way ────────────────────────────────────────────────────────────
@pytest.fixture
def cfg():
    return settings(api_key="k", model=MODEL, stack_owners=(ME,), stack_mode="review",
                    stack_copies=True, review_port=1, review_url="https://photos.example",
                    notify_webhook="https://hook.example/x")


@pytest.fixture
def lib(world, monkeypatch):  # noqa: F811
    """World, where photos given the same `picture` are copies of each other."""
    world.picture, world.resolved, world.trash, world.no = {}, [], True, ""
    sketches = {}

    def shot(p):
        n = world.picture.get(p.id, p.id)
        if n not in sketches:
            sketches[n] = scene(n)
        return Shot(p.id, p.at, p.name, 100 * len(p.name), 100, stack=p.stack,
                    group="g" if p.duplicate else "", sketch=thumbhash(sketches[n]))

    def resolve(cfg, keep, trash, owner, opener=None):
        assert not any(world.photos[i].stack for i in [keep, *trash])
        world.resolved.append((keep, list(trash)))
        if world.fail:
            raise world.fail
        if not world.no:
            world.gone |= set(trash)
        return world.no
    monkeypatch.setattr(stack.copies, "load", lambda cur, ids: [
        shot(p) for p in world.live().values() if p.id in ids or p.duplicate])
    monkeypatch.setattr(stack.api, "thumbnail", lambda cfg, i, owner, opener=None: (
        "image/jpeg", encoded(sketches[world.picture.get(i, i)])))
    monkeypatch.setattr(stack.api, "trash_enabled", lambda cfg, opener=None: world.trash)
    monkeypatch.setattr(stack.api, "resolve_copies", resolve)
    return world


def add(lib, at, picture=None, **kw):
    i = lib.add(at, **kw)
    lib.picture[i] = picture or i
    return i


def ask(lib, state, cfg, *arrived, now=NOW):  # noqa: F811
    return go(lib, state, cfg, arrived, now=now, apply=False, review=True)


def twice(state, status="pending"):  # noqa: F811
    return stackstate.proposals(state, status, table="copies")


def bursts(state):  # noqa: F811
    return [{p["id"] for p in q["photos"]} for q in stackstate.proposals(state, "pending")]


def say(state, approve=(), wrong=(), **edits):  # noqa: F811
    return stackstate.decide(state, ME, approve, wrong, NOW, edits.get("edits"), "copies")


def test_a_copy_goes_first_and_the_burst_is_judged_without_it(lib, state, cfg):  # noqa: F811
    a, small, b = add(lib, 0, "x", name="long"), add(lib, 0, "x", name="s"), add(lib, 5)
    ask(lib, state, cfg, a, small, b)
    [q] = twice(state)
    assert q["cover"] == a and not bursts(state)
    ask(lib, state, cfg, now=NOW + 300)
    assert not lib.resolved                      # nothing before somebody says yes
    say(state, [q["id"]])
    ask(lib, state, cfg, now=NOW + 600)
    assert lib.resolved == [(a, [small])] and not twice(state, "approved")
    assert bursts(state) == [{a, b}]


def test_the_person_can_keep_the_other_file(lib, state, cfg):  # noqa: F811
    a, small = add(lib, 0, "x", name="long"), add(lib, 0, "x", name="s")
    ask(lib, state, cfg, a, small)
    i = twice(state)[0]["id"]
    say(state, [i], edits={i: {"cover": small}})
    ask(lib, state, cfg, now=NOW + 600)
    assert lib.resolved == [(small, [a])]


def test_not_a_copy_is_remembered_and_may_be_a_burst(lib, state, cfg):  # noqa: F811
    a, b = add(lib, 0, "x"), add(lib, 0, "x")
    ask(lib, state, cfg, a, b)
    say(state, wrong=[twice(state)[0]["id"]])
    ask(lib, state, cfg, now=NOW + 600)
    assert not twice(state) and not lib.resolved and bursts(state) == [{a, b}]


def test_a_flagged_burst_is_stacked_once_it_was_compared(lib, state, cfg):  # noqa: F811
    a, b = add(lib, 0, duplicate=True), add(lib, 5, duplicate=True)
    ask(lib, state, cfg.with_(stack_copies=False), a, b)
    assert not bursts(state)
    ask(lib, state, cfg, a, b, now=NOW + 600)
    assert not twice(state) and bursts(state) == [{a, b}]


def test_a_scan_for_copies_only_frees_the_flagged_bursts(lib, state, cfg):  # noqa: F811
    a, b = add(lib, 0, "x"), add(lib, 0, "x")
    c, d = add(lib, 900, duplicate=True), add(lib, 905, duplicate=True)
    add(lib, 5000), add(lib, 5001)               # a burst nobody asked about
    stack.scan(cfg, state, Cur(lib), ME, 0, NOW, queue=True, now=NOW, only_copies=True,
               out=lambda m: None, log=lambda m: None)
    assert {p["id"] for p in twice(state)[0]["photos"]} == {a, b} and not bursts(state)
    ask(lib, state, cfg, now=NOW + 600)
    assert bursts(state) == [{c, d}]


def stacked(lib, state, cfg, *ids):  # noqa: F811
    go(lib, state, cfg.with_(stack_copies=False), ids)
    assert lib.groups() == [sorted(ids)]


def test_copies_inside_our_stack_leave_it_and_the_rest_is_restacked(
        lib, state, cfg):  # noqa: F811
    small, a, b = add(lib, 0, "x", name="s"), add(lib, 0, "x", name="long"), add(lib, 5)
    stacked(lib, state, cfg, small, a, b)
    ask(lib, state, cfg, a, now=NOW + 600)
    say(state, [twice(state)[0]["id"]])
    ask(lib, state, cfg, now=NOW + 1200)
    assert lib.gone == {small} and lib.groups() == [sorted([a, b])]
    assert list(lib.stacks.values()) == [a]      # the kept file took over the cover
    ask(lib, state, cfg, now=NOW + 1800)
    assert not bursts(state) and not stackstate.separated(state)


def test_a_stack_that_was_only_copies_disappears(lib, state, cfg):  # noqa: F811
    a, b = add(lib, 0, "x"), add(lib, 0, "x")
    stacked(lib, state, cfg, a, b)
    ask(lib, state, cfg, a, now=NOW + 600)
    say(state, [twice(state)[0]["id"]])
    ask(lib, state, cfg, now=NOW + 1200)
    assert not lib.stacks and len(lib.gone) == 1


def test_a_hand_made_stack_is_never_opened(lib, state, cfg):  # noqa: F811
    a, b = add(lib, 0, "x"), add(lib, 0, "x")
    lib.create([a, b])
    ask(lib, state, cfg, a, b)
    assert not twice(state)


def test_a_crash_half_way_is_finished_next_time(lib, state, cfg):  # noqa: F811
    small, a, b = add(lib, 0, "x", name="s"), add(lib, 0, "x", name="long"), add(lib, 5)
    stacked(lib, state, cfg, small, a, b)
    ask(lib, state, cfg, a, now=NOW + 600)
    say(state, [twice(state)[0]["id"]])
    lib.fail = TimeoutError("down")
    ask(lib, state, cfg, now=NOW + 1200)
    assert not lib.gone and twice(state, "approved")
    lib.gone.add(small)                          # Immich did it, the answer was lost
    lib.fail = None
    ask(lib, state, cfg, now=NOW + 1800)
    assert lib.groups() == [sorted([a, b])] and not twice(state, "approved")


def test_nothing_is_deleted_for_good(lib, state, cfg):  # noqa: F811
    a, b = add(lib, 0, "x"), add(lib, 0, "x")
    ask(lib, state, cfg, a, b)
    say(state, [twice(state)[0]["id"]])
    lib.trash = False
    assert "trash is off" in ask(lib, state, cfg, now=NOW + 600)
    assert not lib.resolved and twice(state, "approved")


def approved_in_a_stack(lib, state, cfg):  # noqa: F811
    """A stack of [small, a, b], where small is a copy of a and may go."""
    ids = small, a, b = add(lib, 0, "x", name="s"), add(lib, 0, "x", name="long"), add(lib, 5)
    stacked(lib, state, cfg, *ids)
    ask(lib, state, cfg, a, now=NOW + 600)
    say(state, [twice(state)[0]["id"]])
    return ids


def test_a_refusal_keeps_the_stack_and_asks_again(lib, state, cfg):  # noqa: F811
    ids = approved_in_a_stack(lib, state, cfg)
    lib.no = "no permission"
    assert "NOT trashed: no permission" in ask(lib, state, cfg, now=NOW + 1200)
    assert not lib.gone and lib.groups() == [sorted(ids)]
    ask(lib, state, cfg, now=NOW + 1800)
    assert len(lib.resolved) == 1 and len(twice(state)) == 1


def refuse(*args, **kw):
    raise urllib.error.HTTPError("u", 403, "no", {}, None)


def test_a_stack_immich_will_not_undo_stays_ours(lib, state, cfg, monkeypatch):  # noqa: F811
    ids = approved_in_a_stack(lib, state, cfg)
    monkeypatch.setattr(stack.api, "delete_stacks", refuse)
    ask(lib, state, cfg, now=NOW + 1200)
    assert [set(s["members"]) for s in stackstate.ours(state).values()] == [set(ids)]
    assert not stackstate.proposals(state, "approved") and not lib.resolved


def test_a_frame_trashed_earlier_does_not_dissolve_the_stack(lib, state, cfg):  # noqa: F811
    small, a, b, c = (add(lib, 0, "x", name="s"), add(lib, 0, "x", name="long"),
                      add(lib, 5), add(lib, 6))
    stacked(lib, state, cfg, small, a, b, c)
    ask(lib, state, cfg, a, now=NOW + 600)
    lib.gone.add(c)
    say(state, [twice(state)[0]["id"]])
    ask(lib, state, cfg, now=NOW + 1200)
    assert lib.groups() == [sorted([a, b])]


def test_not_knowing_about_the_trash_does_not_hold_up_bursts(
        lib, state, cfg, monkeypatch):  # noqa: F811
    a, b, c, d = add(lib, 0, "x"), add(lib, 0, "x"), add(lib, 900), add(lib, 901)
    ask(lib, state, cfg, a, b, c, d)
    say(state, [twice(state)[0]["id"]])
    stackstate.decide(state, ME, [stackstate.proposals(state, "pending")[0]["id"]], [], NOW)
    monkeypatch.setattr(stack.api, "trash_enabled", refuse)
    ask(lib, state, cfg, now=NOW + 600)
    assert lib.groups() == [sorted([c, d])] and not lib.resolved


def test_a_copy_trashed_by_hand_leaves_the_page_and_frees_the_burst(
        lib, state, cfg):  # noqa: F811
    a, small, b = add(lib, 0, "x", name="long"), add(lib, 0, "x", name="s"), add(lib, 5)
    ask(lib, state, cfg, a, small, b)
    lib.gone.add(small)
    ask(lib, state, cfg, now=NOW + 600)
    assert not twice(state) and bursts(state) == [{a, b}]


def test_undoing_everything_includes_a_stack_about_to_come_back(
        lib, state, cfg):  # noqa: F811
    approved_in_a_stack(lib, state, cfg)
    lib.fail = TimeoutError("down")
    ask(lib, state, cfg, now=NOW + 1200)
    stack.undo(cfg, state, Cur(lib), apply=True, now=NOW + 1300, out=lambda m: None,
               log=lambda m: None)
    lib.fail = None
    ask(lib, state, cfg, now=NOW + 1800)
    ask(lib, state, cfg, now=NOW + 2400)
    assert not lib.stacks and not bursts(state)


def test_unreachable_thumbnails_postpone_the_verdict(lib, state, cfg, monkeypatch):  # noqa: F811
    a, b = add(lib, 0, "x"), add(lib, 0, "x")

    def down(*args, **kw):
        raise TimeoutError("down")
    monkeypatch.setattr(stack.api, "thumbnail", down)
    ask(lib, state, cfg, a, b)
    assert stackstate.waiting(state) == 2 and not bursts(state)


# ── the page and the message ─────────────────────────────────────────────────
def test_the_page_shows_both_kinds_and_records_both_answers(lib, state, cfg):  # noqa: F811
    a, b = add(lib, 0, "x", name="<b>"), add(lib, 0, "x", name="IMG.jpg")
    c, d = add(lib, 900), add(lib, 901)
    ask(lib, state, cfg, a, b, c, d)
    sent = []
    stack.announce(cfg, state, NOW, send=lambda c, e, opener: sent.append(e), log=print)
    assert sent[0]["body"] == "1 burst and 1 photo saved twice to review"
    path = f"/r/{stackstate.token_for(state, ME)}"

    def call(method, target=path, body=b""):
        return reviewserver.answer(cfg, method, target, body, state=state,
                                   thumbnail=lambda *a, **k: ("image/webp", b"img"))
    page = call("GET")[2].decode()
    assert "1 photo saved twice" in page and "1 stack to review" in page and "<b>&" not in page
    assert call("GET", f"{path}/photo/{a}")[2] == b"img"
    [q], [s] = twice(state), stackstate.proposals(state, "pending")
    reply = call("POST", body=json.dumps(
        {"approve": [q["id"]], "wrong": [s["id"]]}).encode())[2]
    assert json.loads(reply) == {"approved": 1, "wrong": 1}
    assert len(twice(state, "approved")) == 1
    assert stackstate.separated(state) == {frozenset((c, d))}
    assert not stackstate.separated(state, "notcopies")


# ── Immich's own calls ───────────────────────────────────────────────────────
def test_resolving_names_every_photo_in_a_group_of_its_own(cfg):
    opener = FakeOpener([json_reply({}), json_reply([{"id": "g", "success": True}])])
    assert api.resolve_copies(cfg, "k", ["t"], ME, opener) == ""
    put, post = opener.body_of(0), opener.body_of(1)["groups"][0]
    assert put == {"ids": ["k", "t"], "duplicateId": post["duplicateId"]}
    assert post["keepAssetIds"] == ["k"] and post["trashAssetIds"] == ["t"]
    opener = FakeOpener([json_reply({}), json_reply([{"success": False, "error": "nope"}])])
    assert api.resolve_copies(cfg, "k", ["t"], ME, opener) == "nope"


def test_copies_need_the_page():
    with pytest.raises(config.ConfigError):
        settings(stack_mode="review", stack_copies=True)
