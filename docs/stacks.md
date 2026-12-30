# Auto-stack

Photos taken moments apart that show the same thing become one Immich stack.

## How it decides

1. The **Stack bursts** workflow step notes each upload and returns at once.
2. `immich-clip-stack run`, every 5 minutes, takes the uploads whose surroundings
   have been quiet for `quiet` (5 min) and whose neighbours are all embedded.
3. Among that owner's timeline photos, a stack is a set where:
   - neighbours are at most `gap` (60 s) apart, first to last at most `span` (2 min);
   - **every pair** has a cosine similarity of at least `threshold` (0.90), and the pairs joining two
     halves of it average at least `average` (0.93);
   - there are at most `max_size` (12) photos. A longer burst makes several stacks.
4. The cover is your favourite if one is in the set, else the first photo. The
   first photo is a placeholder: on labelled bursts it was the best shot about as
   often as chance.

## Turning it on

```bash
# 1. See what it would do. Writes nothing to Immich.
immich-clip-stack scan --owner you@example.com --since 2026-10-01 --review page.html
# 2. Mark the wrong ones in the page, and run the `reject` command it gives you.
# 3. A small first batch, then look at it in Immich.
immich-clip-stack scan --owner you@example.com --since 2026-10-01 --limit 20 --apply
# 4. New uploads: add the step to a workflow (trigger: Asset Metadata Extraction)
#    and set [stack] mode to "review" or "auto".
```

The review page contains your photos. Keep it private.

### Asking first

With `mode = "review"`, new stacks wait on a web page instead of being written. Pick
another cover, take out single photos, mark the wrong stacks, confirm, and the next `run` writes the rest. Wrong ones are never
proposed again.

```toml
[stack]
mode = "review"
[review]
listen = "127.0.0.1:8352"               # served by immich-clip-sidecar
url = "https://photos.example.com:8352" # what you put in front of it
[notify]
webhook = "http://apprise:8000/notify/photos"
```

`run --notify` sends one event per owner when there are stacks they have not been
told about, so run it as often as you want to hear from it. The NixOS module does it
once a day, at 21:30.

```json
{"event": "stacks_to_review", "title": "Photo stacks", "body": "7 bursts to review, 3 new",
 "url": "https://photos.example.com:8352/r/…", "owner": "you@example.com", "count": 7}
```

`webhook` POSTs it. `command` runs a program with it on stdin. `title` and `body` are
Apprise's names, so an [Apprise API](https://github.com/caronc/apprise-api) address
works as is, for Telegram, ntfy, Discord and the rest.

To review the past the same way: `scan --owner … --since … --queue --notify`.

**The link is the password.** Whoever has it sees the photos waiting for that owner,
and can approve them. It stays the same; delete the owner's row from `links` in
`stacks.sqlite` to change it. Keep the page on a private network.

`immich-clip-stack undo --all --apply` deletes every stack this tool made and that
nobody edited. The photos stay, and are not stacked together again unless you add
`--again`.

## What it leaves alone

- **Photos already in a stack it did not make**, and its own stacks once anybody
  has changed their cover or their photos.
- **Stacks you undid, and photos you took out.** Remembered as pairs that never
  share a stack again, in `stacks.sqlite`. **Back that file up**: Immich keeps no
  record of what a deleted stack held.
- **Flagged duplicates.** Immich's duplicate detection skips stacked photos, so
  stacking them would hide them from that review. Resolve them, then scan again.
- **Imports whose files lost their dates.** 25 or more photos, each within 10 s of the last,
  is a copy, not a burst.
- **Archived, hidden and locked photos, and videos.**

## The threshold

Measured on one library with `ViT-H-14-378-quickgelu__dfn5b`, against its owner's
review of 28 proposals and the stacks they had made by hand. Hand-made stacks ran up
to 66 s, which is why time is generous and looks are strict. The same photos were
used to choose the numbers, so treat them as a starting point. `average` is the one
to turn.

Similarities do not carry over between CLIP models. If Immich runs another one than
`calibrated_for`, nothing is written until you review a scan and set both.

## Limits

- **One key per person.** A key can only stack its owner's photos.
- **Growing a stack makes a new one** (Immich has no "add to a stack"), so its id
  changes.
- Similar but deliberate shots, such as exposure brackets, do get stacked.
