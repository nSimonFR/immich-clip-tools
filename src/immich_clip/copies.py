"""Which photos are the SAME picture, saved twice?

A burst is two shots; a copy is one shot in two files: an export, a resize for
mail, the same card imported twice. CLIP cannot tell them apart, since both score
near 1. The pixels can, by a wide margin.

Three steps, cheapest first:

1. Candidates: taken in the same second, or in one of Immich's duplicate groups
   (those also reach copies whose date was lost or shifted).
2. Immich's thumbhash, a 25-byte sketch already in the database. Most pairs that
   are merely alike stop here, and no picture is fetched.
3. The thumbnails, shrunk and compared in grey and in colour.

Nothing here writes. What a person approves is carried out by stack.py.
"""

import io
import math
import urllib.error
from collections import defaultdict
from dataclasses import dataclass
from functools import lru_cache
from itertools import combinations

from .logs import logger

log = logger("immich-clip-copies")

#: Measured on one library: 542 copies reached 3.5, 4.0 and 2.8 on these three
#: scales. Separate shots of a still scene start near 5 in grey, most above 12.
SKETCH, GREY, COLOUR = 4.0, 4.0, 4.0
#: Seconds. Copies keep the shutter time, to the second at worst.
SAME_MOMENT = 1.0
#: A larger group is Immich lumping look-alikes together: the slices of a medical
#: scan, slides. Those pass for copies here too, so none of them is considered.
MAX_GROUP = 30
#: Tells a copies answer from a stack one on the page.
ID = "copy-"
RAW = frozenset("arw cr2 cr3 dng nef nrw orf pef raf raw rw2 srw".split())


@dataclass(frozen=True)
class Shot:
    id: str
    at: float
    name: str = ""
    width: int = 0
    height: int = 0
    size: int = 0
    camera: str = ""
    motion: bool = False
    group: str = ""
    stack: str = ""
    sketch: bytes = b""


def load(cur, ids):
    """These photos, and whatever Immich grouped with them as duplicates."""
    cur.execute(
        'SELECT a.id, extract(epoch FROM a."fileCreatedAt"), a."originalFileName", '
        'a.width, a.height, e."fileSizeInByte", e.model, a."livePhotoVideoId" IS NOT NULL, '
        'a."duplicateId", a."stackId", a.thumbhash '
        'FROM asset a LEFT JOIN asset_exif e ON e."assetId" = a.id '
        'WHERE a.type = \'IMAGE\' AND a.visibility = \'timeline\' '
        'AND a."deletedAt" IS NULL AND NOT a."isOffline" AND (a.id = ANY(%s::uuid[]) '
        'OR (a."ownerId", a."duplicateId") IN (SELECT "ownerId", "duplicateId" FROM asset '
        'WHERE id = ANY(%s::uuid[]) AND "duplicateId" IS NOT NULL))',
        (list(ids), list(ids)))
    return [Shot(str(r[0]), float(r[1]), r[2] or "", r[3] or 0, r[4] or 0, int(r[5] or 0),
                 r[6] or "", bool(r[7]), str(r[8] or ""), str(r[9] or ""), bytes(r[10] or b""))
            for r in cur.fetchall()]


# ── the sketch ───────────────────────────────────────────────────────────────
@lru_cache(maxsize=4096)
def coefficients(sketch):
    """The thumbhash's cosine coefficients: {(channel, x, y): value}.

    Layout: https://github.com/evanw/thumbhash (alpha detail is ignored)."""
    head = int.from_bytes(sketch[:3], "little")
    tail = int.from_bytes(sketch[3:5], "little")
    alpha, wide = head >> 23 & 1, tail >> 15
    long = 5 if alpha else 7
    out = {("l", 0, 0): (head & 63) / 63, ("p", 0, 0): (head >> 6 & 63) / 31.5 - 1,
           ("q", 0, 0): (head >> 12 & 63) / 31.5 - 1}
    nibbles = (v for b in sketch[5 + alpha:] for v in (b & 15, b >> 4))
    for channel, nx, ny, scale in (
            ("l", max(3, long if wide else tail & 7), max(3, tail & 7 if wide else long),
             (head >> 18 & 31) / 31),
            ("p", 3, 3, (tail >> 3 & 63) / 63 * 1.25),
            ("q", 3, 3, (tail >> 9 & 63) / 63 * 1.25)):
        for y in range(ny):
            for x in range(nx):
                if (x or y) and x * ny < nx * (ny - y):
                    out[channel, x, y] = (next(nibbles, 7.5) / 7.5 - 1) * scale
    return out


