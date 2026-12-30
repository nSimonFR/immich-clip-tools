"""One HTML file showing every proposed stack, for a person to judge.

Self-contained, thumbnails included, so it opens anywhere and needs no server. It
holds real photos: it is written readable by its owner only.
"""

import base64
import html
import os
from datetime import datetime, timezone

from .stackgroup import group_id

PAGE = """<!doctype html>
<meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>Proposed stacks</title>
<style>
:root{color-scheme:light dark;--line:#8884;--bad:#d33}
body{font:15px/1.45 system-ui,sans-serif;margin:0 auto;max-width:1200px;padding:20px 20px 90px}
section{border-top:1px solid var(--line);padding:14px 0}
section.wrong .row{opacity:.3}
header{display:flex;gap:12px;align-items:center;margin-bottom:8px}
header span{flex:1}
.row{display:flex;gap:8px;overflow-x:auto}
figure{margin:0;flex:none}
img{height:230px;display:block;border-radius:6px}
figcaption{font-size:13px;opacity:.75;padding-top:3px}
.cover img{outline:3px solid #2a7de1;outline-offset:-3px}
button{font:inherit;padding:6px 12px;border-radius:6px;border:1px solid var(--line);cursor:pointer}
section.wrong button{background:var(--bad);color:#fff}
footer{position:fixed;inset:auto 0 0;padding:12px 20px;background:Canvas;border-top:1px solid var(--line)}
code{font-size:13px;user-select:all;word-break:break-all;display:block;max-height:80px;overflow:auto}
</style>
<h1>__COUNT__ proposed stacks</h1>
<p>The outlined photo would be the cover. Nothing has been written to Immich.
Mark the stacks that mix different shots.</p>
__SECTIONS__
<footer><b id="n">0 marked wrong</b><code id="cmd"></code></footer>
<script>
document.addEventListener("click", e => {
  const b = e.target.closest("button"); if (!b) return;
  const wrong = b.closest("section").classList.toggle("wrong");
  b.textContent = wrong ? "Marked wrong" : "Wrong";
  b.setAttribute("aria-pressed", wrong);
  const ids = [...document.querySelectorAll("section.wrong")].map(s => s.dataset.ids);
  document.getElementById("n").textContent = ids.length + " marked wrong";
  document.getElementById("cmd").textContent =
    ids.length ? "immich-clip-stack reject " + ids.join(" ") : "";
});
</script>
"""


def render(proposals, thumbnail):
    sections = []
    for n, p in enumerate(proposals, 1):
        first = p.photos[0].at
        figures = []
        for photo in p.photos:
            try:
                kind, data = thumbnail(photo.id)
                src = f"data:{html.escape(kind)};base64,{base64.b64encode(data).decode()}"
            except Exception:  # noqa: BLE001 - one missing thumbnail is not a reason
                src = ""       # to lose the page
            figures.append(
                f'<figure class="{"cover" if photo.id == p.cover else ""}">'
                f'<img src="{src}" alt="{html.escape(photo.name or "photo")}">'
                f'<figcaption>+{photo.at - first:.1f} s</figcaption></figure>')
        when = datetime.fromtimestamp(first, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        ids = ",".join(x.id for x in p.photos)
        sections.append(
            f'<section data-ids="{ids}"><header><b>#{n}</b><span>{when}, '
            f"{len(p.photos)} photos, similarity {p.similarity:.3f}"
            f"{', grows a stack' if p.replaces else ''} ({group_id(ids.split(','))})</span>"
            f'<button aria-pressed="false">Wrong</button></header>'
            f'<div class="row">{"".join(figures)}</div></section>')
    return (PAGE.replace("__COUNT__", str(len(proposals)))
            .replace("__SECTIONS__", "\n".join(sections)))


def save(path, proposals, thumbnail):
    text = render(proposals, thumbnail)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
