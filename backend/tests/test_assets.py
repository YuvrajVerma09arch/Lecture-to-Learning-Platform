"""How the built frontend is served.

Two policies matter, and they are easy to break without noticing:

* A **content-hashed** asset (``assets/index-<hash>.js``, a font, a
  stylesheet) never changes bytes under a given URL, so it is cached for a
  year as ``immutable``. Without this header the browser revalidates on
  every load.
* The **entry document** is *not* hashed and names the current assets, so
  it must never outlive a deploy: ``no-store``, and the small unhashed
  helpers beside it ``no-cache``.

Bodies above the threshold are gzipped, which is what makes the ~600 KB
bundle a ~180 KB download.

The app is built from the real ``web/dist`` when it exists; these tests
build a tiny fixture tree instead, so they do not depend on a frontend
build having been run.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app import assets as assets_mod
from app import main as main_mod


@pytest.fixture
def dist(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A miniature ``web/dist`` with a hashed asset and an entry document."""
    root = tmp_path / "dist"
    (root / "assets").mkdir(parents=True)
    (root / "assets" / "index-B44_K4yk.js").write_text("console.log('hi');" * 100)
    (root / "assets" / "index-D4YFvTE9.css").write_text("body{color:red}" * 100)
    (root / "theme-init.js").write_text("/* theme */")
    (root / "index.html").write_text("<!doctype html><div id=root></div>")
    monkeypatch.setattr(main_mod, "FRONTEND_DIST", root)
    return root


@pytest.fixture
def client(dist: Path) -> Any:
    app = main_mod.create_app()
    with TestClient(app, headers={"accept-encoding": "gzip"}) as c:
        yield c


class TestHashedAssets:
    def test_a_hashed_asset_is_cacheable_for_a_year(self, client: TestClient):
        r = client.get("/assets/index-B44_K4yk.js")
        assert r.status_code == 200
        assert r.headers["cache-control"] == assets_mod.IMMUTABLE_CACHE_CONTROL

    def test_a_hashed_stylesheet_is_cacheable_too(self, client: TestClient):
        r = client.get("/assets/index-D4YFvTE9.css")
        assert r.status_code == 200
        assert r.headers["cache-control"] == assets_mod.IMMUTABLE_CACHE_CONTROL

    def test_a_revalidated_asset_still_carries_the_policy(self, client: TestClient):
        first = client.get("/assets/index-B44_K4yk.js")
        etag = first.headers["etag"]
        again = client.get(
            "/assets/index-B44_K4yk.js", headers={"if-none-match": etag}
        )
        assert again.status_code == 304
        assert again.headers["cache-control"] == assets_mod.IMMUTABLE_CACHE_CONTROL

    def test_the_bundle_is_gzipped_on_the_wire(self, client: TestClient):
        r = client.get("/assets/index-B44_K4yk.js")
        assert r.headers.get("content-encoding") == "gzip"
        # httpx transparently decompresses, so `content` is the original
        # size; the bytes actually transferred are far smaller.
        assert r.num_bytes_downloaded < len("console.log('hi');" * 100) // 4


class TestEntryDocument:
    def test_index_is_never_cached(self, client: TestClient):
        r = client.get("/")
        assert r.status_code == 200
        assert r.headers["cache-control"] == "no-store"

    def test_an_unknown_path_falls_back_to_index_without_caching(self, client: TestClient):
        r = client.get("/notes")
        assert r.status_code == 200
        assert r.headers["cache-control"] == "no-store"

    def test_unhashed_helpers_revalidate_each_use(self, client: TestClient):
        r = client.get("/theme-init.js")
        assert r.status_code == 200
        assert r.headers["cache-control"] == "no-cache"
