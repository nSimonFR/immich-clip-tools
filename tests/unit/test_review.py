"""Asking a person first: the queue, the page, the notification."""

import json
import threading
import urllib.error
import urllib.request

import pytest

from fakes import FakeOpener, json_reply, settings
from immich_clip import config, notify, reviewserver, stack, stackreview, stackstate
from test_stack import ME, MODEL, NOW, Cur, World, go, state, world  # noqa: F401

THEM = "them@example.com"


@pytest.fixture
def cfg():
    return settings(api_key="k", model=MODEL, stack_owners=(ME,), stack_mode="review",
                    review_url="https://photos.example", notify_webhook="https://hook.example/x")


def pending(state):  # noqa: F811
    return stackstate.proposals(state, "pending")


def ask(world, state, cfg, *arrived, now=NOW):  # noqa: F811
    return go(world, state, cfg, arrived, now=now, apply=False, review=True)


def say(state, now=NOW, owner=ME, approve=(), wrong=()):  # noqa: F811
    return stackstate.decide(state, owner, approve, wrong, now)


# ── the queue ────────────────────────────────────────────────────────────────
def test_nothing_is_written_until_somebody_approves(world, state, cfg):  # noqa: F811
    a, b = world.add(0), world.add(1)
    ask(world, state, cfg, a, b)
    assert not world.creates and stackstate.waiting(state) == 0
    [p] = pending(state)
    ask(world, state, cfg, now=NOW + 600)
    assert not world.creates
    assert say(state, approve=[p["id"]]) == {"approved": 1, "wrong": 0}
    ask(world, state, cfg, now=NOW + 900)
    assert world.groups() == [sorted([a, b])]
    assert len(stackstate.ours(state)) == 1 and not stackstate.proposals(state, "approved")


def test_a_wrong_stack_is_never_proposed_again(world, state, cfg):  # noqa: F811
    a, b = world.add(0), world.add(1)
    ask(world, state, cfg, a, b)
    say(state, wrong=[pending(state)[0]["id"]])
    ask(world, state, cfg, a, b, now=NOW + 900)
    assert not pending(state) and not world.creates


def test_a_late_photo_replaces_the_pending_stack_and_voids_the_old_answer(
        world, state, cfg):  # noqa: F811
    a, b = world.add(0), world.add(1)
    ask(world, state, cfg, a, b)
    old = pending(state)[0]["id"]
    c = world.add(2)
    ask(world, state, cfg, c, now=NOW + 900)
    [p] = pending(state)
    assert {x["id"] for x in p["photos"]} == {a, b, c}
    assert say(state, approve=[old]) == {"approved": 0, "wrong": 0}


def test_an_approved_stack_whose_photos_changed_is_not_written(world, state, cfg):  # noqa: F811
    a, b = world.add(0), world.add(1)
    ask(world, state, cfg, a, b)
    say(state, approve=[pending(state)[0]["id"]])
    world.create([a, world.add(900)])           # stacked by hand meanwhile
    ask(world, state, cfg, now=NOW + 900)
    assert not world.creates and not stackstate.proposals(state, "approved")


def test_a_photo_arriving_before_an_approved_stack_is_written_joins_afterwards(
        world, state, cfg):  # noqa: F811
    a, b = world.add(0), world.add(1)
    ask(world, state, cfg, a, b)
    say(state, approve=[pending(state)[0]["id"]])
    world.fail = TimeoutError("down")
    c = world.add(2)
    ask(world, state, cfg, c, now=NOW + 900)
    assert not world.stacks and stackstate.waiting(state) == 1
    world.fail = None
    ask(world, state, cfg, now=NOW + 9000)      # adopts nothing, writes the approved one
    ask(world, state, cfg, now=NOW + 90000)
    assert world.groups() == [sorted([a, b])]
    assert {x["id"] for x in pending(state)[0]["photos"]} == {a, b, c}


def test_a_refusal_is_reported_and_not_repeated(world, state, cfg):  # noqa: F811
    a, b = world.add(0), world.add(1)
    ask(world, state, cfg, a, b)
    say(state, approve=[pending(state)[0]["id"]])
    world.fail = urllib.error.HTTPError("u", 403, "no", {}, None)
    logs = []
    assert stack.run_once(cfg, state, Cur(world), review=True, now=NOW + 900,
                          log=logs.append) == 1
    assert "HTTP 403" in "".join(logs)
    ask(world, state, cfg, now=NOW + 1800)
    assert len(world.creates) == 1


def test_you_can_only_decide_your_own_stacks(world, state, cfg):  # noqa: F811
    ask(world, state, cfg, world.add(0), world.add(1))
    i = pending(state)[0]["id"]
    assert say(state, owner=THEM, approve=[i], wrong=[i]) == {"approved": 0, "wrong": 0}
    assert pending(state)


