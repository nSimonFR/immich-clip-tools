"""Which photos are the same shot? Pure decisions, no I/O.

Two photos belong together when they were taken moments apart AND look alike.
Neither half is enough: ten seconds covers two different poses, and two sunsets a
year apart have near-identical embeddings.

Every pair in a group has to agree (complete linkage). Joining neighbours instead
chains: A looks like B, B looks like C, and a slow pan becomes one stack whose
ends show different things.
"""

import hashlib
from dataclasses import dataclass


@dataclass(frozen=True)
class Photo:
    id: str
    #: Seconds since the epoch, when the shutter fired.
    at: float
    #: Seconds since the epoch, when Immich received it.
    uploaded: float = 0.0
    favorite: bool = False
    embedded: bool = True
    #: Immich's duplicate detection flagged it, and nobody has decided yet.
    duplicate: bool = False
    stack: str = ""
    name: str = ""


@dataclass(frozen=True)
class Rules:
    #: What every pair must reach, and what the pairs joining two halves of a group
    #: must average. The average is what refuses two photos that are merely related.
    threshold: float = 0.90
    average: float = 0.93
    gap: float = 60.0
    span: float = 120.0
    max_size: int = 12
    #: This many photos in one unbroken run is an import whose files lost their
    #: dates, not a burst: "taken at" is then the moment they were copied.
    bulk_run: int = 25
    #: Its own spacing: a real outing has 25 photos less than `gap` apart.
    bulk_gap: float = 10.0


def runs(photos, gap):
    """Split one owner's photos wherever nothing was taken for `gap` seconds."""
    out = []
    for p in sorted(photos, key=lambda p: (p.at, p.id)):
        if out and p.at - out[-1][-1].at <= gap:
            out[-1].append(p)
        else:
            out.append([p])
    return out


def pairs_to_score(run, rules):
    """The pairs whose similarity can matter: close enough to share a stack."""
    run = sorted(run, key=lambda p: (p.at, p.id))
    out = []
    for i, a in enumerate(run):
        for b in run[i + 1:]:
            if b.at - a.at > rules.span:
                break
            out.append((a.id, b.id))
    return out


def _fits(members, rules):
    """Is this set short enough, small enough, and free of long silences?"""
    if len(members) > rules.max_size:
        return False
    times = sorted(m.at for m in members)
    return (times[-1] - times[0] <= rules.span
            and all(b - a <= rules.gap for a, b in zip(times, times[1:])))


def group(run, similarity, rules, separated=frozenset(), seeds=()):
    """Partition a run into groups of two or more.

    `similarity` maps frozenset({id, id}) to a cosine similarity; a missing pair
    counts as unlike. `separated` holds pairs a person took apart, which never
    share a group again. `seeds` are the stacks we already made here: each starts
    as a whole and can only grow, and two of them never merge.
    """
    by_id = {p.id: p for p in run}
    cluster_of = {i: i for i in by_id}
    members = {i: [i] for i in by_id}
    seeded = set()
    for seed in seeds:
        ids = sorted(i for i in seed if i in by_id)
        if not ids:
            continue
        head = ids[0]
        seeded.add(head)
        for i in ids[1:]:
            members[head] += members.pop(i)
            cluster_of[i] = head

    def alike(xs, ys):
        pairs = [frozenset((a, b)) for a in xs for b in ys]
        scores = [similarity.get(pair, -1.0) for pair in pairs]
        # The margin is for rounding: 0.93 averaged with itself is not quite 0.93.
        return (not any(pair in separated for pair in pairs)
                and min(scores) >= rules.threshold
                and sum(scores) / len(scores) >= rules.average - 1e-9)

    # Most alike first, ids as the tie-break, so a rerun gives the same answer.
    ranked = sorted(
        ((s, tuple(sorted(pair))) for pair, s in similarity.items()
         if s >= rules.threshold and all(i in by_id for i in pair)),
        key=lambda e: (-e[0], e[1]))
    for _, (a, b) in ranked:
        x, y = cluster_of[a], cluster_of[b]
        if x == y or (x in seeded and y in seeded):
            continue
        if y in seeded:
            x, y = y, x
        if not alike(members[x], members[y]):
            continue
        if not _fits([by_id[i] for i in members[x] + members[y]], rules):
            continue
        for i in members[y]:
            cluster_of[i] = x
        members[x] += members.pop(y)
    return sorted(
        (sorted((by_id[i] for i in ids), key=lambda p: (p.at, p.id))
         for ids in members.values() if len(ids) > 1),
        key=lambda g: (g[0].at, g[0].id))


def cover(photos):
    """Your favourite if there is one, else the first frame.

    The first frame is a placeholder rather than a judgement: on labelled bursts it
    was the best shot about as often as chance.
    """
    return min(photos, key=lambda p: (not p.favorite, p.at, p.id)).id


def group_id(ids):
    """A short stable name for a set of photos, to refer to it in a review."""
    return hashlib.sha256(",".join(sorted(ids)).encode()).hexdigest()[:10]
