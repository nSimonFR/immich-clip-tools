"""Auto-stack against a real Immich: real rows, real stacks, embeddings we chose.

Each test takes its photos in its own year, so none of them sees another's.
"""

import itertools
import json
import time

import pytest

from immich_clip import reviewserver, stack, stackstate
from test_end_to_end import EAST, NORTH

YEARS = itertools.count(1980)
MODEL = "ViT-B-32__openai"


@pytest.fixture
def burst(admin, image, embed, cur):
    """Upload photos taken at the given second offsets, all looking the same."""
    base = time.mktime((next(YEARS), 6, 1, 12, 0, 0, 0, 0, 0))

    def make(*offsets, look=NORTH, client=admin):
        out = []
        for s in offsets:
            asset = client.upload(image("burst"))
            embed(asset, look)
            # Set after the upload settles: Immich's metadata job rewrites the date.
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                cur.execute('SELECT 1 FROM asset_exif WHERE "assetId" = %s '
                            'AND "dateTimeOriginal" IS NOT NULL', (asset,))
                if cur.fetchone():
                    break
                time.sleep(0.3)
            cur.execute('UPDATE asset SET "fileCreatedAt" = to_timestamp(%s), '
                        'visibility = \'timeline\' WHERE id = %s', (base + s, asset))
            out.append(asset)
        return out
    return make


@pytest.fixture
def cfg(settings_for):
    # No ML server here, so the model is pinned rather than asked for.
    return settings_for(model=MODEL, stack_calibrated_for=MODEL, stack_quiet=0)


@pytest.fixture
def state(cfg):
    conn = stackstate.connect(cfg.stack_db)
    yield conn
    conn.close()


@pytest.fixture
def run(cfg, state, cur):
    def go(arrived=(), later=0, **kw):
        now = time.time() + later
        stackstate.arrive(state, arrived, now)
        stack.run_once(cfg, state, cur, apply=True, now=now, log=print, **kw)
    return go


def stack_of(cur, asset):
    cur.execute('SELECT "stackId" FROM asset WHERE id = %s', (asset,))
    return cur.fetchone()[0]


def cover_of(cur, stack_id):
    cur.execute('SELECT "primaryAssetId" FROM stack WHERE id = %s', (stack_id,))
    return str(cur.fetchone()[0])


def test_a_burst_becomes_one_stack(burst, run, cur):
    a, b, c = burst(0, 1, 2)
    run([a, b, c])
    assert stack_of(cur, a) and stack_of(cur, a) == stack_of(cur, b) == stack_of(cur, c)
    assert cover_of(cur, stack_of(cur, a)) == a


def test_review_page_shows_real_thumbnails_and_an_approval_makes_the_stack(
        burst, cfg, state, cur):
    a, b = burst(0, 1)
    now = time.time()
    stackstate.arrive(state, [a, b], now)
    assert stack.run_once(cfg, state, cur, review=True, now=now) == 0
    assert stack_of(cur, a) is None
    [p] = stackstate.proposals(state, "pending")
    path = f"/r/{stackstate.token_for(state, p['owner'])}"
    for size in ("thumbnail", "preview"):
        code, kind, data = reviewserver.answer(
            cfg, "GET", f"{path}/photo/{a}?size={size}", state=state)
        assert code == 200 and kind.startswith("image/") and data
    reviewserver.answer(cfg, "POST", path, json.dumps(
        {"approve": [p["id"]], "edits": {p["id"]: {"cover": b}}}).encode(), state=state)
    assert stack.run_once(cfg, state, cur, review=True, now=now) == 0
    assert stack_of(cur, a) == stack_of(cur, b) is not None
    assert cover_of(cur, stack_of(cur, a)) == b


def test_a_grown_stack_can_change_cover(burst, cfg, state, run, cur):
    a, b, late = burst(0, 1, 2)
    cur.execute("UPDATE asset SET visibility = 'archive' WHERE id = %s", (late,))
    run([a, b])
    cur.execute("UPDATE asset SET visibility = 'timeline' WHERE id = %s", (late,))
    now = time.time()
    stackstate.arrive(state, [late], now)
    stack.run_once(cfg, state, cur, review=True, now=now)
    [p] = stackstate.proposals(state, "pending")
    stackstate.decide(state, p["owner"], [p["id"]], [], now, {p["id"]: {"cover": late}})
    stack.run_once(cfg, state, cur, review=True, now=now)
    assert stack_of(cur, a) == stack_of(cur, b) == stack_of(cur, late) is not None
    assert cover_of(cur, stack_of(cur, a)) == late


def test_a_different_photo_in_the_same_seconds_stays_out(burst, run, cur):
    a, b = burst(0, 2)
    [other] = burst(1, look=EAST)
    run([a, b, other])
    assert stack_of(cur, a) == stack_of(cur, b) is not None
    assert stack_of(cur, other) is None


def test_a_late_photo_joins_and_no_empty_stack_is_left_behind(burst, run, cur):
    a, b = burst(5, 6)
    run([a, b])
    before = stack_of(cur, a)
    [late] = burst(1)
    run([late])
    assert stack_of(cur, a) == stack_of(cur, b) == stack_of(cur, late)
    assert cover_of(cur, stack_of(cur, a)) == a
    cur.execute("SELECT count(*) FROM stack WHERE id = %s", (before,))
    assert cur.fetchone()[0] == 0


