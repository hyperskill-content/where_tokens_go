"""
Token prices from Langfuse model definitions.

Langfuse keeps a maintained list of model prices (plus any project or organization models you
add), including pricing tiers such as long-context rates. This module reads them from the
Langfuse public API, matches a model name the same way Langfuse does, and prices one call's usage.

It reads the raw JSON instead of the SDK's typed models, so it works with Langfuse Cloud and with
self-hosted servers whose responses lack newer fields (e.g. `scope` on a v4 server).

Usage buckets are exclusive, as Langfuse expects: `input` is uncached input only, cached reads
and cache writes are separate buckets, and `output` includes reasoning tokens.

    python pricing.py kimi-k3     # show the matched definition and its prices
"""

import operator
import os
import re
import sys
from datetime import datetime
from functools import cache

import httpx

# Our bucket -> the usage-type keys Langfuse model definitions use for it, in order of preference.
ALIASES = {
    "input": ["input", "input_tokens", "prompt_tokens"],
    "cache_read": ["input_cached_tokens", "cache_read_input_tokens", "input_cache_read", "input_cached"],
    "cache_write": ["cache_creation_input_tokens", "input_cache_creation", "input_cache_write",
                    "input_cache_creation_5m"],
    "output": ["output", "output_tokens", "completion_tokens"],
}
DEFAULT_KEYS = {"input": "input", "cache_read": "input_cached_tokens",
                "cache_write": "cache_creation_input_tokens", "output": "output"}
SCOPE_RANK = {"PROJECT": 0, "ORGANIZATION": 1, "LANGFUSE": 2}
OPS = {"gt": operator.gt, "gte": operator.ge, "lt": operator.lt, "lte": operator.le,
       "eq": operator.eq, "neq": operator.ne}

ENABLED = bool(os.getenv("LANGFUSE_PUBLIC_KEY"))


@cache
def _models() -> list[dict]:
    base = (os.getenv("LANGFUSE_BASE_URL") or os.getenv("LANGFUSE_HOST") or "https://cloud.langfuse.com").rstrip("/")
    auth = (os.environ["LANGFUSE_PUBLIC_KEY"], os.environ["LANGFUSE_SECRET_KEY"])
    out, page = [], 1
    with httpx.Client(base_url=base, auth=auth, timeout=30) as http:
        while True:
            res = http.get("/api/public/models", params={"page": page, "limit": 100})
            if res.status_code == 401:
                raise RuntimeError(f"Langfuse at {base} rejected the keys (401). Check that the keys "
                                   "belong to this host, and that your shell has no stale LANGFUSE_* variables.")
            res.raise_for_status()
            body = res.json()
            out += body["data"]
            if page >= body["meta"]["totalPages"]:
                return out
            page += 1


def _scope(m: dict) -> str:
    # Newer servers send `scope`; older ones only say whether Langfuse manages the definition.
    return m.get("scope") or ("LANGFUSE" if m.get("isLangfuseManaged") else "PROJECT")


def _start(m: dict) -> float:
    s = m.get("startDate")
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp() if s else float("-inf")


@cache
def find_model(name: str) -> dict | None:
    """The Langfuse model definition whose match pattern fits `name` (project > org > Langfuse)."""
    names = {name, name.split("/", 1)[-1]}  # also try without a LiteLLM provider prefix
    hits = []
    for m in _models():
        try:
            pattern = re.compile(m["matchPattern"])
        except re.error:
            continue
        if any(pattern.search(n) for n in names):
            hits.append(m)
    if not hits:
        return None
    hits.sort(key=lambda m: (SCOPE_RANK.get(_scope(m), 3), -_start(m)))
    return hits[0]


def _tier_prices(model: dict, lf_usage: dict) -> tuple[str, dict[str, float]]:
    tiers = sorted(model.get("pricingTiers") or [], key=lambda t: t["priority"])
    for tier in tiers:
        if tier["isDefault"]:
            continue
        ok = True
        for c in tier["conditions"]:
            if "usageDetailPattern" not in c:
                ok = False  # model-parameter conditions (fast mode, priority tier): not used by this demo
                break
            flags = 0 if c.get("caseSensitive") else re.IGNORECASE
            total = sum(v for k, v in lf_usage.items() if re.search(c["usageDetailPattern"], k, flags))
            if not OPS[c["operator"].lower()](total, c["value"]):
                ok = False
                break
        if ok:
            return tier["name"], dict(tier["prices"])
    default = next((t for t in tiers if t["isDefault"]), None)
    if default:
        return default["name"], dict(default["prices"])
    return "default", {k: v["price"] for k, v in (model.get("prices") or {}).items()}


def price_call(model_name: str, usage: dict) -> dict:
    """
    usage: exclusive buckets {"input", "cache_read", "cache_write", "output"}.
    Returns {"matched": definition name or None, "tier": ..., "keys": {bucket: langfuse key},
             "usage_details": {langfuse key: tokens}, "cost": {bucket: usd} or None}.
    """
    model = None
    if ENABLED:
        try:
            model = find_model(model_name)
        except Exception as e:  # Langfuse unreachable or misconfigured: report usage without cost
            print(f"pricing: could not load Langfuse model definitions ({e.__class__.__name__}: {e})")
    if model is None:
        return {"matched": None, "tier": None, "cost": None, "keys": DEFAULT_KEYS,
                "usage_details": {DEFAULT_KEYS[b]: usage[b] for b in DEFAULT_KEYS}}

    _, base_prices = _tier_prices(model, {})
    keys = {}
    for bucket, aliases in ALIASES.items():
        keys[bucket] = next((a for a in aliases if a in base_prices), DEFAULT_KEYS[bucket])
    lf_usage = {keys[b]: usage[b] for b in ALIASES}

    tier, prices = _tier_prices(model, lf_usage)
    cost = {}
    for bucket in ALIASES:
        p = prices.get(keys[bucket])
        if p is None and bucket != "input":
            p = prices.get(keys["input"], 0.0)  # no separate cache price: bill as plain input
        cost[bucket] = usage[bucket] * (p or 0.0)
    return {"matched": model["modelName"], "tier": tier, "keys": keys, "usage_details": lf_usage, "cost": cost}


if __name__ == "__main__":
    name = sys.argv[1] if len(sys.argv) > 1 else os.getenv("PRICE_MODEL") or os.getenv("DEMO_MODEL", "")
    if not ENABLED:
        sys.exit("Set LANGFUSE_PUBLIC_KEY / LANGFUSE_SECRET_KEY / LANGFUSE_BASE_URL first.")
    m = find_model(name)
    if not m:
        sys.exit(f"No Langfuse model definition matches {name!r}. Set PRICE_MODEL or add a custom model in Langfuse.")
    print(f"{name!r} -> {m['modelName']} ({_scope(m)}), pattern {m['matchPattern']}")
    tiers = sorted(m.get("pricingTiers") or [], key=lambda t: t["priority"])
    for t in tiers:
        print(f"  tier {t['name']!r} (priority {t['priority']}):")
        for k, v in t["prices"].items():
            print(f"    {k:32} ${v * 1e6:,.4f} / 1M")
    if not tiers:
        for k, v in (m.get("prices") or {}).items():
            print(f"  {k:32} ${v['price'] * 1e6:,.4f} / 1M")
