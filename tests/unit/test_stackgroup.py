"""Which photos share a stack. Every number here was chosen by the test."""

from itertools import combinations

from immich_clip.stackgroup import Photo, Rules, cover, group, pairs_to_score, runs

R = Rules(threshold=0.90, average=0.90, gap=10, span=30)


def shots(*times, **kw):
    return [Photo(id=f"p{i}", at=float(t), **kw) for i, t in enumerate(times)]


def all_alike(photos, value=0.95, **odd):
    """Every pair at `value`, except those named like p0p2=0.5."""
    sim = {frozenset((a.id, b.id)): value for a, b in combinations(photos, 2)}
    for pair, v in odd.items():
        sim[frozenset((pair[:2], pair[2:]))] = v
    return sim


def ids(groups):
    return [[p.id for p in g] for g in groups]


def test_a_burst_is_one_group():
    p = shots(0, 1, 2)
    assert ids(group(p, all_alike(p), R)) == [["p0", "p1", "p2"]]


def test_a_chain_of_look_alikes_is_not_a_group():
    # p0~p1 and p1~p2, but p0 and p2 show different things.
    p = shots(0, 1, 2)
    assert ids(group(p, all_alike(p, p0p2=0.6), R)) in ([["p0", "p1"]], [["p1", "p2"]])


def test_the_threshold_is_inclusive_and_just_below_it_is_not_enough():
    p = shots(0, 1)
    assert ids(group(p, all_alike(p, 0.90), R)) == [["p0", "p1"]]
    assert group(p, all_alike(p, 0.8999), R) == []


def test_a_pair_that_was_never_scored_counts_as_unlike():
    assert group(shots(0, 1), {}, R) == []


def test_a_different_photo_in_the_middle_does_not_break_a_burst():
    p = shots(0, 3, 6)
    assert ids(group(p, all_alike(p, p0p1=0.4, p1p2=0.4), R)) == [["p0", "p2"]]


def test_a_silence_longer_than_the_gap_splits():
    p = shots(0, 5, 16, 20)
    assert ids(runs(p, R.gap)) == [["p0", "p1"], ["p2", "p3"]]


def test_a_group_stays_within_the_span():
    p = shots(0, 9, 18, 27, 36)
    # The fifth would stretch it to 36 s, and a photo on its own is not a stack.
    assert ids(group(p, all_alike(p), R)) == [["p0", "p1", "p2", "p3"]]


def test_a_group_stays_within_the_size_cap():
    p = shots(*range(20))
    assert max(len(g) for g in group(p, all_alike(p), R)) <= R.max_size


def test_pairs_further_apart_than_the_span_are_never_scored():
    assert pairs_to_score(shots(0, 10, 31), R) == [("p0", "p1"), ("p1", "p2")]


def test_photos_a_person_took_apart_stay_apart():
    p = shots(0, 1, 2)
    apart = frozenset([frozenset(("p0", "p1")), frozenset(("p0", "p2"))])
    assert ids(group(p, all_alike(p), R, separated=apart)) == [["p1", "p2"]]


def test_a_stack_grows_but_never_splits_or_merges_with_another():
    p = shots(0, 1, 2, 3, 4)
    got = ids(group(p, all_alike(p), R, seeds=[["p0", "p1"], ["p3", "p4"]]))
    assert sorted(i for g in got for i in g) == ["p0", "p1", "p2", "p3", "p4"]
    assert len(got) == 2
    assert not any({"p0", "p3"} <= set(g) for g in got)


def test_a_new_photo_must_match_every_photo_of_the_stack_it_joins():
    p = shots(0, 1, 2)
    assert ids(group(p, all_alike(p, p0p2=0.5), R, seeds=[["p0", "p1"]])) == [["p0", "p1"]]


def test_the_answer_does_not_depend_on_the_order_photos_come_in():
    p = shots(0, 1, 2, 3)
    sim = all_alike(p, p0p3=0.5, p1p2=0.97)
    assert ids(group(p, sim, R)) == ids(group(p[::-1], sim, R))


def test_the_cover_is_the_favourite_else_the_first():
    p = shots(0, 1, 2)
    assert cover(p) == "p0"
    assert cover(p[:2] + [Photo(id="p2", at=2.0, favorite=True)]) == "p2"


# ── the average ──────────────────────────────────────────────────────────────
def test_two_related_photos_are_not_a_stack_but_one_weak_pair_does_not_break_a_burst():
    r = Rules()
    pair, burst = shots(0, 9), shots(0, 20, 40, 66)
    assert group(pair, all_alike(pair, 0.923), r) == []
    assert ids(group(pair, all_alike(pair, 0.93), r)) == [["p0", "p1"]]
    assert ids(group(burst, all_alike(burst, 0.96, p0p3=0.91), r)) == [["p0", "p1", "p2", "p3"]]
    assert len(group(burst, all_alike(burst, 0.96, p0p3=0.89), r)[0]) == 3
