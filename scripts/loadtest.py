"""Simple, dependency-free load test (asyncio + httpx) with a realistic shopper mix.

    uv run python scripts/loadtest.py --base https://api.bazarify.app/api/v1 --users 50 --seconds 60

Each virtual user loops: search / browse / product page / autocomplete / cart quote (weighted like
real traffic). Reports throughput and p50/p95/p99 latency per endpoint and any non-2xx responses.
Run it against a staging stack with RATE_LIMITS_ENABLED=false and a high NGINX_RATE_LIMIT, otherwise
you are load-testing the rate limiter. Never point it at production during business hours.
"""

import argparse
import asyncio
import random
import statistics
import time
from collections import Counter, defaultdict
from urllib.parse import urlsplit

import httpx

WORDS = ["gadget", "gadgte", "audionic", "ronin", "zero", "dany", "faster", "watch", "audio", "1", "12", "7"]
MIX = [("search", 30), ("browse", 15), ("product", 25), ("suggest", 10), ("recs", 10), ("quote", 10)]


class Runner:
    def __init__(self, base: str, sni: str | None, connect_to: str | None) -> None:
        parts = urlsplit(base)
        self.prefix = parts.path.rstrip("/")
        origin = f"{parts.scheme}://{connect_to or parts.netloc}"
        self.client = httpx.AsyncClient(
            base_url=origin,
            headers={"Host": parts.netloc.split(":")[0]} if connect_to else {},
            verify=not connect_to,  # a local test stack uses a self-signed bootstrap certificate
            timeout=30,
            limits=httpx.Limits(max_connections=500, max_keepalive_connections=500),
        )
        self.ext = {"sni_hostname": sni} if sni else {}
        self.latency: dict[str, list[float]] = defaultdict(list)
        self.errors: Counter[str] = Counter()
        self.products: list[dict[str, str]] = []

    async def call(self, name: str, method: str, path: str, **kw: object) -> httpx.Response | None:
        t0 = time.perf_counter()
        try:
            r = await self.client.request(method, self.prefix + path, extensions=self.ext, **kw)  # type: ignore[arg-type]
        except httpx.HTTPError as exc:
            self.errors[f"{name}: {type(exc).__name__}"] += 1
            return None
        self.latency[name].append((time.perf_counter() - t0) * 1000)
        if r.status_code >= 400:
            self.errors[f"{name}: HTTP {r.status_code}"] += 1
        return r

    async def warm_up(self) -> None:
        r = await self.call("warmup", "GET", "/products/search", params={"limit": 100, "facets": "false"})
        assert r is not None and r.status_code == 200, "API not reachable / no products indexed"
        self.products = r.json()["items"]
        assert self.products, "no products in the index"
        self.latency.clear()

    async def user(self, deadline: float, session_id: str) -> None:
        headers = {"X-Session-Id": session_id}
        names, weights = zip(*MIX, strict=True)
        while time.perf_counter() < deadline:
            action = random.choices(names, weights)[0]  # noqa: S311 - load mix, not security
            if action == "search":
                q = " ".join(random.sample(WORDS, 2))
                await self.call("search", "GET", "/products/search", params={"q": q}, headers=headers)
            elif action == "browse":
                await self.call(
                    "browse", "GET", "/products/search", params={"sort": "price_asc"}, headers=headers
                )
            elif action == "product":
                p = random.choice(self.products)  # noqa: S311
                await self.call("product", "GET", f"/products/{p['slug']}", headers=headers)
            elif action == "recs":
                await self.call(
                    "recs", "GET", "/recommendations/popular", params={"limit": 12}, headers=headers
                )
            elif action == "suggest":
                await self.call("suggest", "GET", "/products/suggest", params={"q": random.choice(WORDS)[:4]})  # noqa: S311
            else:
                p = random.choice(self.products)  # noqa: S311
                detail = await self.call("product", "GET", f"/products/{p['id']}")
                if detail is not None and detail.status_code == 200 and detail.json()["variants"]:
                    variant = detail.json()["variants"][0]["id"]
                    await self.call(
                        "quote",
                        "POST",
                        "/checkout/quote",
                        json={"items": [{"variant_id": variant, "quantity": 1}]},
                    )

    async def run(self, users: int, seconds: int) -> float:
        await self.warm_up()
        start = time.perf_counter()
        await asyncio.gather(*(self.user(start + seconds, f"loadtest{i:05d}") for i in range(users)))
        return time.perf_counter() - start


def pct(values: list[float], p: float) -> float:
    return (
        statistics.quantiles(values, n=100)[int(p) - 1] if len(values) >= 2 else (values[0] if values else 0)
    )


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://localhost:8000/api/v1")
    ap.add_argument("--users", type=int, default=50)
    ap.add_argument("--seconds", type=int, default=60)
    ap.add_argument("--connect-to", help="host:port to connect to instead of DNS (local stacks)")
    ap.add_argument("--sni", help="TLS server name when using --connect-to")
    args = ap.parse_args()

    runner = Runner(args.base, args.sni, args.connect_to)
    elapsed = asyncio.run(runner.run(args.users, args.seconds))
    total = sum(len(v) for v in runner.latency.values())
    print(f"\n{args.users} users, {elapsed:.0f}s, {total} requests, {total / elapsed:.0f} req/s\n")
    print(f"{'endpoint':<10}{'requests':>10}{'req/s':>8}{'p50 ms':>9}{'p95 ms':>9}{'p99 ms':>9}")
    for name, values in sorted(runner.latency.items()):
        print(
            f"{name:<10}{len(values):>10}{len(values) / elapsed:>8.0f}"
            f"{pct(values, 50):>9.0f}{pct(values, 95):>9.0f}{pct(values, 99):>9.0f}"
        )
    print("\nerrors:", dict(runner.errors) or "none")


if __name__ == "__main__":
    main()
