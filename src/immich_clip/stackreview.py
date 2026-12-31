"""The page showing proposed stacks, for a person to judge.

Two uses, one look. `save` writes a self-contained file, thumbnails included, that
opens anywhere and ends in a command to copy. `page` is what the review server
sends, and its button records the decision itself.
"""

import base64
import html
import os
from datetime import datetime, timezone

from .stackgroup import group_id

PAGE = """<!doctype html>
<html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Photos to review</title>
<style>
:root{color-scheme:light dark;--line:#8884;--bad:#c62828;--go:#1f6fd0}
*{box-sizing:border-box}
body{font:16px/1.45 system-ui,sans-serif;margin:0 auto;max-width:1200px;padding:16px 16px 130px}
h1,h2{font-size:22px;margin:0 0 4px}
h2{margin-top:28px}
p{margin:0 0 14px}
section{border-top:1px solid var(--line);padding:14px 0}
section.wrong .row{opacity:.3;pointer-events:none}
figure.out img{opacity:.25}
figure.out .pick,.cover .pick{visibility:hidden}
.tools{display:flex;gap:6px;padding-top:4px}
.tools button{font-size:14px;padding:6px 10px}
header{display:flex;gap:12px;align-items:center;margin-bottom:8px}
header span{flex:1;font-size:14px}
.row{display:flex;gap:8px;overflow-x:auto}
figure{margin:0;flex:none}
img{height:min(230px,42vw);min-width:90px;display:block;border-radius:6px;background:#8882}
figcaption{font-size:13px;opacity:.75;padding-top:3px}
figcaption b{color:#c62828;color:light-dark(#c62828,#ff8a80)}
.copies figure:not(.cover):not(.out) img{filter:grayscale(1);opacity:.55}
.copies figcaption{max-width:240px;overflow-wrap:anywhere}
.cover img{outline:3px solid var(--go);outline-offset:-3px}
button{font:inherit;min-height:44px;padding:6px 16px;border-radius:6px;border:1px solid var(--line);cursor:pointer}
section.wrong header button{background:var(--bad);color:#fff}
#go{background:var(--go);color:#fff;border:0;width:100%;font-weight:600}
#go:disabled{opacity:.5}
footer{position:fixed;inset:auto 0 0;padding:12px 16px calc(12px + env(safe-area-inset-bottom));background:Canvas;border-top:1px solid var(--line)}
code{font-size:13px;user-select:all;word-break:break-all;display:block;max-height:80px;overflow:auto}
</style>
__BODY__
<script>
for (const t of document.querySelectorAll("time"))
  t.textContent = new Date(t.dateTime).toLocaleString([], {dateStyle: "medium", timeStyle: "short"});
const all = [...document.querySelectorAll("section")];
const wrong = () => all.filter(s => s.classList.contains("wrong"));
document.addEventListener("click", e => {
  const b = e.target.closest("section header button"); if (!b) return;
  const on = b.closest("section").classList.toggle("wrong");
  b.textContent = on ? "Marked wrong" : b.dataset.off;
  b.setAttribute("aria-pressed", on);
  update();
});
__SCRIPT__
</script>
</html>
"""

FILE_SCRIPT = """
function update() {
  const ids = wrong().map(s => s.dataset.ids);
  document.getElementById("n").textContent = ids.length + " marked wrong";
  document.getElementById("cmd").textContent =
    ids.length ? "immich-clip-stack reject " + ids.join(" ") : "";
}
"""

