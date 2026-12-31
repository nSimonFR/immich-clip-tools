"""The review page, served: open the link, mark what is wrong, approve the rest.

    GET  /r/<token>                 the stacks and copies waiting for this person
    GET  /r/<token>/photo/<id>      one of THEIR photos (?size=preview for a big one)
    POST /r/<token> {"approve": [id], "wrong": [id],
                     "edits": {id: {"cover": photo, "remove": [photo]}}}
         For copies, "cover" is the file to keep and "remove" the ones that are no copy.

It listens on its own port, so publishing it does not publish the sidecar, whose
routes trust whoever can reach them. The token is the only authorization: it names
one owner, and shows nothing but the photos waiting for that owner's decision.

Nothing here writes to Immich. Approvals go to the state file, and the next
`immich-clip-stack run` acts on them, so there is one writer and one lock.
"""

import json
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from . import api, copies, stackreview, stackstate
from .logs import logger

log = logger("immich-clip-review")

PER_PAGE = 40
COPIES_PER_PAGE = 60
MAX_BODY = 1 << 20
ROUTE = re.compile(r"/r/([\w-]{20,})(?:/photo/([0-9a-f-]{36}))?/?")
#: Opening the page asks for every thumbnail at once, and may be what wakes Immich.
FETCHES = threading.BoundedSemaphore(4)


def link(cfg, state, owner):
    """The address to send someone, or "" when the page is not published."""
    if not cfg.review_url:
        return ""
    return f"{cfg.review_url}/r/{stackstate.token_for(state, owner)}"


def answer(cfg, method, target, body=b"", state=None, thumbnail=None):
    """(status, content type, bytes) for one request."""
    conn = state or stackstate.connect(cfg.stack_db)
    try:
        return _answer(cfg, conn, method, target, body, thumbnail or api.thumbnail)
    finally:
        if state is None:
            conn.close()


def _answer(cfg, state, method, target, body, thumbnail):
    url = urlsplit(target)
    m = ROUTE.fullmatch(url.path)
    owner = m and stackstate.owner_of(state, m[1])
    if not owner:
        return 404, "text/plain", b"not found"
    token, photo = m[1], m[2]
    waiting = stackstate.proposals(state, "pending", owner)
    twice = stackstate.proposals(state, "pending", owner, "copies")

    if photo:
        if method != "GET" or not any(p["id"] == photo for w in waiting + twice for p in w["photos"]):
            return 404, "text/plain", b"not found"
        size = "preview" if parse_qs(url.query).get("size") == ["preview"] else "thumbnail"
        with FETCHES:
            kind, data = thumbnail(cfg, photo, owner, size=size)
        if not kind.startswith("image/"):
            return 502, "text/plain", b"not an image"
        return 200, kind, data

    if method == "POST":
        try:
            req = json.loads(body)
            approve, wrong = ([str(i) for i in req.get(k) or []] for k in ("approve", "wrong"))
            edits = {str(i): {"cover": str(e.get("cover") or ""),
                              "remove": [str(p) for p in e.get("remove") or []]}
                     for i, e in (req.get("edits") or {}).items()}
        except (ValueError, AttributeError, TypeError):
            return 400, "text/plain", b"bad request"
        total = {"approved": 0, "wrong": 0}
        for table, mine in (("proposals", False), ("copies", True)):
            yes, no = ([i for i in ids if i.startswith(copies.ID) == mine]
                       for ids in (approve, wrong))
            done = stackstate.decide(state, owner, yes, no, time.time(), edits, table)
            log(f"{table}: {done['approved']} approved, {done['wrong']} marked wrong")
            total = {k: total[k] + done[k] for k in total}
        return 200, "application/json", json.dumps(total).encode()

    page = stackreview.page(
        waiting[:PER_PAGE], len(waiting), token,
        len(stackstate.proposals(state, "approved", owner)),
        twice[:COPIES_PER_PAGE], len(twice),
        len(stackstate.proposals(state, "approved", owner, "copies")))
    return 200, "text/html; charset=utf-8", page.encode()


def make_handler(cfg, answer_fn=answer):
    class H(BaseHTTPRequestHandler):
        timeout = 60

        def log_message(self, *a):   # the path holds the token
            pass

        def _serve(self, body=b""):
            try:
                code, kind, data = answer_fn(cfg, self.command, self.path, body)
            except Exception as e:  # noqa: BLE001 - one bad photo must not kill the server
                log(f"{self.command} failed: {type(e).__name__}: {e}")
                code, kind, data = 502, "text/plain", b"Immich did not answer"
            self.send_response(code)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(data)))
            photo = code == 200 and kind.startswith("image/")
            self.send_header("Cache-Control", "private, max-age=3600" if photo else "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Robots-Tag", "noindex")
            self.send_header("Content-Security-Policy",
                             "default-src 'none'; img-src 'self'; connect-src 'self'; "
                             "style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
                             "frame-ancestors 'none'; base-uri 'none'")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            self._serve()

        def do_POST(self):
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                n = -1
            if not 0 <= n <= MAX_BODY:
                return self.send_error(413)
            self._serve(self.rfile.read(n))

    return H


def start(cfg, server_class=ThreadingHTTPServer):
    """Serve in the background, next to the sidecar. None when not configured."""
    if not cfg.review_port:
        return None
    server = server_class((cfg.review_addr, cfg.review_port), make_handler(cfg))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    log(f"review page on {cfg.review_addr}:{cfg.review_port}")
    return server
