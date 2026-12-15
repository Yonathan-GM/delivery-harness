"""Traffic channel: knows each product's running versions and which one is live,
and passes each delivery to the live version over HTTP.

A version is any process that answers POST <base_url>/deliver and GET <base_url>/health.
The switch to a new version is one assignment under a lock, so a delivery is
served by exactly one version: the one live when it arrived.

In-flight forwards are counted per (product, version), taken under the same
lock as the pin, so a deployer can stop an old version only once nothing is
still running on it.
"""
import asyncio
import json
import threading
import urllib.error
import urllib.request
from dataclasses import dataclass, field


@dataclass
class ProductRoutes:
    versions: dict[str, str] = field(default_factory=dict)  # version -> base_url
    live: str | None = None


class NoLiveVersion(Exception):
    pass


class Router:
    def __init__(self):
        self._products: dict[str, ProductRoutes] = {}
        self._lock = threading.Lock()
        self._inflight: dict[tuple[str, str], int] = {}

    def add_version(self, product_id: str, version: str, base_url: str) -> None:
        with self._lock:
            self._products.setdefault(product_id, ProductRoutes()).versions[version] = base_url

    def switch(self, product_id: str, version: str) -> str | None:
        """Make `version` live. Returns the previous live version."""
        with self._lock:
            routes = self._products[product_id]
            if version not in routes.versions:
                raise KeyError(f"{product_id} has no version {version}")
            previous, routes.live = routes.live, version
            return previous

    def remove_version(self, product_id: str, version: str) -> None:
        """Forget a stopped version. The live version cannot be removed."""
        with self._lock:
            routes = self._products.get(product_id)
            if not routes or version not in routes.versions:
                return
            if routes.live == version:
                raise ValueError(f"{product_id} {version} is live")
            del routes.versions[version]

    def inflight(self, product_id: str, version: str) -> int:
        with self._lock:
            return self._inflight.get((product_id, version), 0)

    def live(self, product_id: str) -> tuple[str, str]:
        with self._lock:
            routes = self._products.get(product_id)
            if not routes or not routes.live:
                raise NoLiveVersion(product_id)
            return routes.live, routes.versions[routes.live]

    def snapshot(self) -> dict:
        with self._lock:
            return {p: {"live": r.live, "versions": dict(r.versions)}
                    for p, r in self._products.items()}

    @staticmethod
    def _post(url: str, body: dict, timeout: float) -> dict:
        req = urllib.request.Request(url, data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read())

    @staticmethod
    def _get(url: str, timeout: float) -> int:
        try:
            with urllib.request.urlopen(url, timeout=timeout) as resp:
                return resp.status
        except (urllib.error.URLError, OSError):
            return 0

    def _pin(self, product_id: str) -> tuple[str, str]:
        with self._lock:
            routes = self._products.get(product_id)
            if not routes or not routes.live:
                raise NoLiveVersion(product_id)
            key = (product_id, routes.live)
            self._inflight[key] = self._inflight.get(key, 0) + 1
            return routes.live, routes.versions[routes.live]

    def _unpin(self, product_id: str, version: str) -> None:
        with self._lock:
            self._inflight[(product_id, version)] -= 1

    async def forward(self, product_id: str, args: dict, timeout: float) -> tuple[str, dict]:
        version, base_url = self._pin(product_id)  # pinned at arrival, counted in flight
        try:
            result = await asyncio.to_thread(self._post, f"{base_url}/deliver", args, timeout)
        finally:
            self._unpin(product_id, version)
        return version, result

    async def healthy(self, base_url: str, timeout: float = 3.0) -> bool:
        return await asyncio.to_thread(self._get, f"{base_url}/health", timeout) == 200