LIVE_SCRIPT = """
const go = document.getElementById("go"), note = document.getElementById("note");
const photos = s => [...s.querySelectorAll("figure")];
const outs = s => photos(s).filter(f => f.classList.contains("out"));
document.addEventListener("click", e => {
  const b = e.target.closest(".tools button"); if (!b) return;
  const f = b.closest("figure"), s = f.closest("section");
  if (b.classList.contains("pick")) {
    photos(s).forEach(x => x.classList.toggle("cover", x === f));
  } else {
    if (!f.classList.contains("out") && photos(s).length - outs(s).length <= 2) {
      note.textContent = `Two photos have to stay. Use "${s.querySelector("header button").dataset.off}" instead.`; return;
    }
    b.textContent = f.classList.toggle("out") ? "Put back" : b.dataset.off;
    if (f.classList.contains("out") && f.classList.contains("cover")) {
      f.classList.remove("cover");
      photos(s).find(x => !x.classList.contains("out")).classList.add("cover");
    }
  }
  update();
});
const edit = s => ({cover: s.querySelector(".cover").dataset.photo,
                    remove: outs(s).map(f => f.dataset.photo)});
function update() {
  note && (note.textContent = "");
  const w = wrong().length, ok = all.filter(s => !s.classList.contains("wrong"));
  const twice = ok.filter(s => s.classList.contains("copies"));
  const files = twice.reduce((n, s) => n + photos(s).length - outs(s).length - 1, 0);
  const text = [files && `trash ${files} ${files === 1 ? "copy" : "copies"}`,
    ok.length - twice.length && `stack ${ok.length - twice.length}`,
    w && `reject ${w}`].filter(Boolean).join(", ");
  go.textContent = text.charAt(0).toUpperCase() + text.slice(1);
}
if (go) {
  update();
  go.addEventListener("click", async () => {
    go.disabled = true;
    const bad = new Set(wrong()), id = s => s.dataset.id;
    try {
      const r = await fetch(location.href, {method: "POST", body: JSON.stringify(
        {approve: all.filter(s => !bad.has(s)).map(id), wrong: [...bad].map(id),
         edits: Object.fromEntries(all.filter(s => !bad.has(s)).map(s => [id(s), edit(s)]))})});
      if (!r.ok) throw new Error(r.status);
      location.reload();
      scrollTo(0, 0);
    } catch (e) {
      note.textContent = "Not saved, try again.";
      go.disabled = false;
    }
  });
}
"""


def row(proposal):
    """The stored form of a proposal: all a page needs, and no database."""
    return {"id": group_id([p.id for p in proposal.photos]), "cover": proposal.cover,
            "replaces": proposal.replaces, "similarity": proposal.similarity,
            "photos": [{"id": p.id, "at": p.at, "name": p.name} for p in proposal.photos]}


def _section(n, s, picture, tools=""):
    first = s["photos"][0]["at"]
    figures = "".join(
        f'<figure data-photo="{p["id"]}" class="{"cover" if p["id"] == s["cover"] else ""}">'
        f'{picture(p["id"], html.escape(p["name"] or "photo"))}'
        f'<figcaption>+{p["at"] - first:.1f} s</figcaption>{tools}</figure>' for p in s["photos"])
    ids = ",".join(p["id"] for p in s["photos"])
    return (f'<section data-id="{s["id"]}" data-ids="{ids}"><header><b>#{n}</b><span>'
            f'<time datetime="{_iso(first)}">{_iso(first)}</time>, {len(s["photos"])} photos, '
            f'similarity {s["similarity"]:.3f}{", grows a stack" if s["replaces"] else ""}</span>'
            f'<button type="button" aria-pressed="false" data-off="Wrong">Wrong</button></header>'
            f'<div class="row">{figures}</div></section>')


def _copies_section(n, s, picture):
    """One picture saved more than once: the outlined file stays, the grey ones go."""
    dates = {round(p["at"]) for p in s["photos"]}

    def figure(p):
        size = f'{p["size"] / 1e6:.1f} MB' if p["size"] >= 1e6 else f'{p["size"] / 1e3:.0f} kB'
        when = f'<time datetime="{_iso(p["at"])}">{_iso(p["at"])}</time>'
        return (
            f'<figure data-photo="{p["id"]}" class="{"cover" if p["id"] == s["cover"] else ""}">'
            f'{picture(p["id"], html.escape(p["name"] or "photo"))}'
            f'<figcaption>{p["width"]} x {p["height"]}, {size}'
            f'{", live photo" if p["motion"] else ""}{"" if p["camera"] else ", no camera data"}'
            f'<br>{f"<b>{when}</b>" if len(dates) > 1 else when}'
            f'<br>{html.escape(p["name"])}</figcaption>'
            '<div class="tools"><button type="button" class="pick">Keep this one</button>'
            '<button type="button" data-off="Not a copy">Not a copy</button></div></figure>')
    return (f'<section class="copies" data-id="{s["id"]}"><header><b>#{n}</b><span>'
            f'{len(s["photos"])} files{", dates differ" if len(dates) > 1 else ""}</span>'
            '<button type="button" aria-pressed="false" data-off="Keep all">Keep all</button>'
            f'</header><div class="row">{"".join(map(figure, s["photos"]))}</div></section>')


