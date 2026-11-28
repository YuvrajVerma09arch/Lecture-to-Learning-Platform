"""Static files for the built frontend.

Vite writes every bundle, font and stylesheet into ``assets/`` with a
content hash in its name (``index-B44_K4yk.js``), so a given URL's bytes
never change. Those responses are therefore safe to cache for a year and
mark immutable: a new build produces new names, and the entry document --
which is *not* hashed and is what points at the current names -- is
already served with ``no-store``. Without this header the browser
revalidates every asset on every load, which costs a conditional request
per file and re-downloads the bundle whenever the server cannot answer
304 from a cached ETag.

This lives beside ``main.py`` rather than inside it so the caching policy
is stated once and can be tested directly.
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

from starlette.responses import Response
from starlette.staticfiles import StaticFiles
from starlette.types import Scope

if TYPE_CHECKING:
    from starlette.staticfiles import PathLike

#: One year, the maximum a browser will honour. Correct for a hashed name:
#: the URL changes whenever the bytes do.
IMMUTABLE_CACHE_CONTROL = "public, max-age=31536000, immutable"


class ImmutableStaticFiles(StaticFiles):
    """``StaticFiles`` that marks content-hashed files cacheable forever.

    Only the ``/assets`` mount uses this class; the SPA fallback keeps its
    own ``no-store``/``no-cache`` policy, because those names are stable
    across deploys and a cached copy would pin an old bundle.
    """

    def file_response(
        self,
        full_path: PathLike,
        stat_result: os.stat_result,
        scope: Scope,
        status_code: int = 200,
    ) -> Response:
        response = super().file_response(full_path, stat_result, scope, status_code)
        # A 304 keeps only a fixed header allowlist (cache-control among
        # them), so stamping both forms keeps the policy consistent on a
        # revalidation as well as the first fetch.
        if response.status_code in (200, 304):
            response.headers["cache-control"] = IMMUTABLE_CACHE_CONTROL
        return response