def test_a_stack_made_by_hand_is_left_as_it_is(admin, burst, run, cur):
    mine = burst(0, 1)
    status, made = admin.post("/api/stacks", {"assetIds": mine})
    assert status in (200, 201)
    a, b = burst(2, 3)
    run([a, b])
    assert {str(stack_of(cur, i)) for i in mine} == {made["id"]}
    assert stack_of(cur, a) == stack_of(cur, b) != stack_of(cur, mine[0])


def test_a_stack_undone_in_immich_does_not_come_back(admin, burst, run, cur):
    a, b = burst(0, 1)
    run([a, b])
    status, _ = admin.delete(f"/api/stacks/{stack_of(cur, a)}")
    assert status in (200, 204)
    run([a, b])
    assert stack_of(cur, a) is None and stack_of(cur, b) is None


def test_a_photo_taken_out_in_immich_does_not_come_back(admin, burst, run, cur):
    a, b, c = burst(0, 1, 2)
    run([a, b, c])
    status, _ = admin.delete(f"/api/stacks/{stack_of(cur, a)}/assets/{c}")
    assert status in (200, 204)
    run([c])
    assert stack_of(cur, a) == stack_of(cur, b) is not None
    assert stack_of(cur, c) is None


def test_undo_unstacks_and_keeps_the_photos(cfg, state, burst, run, cur):
    a, b = burst(0, 1)
    run([a, b])
    stack.undo(cfg, state, cur, apply=True, log=print)
    assert stack_of(cur, a) is None and stack_of(cur, b) is None
    cur.execute('SELECT count(*) FROM asset WHERE id = ANY(%s::uuid[]) '
                'AND "deletedAt" IS NULL', ([a, b],))
    assert cur.fetchone()[0] == 2


def test_another_persons_photos_are_refused_and_not_retried(
        second_user, burst, run, state, cur):
    a, b = burst(0, 1, client=second_user)
    run([a, b])             # with the admin's key
    assert stack_of(cur, a) is None
    assert stackstate.waiting(state) == 0


def test_the_past_can_be_scanned_and_reviewed(admin, cfg, state, burst, cur, tmp_path):
    a, b = burst(0, 1)
    cur.execute('SELECT extract(epoch FROM "fileCreatedAt") FROM asset WHERE id = %s', (a,))
    at = float(cur.fetchone()[0])
    page, out = tmp_path / "review.html", []
    stack.scan(cfg, state, cur, admin.me()["email"], at - 60, at + 60,
               review=str(page), out=out.append)
    assert "1 stacks proposed" in out[0]
    assert a in page.read_text()
    assert stack_of(cur, a) is None


def test_a_copy_goes_to_the_trash_and_its_album_moves_over(
        admin, settings_for, state, embed, cur, tmp_path):
    from PIL import Image
    tiny = Image.effect_noise((6, 5), 90).convert("RGB")
    ids = []
    for size in ((800, 600), (320, 240)):
        path = tmp_path / f"{size[0]}.png"
        tiny.resize(size, Image.Resampling.BICUBIC).save(path)
        ids.append(admin.upload(str(path)))
        embed(ids[-1], NORTH)
    big, small = ids
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        cur.execute('SELECT count(*) FROM asset a JOIN asset_exif e ON e."assetId" = a.id '
                    'WHERE a.id = ANY(%s::uuid[]) AND a.thumbhash IS NOT NULL '
                    'AND a.width IS NOT NULL AND e."dateTimeOriginal" IS NOT NULL', (ids,))
        if cur.fetchone()[0] == 2:
            break
        time.sleep(0.5)
    cur.execute('UPDATE asset SET "fileCreatedAt" = \'1979-06-01\', visibility = \'timeline\' '
                'WHERE id = ANY(%s::uuid[])', (ids,))
    album = admin.create_album("copies", [small])
    cfg = settings_for(model=MODEL, stack_calibrated_for=MODEL, stack_quiet=0,
                       stack_mode="review", stack_copies=True, review_port=1)
    # Stacked first, as they would have been before copies were looked for.
    now = time.time()
    stackstate.arrive(state, ids, now)
    stack.run_once(cfg.with_(stack_copies=False), state, cur, apply=True, now=now, log=print)
    assert stack_of(cur, big)

    stackstate.arrive(state, [big], now)
    assert stack.run_once(cfg, state, cur, review=True, now=now, log=print) == 0
    [q] = stackstate.proposals(state, "pending", table="copies")
    assert q["cover"] == big
    stackstate.decide(state, q["owner"], [q["id"]], [], now, table="copies")
    assert stack.run_once(cfg, state, cur, review=True, now=now, log=print) == 0
    cur.execute('SELECT id, "deletedAt" IS NOT NULL, status, "stackId" FROM asset '
                'WHERE id = ANY(%s::uuid[])', (ids,))
    got = {str(r[0]): r[1:] for r in cur.fetchall()}
    assert got[big][0] is False and got[small][:2] == (True, "trashed")
    assert got[big][2] is None
    cur.execute('SELECT count(*) FROM album_asset WHERE "albumId" = %s AND "assetId" = %s',
                (album, big))
    assert cur.fetchone()[0] == 1