def sketch_distance(a, b):
    a, b = coefficients(a), coefficients(b)
    return 100 * math.sqrt(sum((a.get(k, 0) - b.get(k, 0)) ** 2 for k in a.keys() | b.keys()))


# ── the pixels ───────────────────────────────────────────────────────────────
def shrink(data):
    """(grey, colour) samples of an encoded picture."""
    from PIL import Image, ImageOps   # here, like psycopg2: only this needs it
    with Image.open(io.BytesIO(data)) as im:
        im = im.convert("RGB")
        grey = ImageOps.autocontrast(im.convert("L").resize((32, 32), Image.Resampling.LANCZOS))
        return grey.tobytes(), im.resize((16, 16), Image.Resampling.LANCZOS).tobytes()


def same_picture(a, b):
    return all(sum(abs(p - q) for p, q in zip(x, y)) / len(x) <= limit
               for x, y, limit in zip(a, b, (GREY, COLOUR)))


# ── deciding ─────────────────────────────────────────────────────────────────
def is_raw(shot):
    return shot.name.rpartition(".")[2].lower() in RAW


def find(shots, thumbnail, apart=frozenset()):
    """(groups of copies, ids Immich flagged that were looked at).

    `thumbnail(id)` gives (content type, bytes). `apart` holds pairs a person said
    are not copies. A raw file and its JPEG are left alone: people keep both.
    """
    pairs, looked, groups = set(), set(), defaultdict(list)
    for s in shots:
        if s.group:
            groups[s.group].append(s)
    shots = sorted((s for s in shots if len(groups.get(s.group, ())) <= MAX_GROUP),
                   key=lambda s: (s.at, s.id))
    for i, a in enumerate(shots):
        for b in shots[i + 1:]:
            if b.at - a.at > SAME_MOMENT:
                break
            pairs.add((a, b))
    for members in groups.values():
        if len(members) <= MAX_GROUP:
            pairs.update(combinations(sorted(members, key=lambda s: (s.at, s.id)), 2))
            looked.update(s.id for s in members)

    seen = {}

    def picture(shot):
        if shot.id not in seen:
            seen[shot.id] = None
            try:
                data = thumbnail(shot.id)[1]
            except urllib.error.HTTPError as e:
                if e.code >= 500 or e.code in (408, 429):
                    raise   # overloaded; anything else will not change its mind
                return None
            try:
                seen[shot.id] = shrink(data)
            except OSError as e:    # how Pillow says "not a picture"
                log(f"thumbnail of {shot.id} cannot be read: {e}")
        return seen[shot.id]

    same = set()
    for a, b in sorted(pairs, key=lambda p: (p[0].at, p[0].id, p[1].id)):
        pair = frozenset((a.id, b.id))
        if (pair in apart or is_raw(a) != is_raw(b) or not (a.sketch and b.sketch)
                or sketch_distance(a.sketch, b.sketch) > SKETCH):
            continue
        x, y = picture(a), picture(b)
        if x is None or y is None:
            looked -= pair      # could not tell, so still flagged
        elif same_picture(x, y):
            same.add(pair)

    # Everybody in a group agrees with everybody else, as for stacks.
    found = []
    for s in shots:
        home = next((g for g in found if all(frozenset((s.id, o.id)) in same for o in g)), None)
        if home:
            home.append(s)
        else:
            found.append([s])
    return [g for g in found if len(g) > 1], looked


def keeper(shots):
    """The file to keep: most pixels, then the one that still moves, then the one
    that knows its camera (so its date is real), then the largest."""
    return max(shots, key=lambda s: (s.width * s.height, s.motion, bool(s.camera), s.size, s.id))


def row(shots):
    """The stored form, shaped like a stack proposal: the cover is the one to keep."""
    from .stackgroup import group_id
    return {"id": ID + group_id([s.id for s in shots]), "cover": keeper(shots).id,
            "replaces": "", "similarity": 1.0,
            "photos": [{"id": s.id, "at": s.at, "name": s.name, "width": s.width,
                        "height": s.height, "size": s.size, "camera": s.camera,
                        "motion": s.motion} for s in shots]}