def test_a_scan_can_fill_the_queue(world, state, cfg):  # noqa: F811
    world.add(0), world.add(1)
    for _ in range(2):
        stack.scan(cfg, state, Cur(world), ME, 0, NOW, queue=True, now=NOW,
                   out=lambda m: None, log=lambda m: None)
    assert len(pending(state)) == 1 and not world.creates


# ── the notification ─────────────────────────────────────────────────────────
def test_one_message_with_a_link_then_silence_until_something_new(world, state, cfg):  # noqa: F811
    sent = []

    def tell():
        return stack.announce(cfg, state, NOW, send=lambda c, e, opener: sent.append(e),
                              log=lambda m: None)
    tell()
    assert not sent
    ask(world, state, cfg, world.add(0), world.add(1))
    tell(), tell()
    [e] = sent
    assert e["event"] == "stacks_to_review" and e["count"] == 1 and e["owner"] == ME
    assert e["body"] == "1 burst to review"
    assert e["url"] == f"https://photos.example/r/{stackstate.token_for(state, ME)}"
    ask(world, state, cfg, world.add(500), world.add(501), now=NOW + 900)
    tell()
    assert sent[1]["body"] == "2 bursts to review, 1 new"


def test_a_failed_message_is_sent_again(world, state, cfg):  # noqa: F811
    ask(world, state, cfg, world.add(0), world.add(1))

    def down(*a, **k):
        raise RuntimeError("down")
    assert stack.announce(cfg, state, NOW, send=down, log=lambda m: None) == 1
    assert stackstate.unannounced(state) == {ME: 1}


def test_the_webhook_gets_json_and_its_address_stays_out_of_errors(cfg):
    opener = FakeOpener([json_reply({})])
    notify.send(cfg, {"title": "t"}, opener=opener)
    assert opener.last.full_url == cfg.notify_webhook and opener.body_of() == {"title": "t"}

    def broken(req, timeout=None):
        raise OSError(f"cannot reach {req.full_url}")
    with pytest.raises(RuntimeError) as e:
        notify.send(cfg, {}, opener=broken)
    assert "hook.example" not in str(e.value)


def test_the_command_gets_the_same_json_on_stdin(tmp_path):
    out = tmp_path / "got"
    cfg = settings(notify_command=("/bin/sh", "-c", f"cat > '{out}'"))
    notify.send(cfg, {"title": "t"})
    assert json.loads(out.read_text()) == {"title": "t"}
    with pytest.raises(RuntimeError, match="exited 3"):
        notify.send(settings(notify_command=("/bin/sh", "-c", "exit 3")), {})


# ── the served page ──────────────────────────────────────────────────────────
def call(cfg, state, method, target, body=b"", thumbnail=None):  # noqa: F811
    return reviewserver.answer(cfg, method, target, body, state=state,
                               thumbnail=thumbnail or (lambda *a, **k: ("image/webp", b"img")))


def test_a_link_shows_only_its_owners_waiting_photos(world, state, cfg):  # noqa: F811
    a, b, stranger = world.add(0, name="<x>__SCRIPT__"), world.add(1), world.add(900)
    ask(world, state, cfg, a, b)
    mine, theirs = (f"/r/{stackstate.token_for(state, o)}" for o in (ME, THEM))
    code, _, page = call(cfg, state, "GET", mine)
    assert code == 200 and a.encode() in page
    assert b"<x>" not in page and page.count(b"addEventListener(\"click\", async") == 1
    assert call(cfg, state, "GET", f"{mine}/photo/{a}")[2] == b"img"
    assert call(cfg, state, "GET", f"{mine}/photo/{stranger}")[0] == 404
    assert b"Nothing to review" in call(cfg, state, "GET", theirs)[2]
    assert call(cfg, state, "GET", f"{theirs}/photo/{a}")[0] == 404
    for bad in ("/", "/r/", "/r/" + "x" * 32, "/classify", mine + "/../x"):
        assert call(cfg, state, "GET", bad)[0] == 404


def test_the_button_records_the_decision(world, state, cfg):  # noqa: F811
    ask(world, state, cfg, *(world.add(t) for t in (0, 1, 500, 501)))
    good, bad = (p["id"] for p in pending(state))
    path = f"/r/{stackstate.token_for(state, ME)}"
    body = json.dumps({"approve": [good], "wrong": [bad]}).encode()
    code, _, reply = call(cfg, state, "POST", path, body)
    assert code == 200 and json.loads(reply) == {"approved": 1, "wrong": 1}
    assert b"1 approved" in call(cfg, state, "GET", path)[2]
    for junk in (b"", b"[]", b'{"approve": 3}'):
        assert call(cfg, state, "POST", path, junk)[0] == 400


def test_only_images_and_known_sizes_pass_through(world, state, cfg):  # noqa: F811
    a, b = world.add(0), world.add(1)
    ask(world, state, cfg, a, b)
    path, sizes = f"/r/{stackstate.token_for(state, ME)}/photo/{a}", []

    def thumb(cfg, i, owner, size):
        sizes.append(size)
        return "text/html", b"<script>"
    assert call(cfg, state, "GET", path + "?size=preview", thumbnail=thumb)[0] == 502
    call(cfg, state, "GET", path + "?size=original", thumbnail=thumb)
    assert sizes == ["preview", "thumbnail"]


