"""
Add a custom model price definition to your Langfuse project, through the Langfuse SDK.

Langfuse has no built-in definitions for Kimi (Moonshot) models, so the demo can't price calls
until you add one. Take the prices from Moonshot's pricing page (USD per 1M tokens) and run:

    python add_model_price.py --input 2.00 --output X --cache-read X --cache-write X
    python add_model_price.py --model kimi-k3.1-pro --input ... --output ... --cache-read ... --cache-write ...

Without --yes it prints the definition and stops. The match pattern is exact (case-insensitive,
optional `moonshot/` prefix), so `kimi-k3` doesn't also match `kimi-k3.1-pro`.
"""

import argparse
import os
import re
import sys

import pricing

# Usage keys, as demo/common.py and pricing.py report them.
KEYS = {"input": "input", "output": "output",
        "cache_read": "input_cached_tokens", "cache_write": "cache_creation_input_tokens",
        "cache_write_1h": "input_cache_creation_1h"}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--model", default=os.getenv("PRICE_MODEL") or os.getenv("DEMO_MODEL"),
                    help="model name as the API returns it (default: PRICE_MODEL or DEMO_MODEL)")
    ap.add_argument("--input", type=float, required=True, help="uncached input, USD per 1M tokens")
    ap.add_argument("--output", type=float, required=True, help="output, USD per 1M tokens")
    ap.add_argument("--cache-read", type=float, help="cache hit, USD per 1M tokens")
    ap.add_argument("--cache-write", type=float, help="cache write (5-minute TTL), USD per 1M tokens")
    ap.add_argument("--cache-write-1h", type=float, help="cache write (1-hour TTL), USD per 1M tokens")
    ap.add_argument("--yes", action="store_true", help="create the definition")
    a = ap.parse_args()

    if not a.model:
        sys.exit("No model name: pass --model or set DEMO_MODEL.")
    if not pricing.ENABLED:
        sys.exit("Set LANGFUSE_PUBLIC_KEY / LANGFUSE_SECRET_KEY / LANGFUSE_BASE_URL first.")

    per_m = {"input": a.input, "output": a.output, "cache_read": a.cache_read,
             "cache_write": a.cache_write, "cache_write_1h": a.cache_write_1h}
    prices = {KEYS[k]: v / 1e6 for k, v in per_m.items() if v is not None}
    pattern = rf"(?i)^(moonshot/)?{re.escape(a.model)}$"

    print(f"model_name:    {a.model}\nmatch_pattern: {pattern}\nprices (USD per 1M tokens):")
    for k, v in per_m.items():
        if v is not None:
            print(f"  {KEYS[k]:32} {v:,.4f}")

    existing = pricing.find_model(a.model)
    if existing and pricing._scope(existing) != "LANGFUSE":
        print(f"\nNote: a custom definition already matches ({existing['modelName']}). "
              "Delete or edit it in Langfuse (Project Settings > Models) instead of adding a second one.")
        return
    if not a.yes:
        print("\nDry run. Re-run with --yes to create it.")
        return

    from langfuse import get_client
    from langfuse.api import ModelUsageUnit, PricingTierInput

    try:
        get_client().api.models.create(
            model_name=a.model, match_pattern=pattern, unit=ModelUsageUnit.TOKENS,
            pricing_tiers=[PricingTierInput(name="Standard", is_default=True, priority=0,
                                            conditions=[], prices=prices)],
        )
    except Exception as e:
        # Older self-hosted servers return a model without newer fields (e.g. `scope`), which the
        # SDK fails to parse even though the definition was created. Check below either way.
        print(f"\nSDK raised {e.__class__.__name__}; checking whether the definition was created.")

    pricing._models.cache_clear()
    pricing.find_model.cache_clear()
    m = pricing.find_model(a.model)
    if m and m["modelName"] == a.model and pricing._scope(m) != "LANGFUSE":
        print(f"\nCreated. Check it with: python pricing.py {a.model}")
    else:
        sys.exit("\nThe definition was not created. Check the error above, or add it in the Langfuse UI.")


if __name__ == "__main__":
    main()