def _iso(at):
    return datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _fill(body, script):
    # The script first: the body holds file names, which could spell a placeholder.
    return PAGE.replace("__SCRIPT__", script).replace("__BODY__", body)


def render(proposals, thumbnail):
    """The file: `thumbnail(id)` gives (content type, bytes)."""
    def picture(photo, name):
        try:
            kind, data = thumbnail(photo)
            src = f"data:{html.escape(kind)};base64,{base64.b64encode(data).decode()}"
        except Exception:  # noqa: BLE001 - one missing thumbnail must not lose the page
            src = ""
        return f'<img src="{src}" alt="{name}">'
    sections = "\n".join(_section(n, row(p), picture) for n, p in enumerate(proposals, 1))
    return _fill(
        f"<h1>{len(proposals)} proposed stacks</h1>\n"
        "<p>The outlined photo would be the cover. Nothing has been written to Immich. "
        f"Mark the stacks that mix different shots.</p>\n{sections}\n"
        '<footer><b id="n">0 marked wrong</b><code id="cmd"></code></footer>', FILE_SCRIPT)


def page(rows, total, token, approved=0, twice=(), twice_total=0, trashing=0):
    """The served page. Photo addresses are relative, so any prefix in front works."""
    def picture(photo, name):
        src = f"{token}/photo/{photo}"
        return (f'<a href="{src}?size=preview" target="_blank">'
                f'<img src="{src}" alt="{name}" loading="lazy"></a>')
    soon = (f"<p>{approved} approved, stacked in Immich within a few minutes.</p>"
            if approved else "") + (
        f"<p>Copies of {trashing} photos go to Immich's trash within a few minutes.</p>"
        if trashing else "")
    if not rows and not twice:
        return _fill(f"<h1>Nothing to review</h1>{soon}", LIVE_SCRIPT)
    more = f" Showing the first {len(rows)}." if total > len(rows) else ""
    pick = '<button type="button" class="pick">Make cover</button>'
    sections = "\n".join(
        _section(n, r, picture, f'<div class="tools">{pick}' + (
            "" if r["replaces"] else
            '<button type="button" data-off="Take out">Take out</button>') + "</div>")
        for n, r in enumerate(rows, 1))
    if rows:
        sections = (
            f"<h2>{total} {'stack' if total == 1 else 'stacks'} to review</h2>"
            "<p>The outlined photo is the cover. Pick another, take out photos that do not "
            f"belong, or mark the whole stack wrong. Then confirm.{more}</p>\n{sections}")
    if twice:
        first = f" Showing the first {len(twice)}." if twice_total > len(twice) else ""
        sections = (
            f"<h2>{twice_total} {'photo' if twice_total == 1 else 'photos'} saved twice</h2>"
            "<p>The outlined file stays and gets the others' albums and tags. The grey ones "
            f"go to Immich's trash. If they are not the same picture, keep all.{first}</p>\n"
            + "\n".join(_copies_section(n, r, picture) for n, r in enumerate(twice, 1))
            + "\n" + sections)
    return _fill(
        f"{soon}{sections}\n"
        '<footer><span id="note" role="status"></span>'
        '<button id="go" type="button">Stack</button></footer>', LIVE_SCRIPT)


def save(path, proposals, thumbnail):
    text = render(proposals, thumbnail)
    # Real photos: readable by the owner only.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