def test_the_real_listener_answers_and_hides_its_errors(tmp_path, capfd):
    cfg = settings(state_dir=str(tmp_path), review_port=1, api_key="k")
    s = stackstate.connect(cfg.stack_db)
    token = stackstate.token_for(s, ME)
    server = reviewserver.ThreadingHTTPServer(("127.0.0.1", 0), reviewserver.make_handler(cfg))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        with urllib.request.urlopen(f"{base}/r/{token}") as r:
            assert b"Nothing to review" in r.read()
            assert r.headers["Cache-Control"] == "no-store"
            assert r.headers["Referrer-Policy"] == "no-referrer"
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(f"{base}/classify")
        assert e.value.code == 404
    finally:
        server.shutdown()
        server.server_close()
    assert token not in "".join(capfd.readouterr())


def test_the_page_is_off_unless_configured():
    assert reviewserver.start(settings()) is None


# ── configuration ────────────────────────────────────────────────────────────
def test_review_and_notify_settings_load(tmp_path):
    f = tmp_path / "c.toml"
    f.write_text('[stack]\nmode = "review"\n[review]\nlisten = ":9000"\nurl = "https://h/"\n'
                 '[notify]\nwebhook_file = "/secret"\ncommand = ["prog", "x"]\n')
    cfg = config.load(str(f), env={}, read_file=lambda p: "https://hook")
    assert (cfg.stack_mode, cfg.review_addr, cfg.review_port, cfg.review_url) == (
        "review", "127.0.0.1", 9000, "https://h")
    assert cfg.notify_webhook == "https://hook" and cfg.notify_command == ("prog", "x")


@pytest.mark.parametrize("text", ['[stack]\nmode = "yes"', '[notify]\ncommand = "rm -rf"'])
def test_a_wrong_setting_is_an_error(tmp_path, text):
    f = tmp_path / "c.toml"
    f.write_text(text)
    with pytest.raises(config.ConfigError):
        config.load(str(f), env={})


def test_doctor_says_when_nobody_would_hear_of_a_review(cfg):
    from immich_clip import doctor
    assert [ok for ok, *_ in doctor.check_review(cfg.with_(review_port=1))] == [True, True]
    assert [ok for ok, *_ in doctor.check_review(cfg.with_(notify_webhook=""))] == [False, False]


# ── correcting a stack instead of refusing it ────────────────────────────────
def test_a_chosen_cover_and_a_removed_photo_are_respected(world, state, cfg):  # noqa: F811
    a, b, c = world.add(0), world.add(1), world.add(2)
    ask(world, state, cfg, a, b, c)
    i = pending(state)[0]["id"]
    path = f"/r/{stackstate.token_for(state, ME)}"
    call(cfg, state, "POST", path, json.dumps(
        {"approve": [i], "edits": {i: {"cover": c, "remove": [a, "not-in-it"]}}}).encode())
    ask(world, state, cfg, now=NOW + 900)
    assert world.groups() == [sorted([b, c])] and list(world.stacks.values()) == [c]
    ask(world, state, cfg, a, now=NOW + 1800)
    assert not pending(state)                       # the photo taken out stays out


def test_a_nonsense_edit_cannot_break_a_stack(world, state, cfg):  # noqa: F811
    a, b = world.add(0), world.add(1)
    ask(world, state, cfg, a, b)
    i = pending(state)[0]["id"]
    stackstate.decide(state, ME, [i], [], NOW, {i: {"cover": "elsewhere"}})
    assert stackstate.proposals(state, "approved")[0]["cover"] == a


def test_removing_all_but_one_photo_means_no(world, state, cfg):  # noqa: F811
    a, b = world.add(0), world.add(1)
    ask(world, state, cfg, a, b)
    i = pending(state)[0]["id"]
    assert stackstate.decide(state, ME, [i], [], NOW, {i: {"remove": [a]}}) == {
        "approved": 0, "wrong": 1}


def test_a_grown_stack_can_change_cover_but_not_lose_photos(world, state, cfg):  # noqa: F811
    a, b = world.add(0), world.add(1)
    ask(world, state, cfg, a, b)
    say(state, approve=[pending(state)[0]["id"]])
    c = world.add(2)
    ask(world, state, cfg, now=NOW + 900)
    ask(world, state, cfg, c, now=NOW + 1800)
    i = pending(state)[0]["id"]
    stackstate.decide(state, ME, [i], [], NOW, {i: {"cover": c, "remove": [a]}})
    ask(world, state, cfg, now=NOW + 2700)
    assert world.groups() == [sorted([a, b, c])] and list(world.stacks.values()) == [c]
