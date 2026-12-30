"""The seams each feature plugs into: one HTTP path, one plugin method."""

import json
import sys
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from fakes import ASSET, settings
from immich_clip import sidecar

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "plugin"))
import manifest  # noqa: E402


@pytest.fixture
def post():
    handler = sidecar.make_handler(
        settings(), handle_fn=lambda req: {"match": True, "saw": req}, log=lambda m: None)
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def call(path, payload):
        req = urllib.request.Request(
            f"http://127.0.0.1:{server.server_port}{path}",
            data=json.dumps(payload).encode(), method="POST")
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())
    yield call
    server.shutdown()
    server.server_close()


@pytest.mark.parametrize("path", ["/classify", "/classify/", "/", "/classify?x=1"])
def test_the_album_filter_answers_where_live_steps_already_point(post, path):
    status, body = post(path, {"assetId": ASSET})
    assert status == 200
    assert body["saw"] == {"assetId": ASSET}


def test_an_unknown_path_is_refused_rather_than_classified(post):
    # Before routing existed EVERY path was a classify, so one feature's request
    # could have been answered with another feature's verdict.
    status, body = post("/nope", {"assetId": ASSET})
    assert status == 404
    assert body["match"] is False


def test_the_method_live_workflow_steps_point_at_is_still_there():
    # Immich prunes methods missing from the manifest, and a step dies with its
    # method. Renaming this one would delete every existing step.
    m = manifest.build("http://127.0.0.1:8351/classify", "clip-filter", "abc")
    assert "clipFilter" in [x["name"] for x in m["methods"]]
    assert m["version"] == "1.0.0"


def test_every_schema_property_has_a_title_and_a_description():
    # Without them Immich skips the whole plugin with a bare warning.
    m = manifest.build("http://127.0.0.1:8351/classify", "clip-filter", "abc")
    for method in m["methods"]:
        for name, prop in method["schema"]["properties"].items():
            assert prop.get("title") and prop.get("description"), (method["name"], name)
