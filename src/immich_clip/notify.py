"""Tell a person something, without knowing how they want to be told.

Two ways out, either or both:

* `webhook`  the event as a JSON POST. `title` and `body` are the names Apprise's
             API uses, so its /notify URL works as is and fans out to anything.
* `command`  a program run with the same JSON on stdin. No shell is involved.

The event: {"event", "title", "body", "url", "owner", "count"}.
"""

import json
import subprocess

from .httpjson import post_json


def configured(cfg):
    return bool(cfg.notify_webhook or cfg.notify_command)


def send(cfg, event, opener=None, run=subprocess.run):
    """Deliver one event, or raise. An error never repeats the webhook's address,
    which is often a secret in itself."""
    if cfg.notify_webhook:
        try:
            status, _ = post_json(cfg.notify_webhook, event, timeout=30, opener=opener)
        except Exception as e:  # noqa: BLE001
            code = getattr(e, "code", None)
            raise RuntimeError(
                f"webhook failed: {f'HTTP {code}' if code else type(e).__name__}") from None
        if not 200 <= status < 300:
            raise RuntimeError(f"webhook failed: HTTP {status}")
    if cfg.notify_command:
        try:
            run(list(cfg.notify_command), input=json.dumps(event), text=True,
                timeout=60, check=True)
        except subprocess.CalledProcessError as e:
            raise RuntimeError(f"notify command exited {e.returncode}") from None
