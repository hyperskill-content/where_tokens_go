"""
Replay the same conversations through each stage of /support/chat/staged and compare
tokens, cost, latency and quality. This spends real money; see README.md for an estimate.

    python replay.py --yes                      # all 20 conversations, stages 0-5
    python replay.py --yes --stages 0 4 --limit 5

Runs the FastAPI app in-process (no server needed). Writes:
    results/replay_<timestamp>_turns.csv     one row per user turn
    results/replay_<timestamp>_summary.csv   one row per stage
"""

import argparse
import asyncio
import base64
import csv
import json
import statistics
import time
from collections import defaultdict

import httpx

from common import BASE, FIX, MODEL, PRICE_MODEL, flush
import pricing
from main import app
from staged import STAGES

CONVERSATIONS = json.loads((FIX / "conversations.json").read_text())


def check(expected: dict, ticket: dict | None, tools_called: list[str]) -> dict:
    """Quality checks on the final turn of a conversation. All must pass for the conversation to pass."""
    if not ticket:
        return {"valid_ticket": False, "category": False, "order_id": False, "needs_action": False, "tool": False}
    cats = expected["category"] if isinstance(expected["category"], list) else [expected["category"]]
    return {
        "valid_ticket": True,
        "category": ticket.get("category") in cats,
        "order_id": "order_id" not in expected or ticket.get("order_id") == expected["order_id"],
        "needs_action": "needs_action" not in expected or ticket.get("needs_action") == expected["needs_action"],
        "tool": "tool" not in expected or expected["tool"] in tools_called,
    }


async def run_conversation(http, stage: int, convo: dict, run_id: str, sem: asyncio.Semaphore) -> list[dict]:
    rows, tools_so_far = [], []
    session = f"{convo['id']}-{run_id}"
    async with sem:
        for i, turn in enumerate(convo["turns"]):
            body = {"session_id": session, "message": turn["message"]}
            if turn.get("screenshot"):
                body["screenshot"] = base64.b64encode((FIX / turn["screenshot"]).read_bytes()).decode()
            r = await http.post("/support/chat/staged", params={"stage": stage}, json=body, timeout=600)
            r.raise_for_status()
            d = r.json()
            tools_so_far += d["tools_called"]
            row = {
                "stage": stage, "stage_name": d["stage_name"], "conversation": convo["id"], "turn": i + 1,
                "message": turn["message"], "calls": d["calls"], "retries": d["retries"],
                "tools_called": " ".join(d["tools_called"]),
                "first_call_prompt": d["first_call_prompt"],
                # All input the turn sent, whatever it was billed as. tok_input alone is only the uncached part.
                "tok_prompt_total": d["usage"]["input"] + d["usage"]["cache_read"] + d["usage"]["cache_write"],
                **{f"tok_{k}": v for k, v in d["usage"].items()},
                "cost_usd": d["cost_usd"]["total"] if d["cost_usd"] else None,
                "litellm_cost_usd": d["litellm_cost_usd"], "latency_s": d["latency_s"],
                "category": (d["ticket"] or {}).get("category"), "reply": (d["ticket"] or {}).get("reply"),
            }
            if i == len(convo["turns"]) - 1:
                checks = check(convo["expected"], d["ticket"], tools_so_far)
                row |= {f"ok_{k}": v for k, v in checks.items()} | {"passed": all(checks.values())}
            rows.append(row)
            cost = f"${row['cost_usd']:.4f}" if row["cost_usd"] is not None else "no price"
            print(f"  stage {stage} {convo['id']} turn {i + 1}: {row['tok_prompt_total']:>7,} in "
                  f"{d['usage']['cache_read']:>7,} cached {d['usage']['output']:>6,} out  {cost}  {d['latency_s']}s")
    return rows


def _sum(rs, key, nd):
    vals = [r[key] for r in rs]
    return None if any(v is None for v in vals) else round(sum(vals), nd)


def _avg(rs, key, nd):
    total = _sum(rs, key, 10)
    return None if total is None else round(total / len(rs), nd)


def summarise(rows: list[dict]) -> list[dict]:
    by_stage = defaultdict(list)
    for r in rows:
        by_stage[r["stage"]].append(r)
    out = []
    for stage, rs in sorted(by_stage.items()):
        finals = [r for r in rs if "passed" in r]
        n = len(rs)
        out.append({
            "stage": stage, "stage_name": STAGES[stage], "turns": n,
            "calls_per_turn": round(sum(r["calls"] for r in rs) / n, 2),
            "retries": sum(r["retries"] for r in rs),
            "prompt_per_turn": round(sum(r["tok_prompt_total"] for r in rs) / n),  # all input, cached or not
            "input_per_turn": round(sum(r["tok_input"] for r in rs) / n),          # uncached input only
            "cache_read_per_turn": round(sum(r["tok_cache_read"] for r in rs) / n),
            "cache_write_per_turn": round(sum(r["tok_cache_write"] for r in rs) / n),
            "output_per_turn": round(sum(r["tok_output"] for r in rs) / n),
            "reasoning_per_turn": round(sum(r["tok_reasoning"] for r in rs) / n),
            "cost_per_turn_usd": _avg(rs, "cost_usd", 5),
            "cost_total_usd": _sum(rs, "cost_usd", 4),
            "litellm_cost_per_turn_usd": _avg(rs, "litellm_cost_usd", 5),
            "latency_p50_s": round(statistics.median(r["latency_s"] for r in rs), 2),
            "latency_p90_s": round(statistics.quantiles([r["latency_s"] for r in rs], n=10)[-1], 2) if n > 1 else rs[0]["latency_s"],
            "quality_pass_rate": round(sum(r["passed"] for r in finals) / len(finals), 3) if finals else None,
        })
    return out


def write_csv(path, rows):
    keys = list(dict.fromkeys(k for r in rows for k in r))
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=keys)
        w.writeheader()
        w.writerows(rows)


async def main(stages: list[int], limit: int | None, concurrency: int):
    convos = CONVERSATIONS[:limit] if limit else CONVERSATIONS
    run_id = time.strftime("%Y%m%d-%H%M%S")
    sem = asyncio.Semaphore(concurrency)
    rows = []
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://demo") as http:
        for stage in stages:
            print(f"stage {stage} ({STAGES[stage]})")
            results = await asyncio.gather(*(run_conversation(http, stage, c, run_id, sem) for c in convos))
            rows += [r for conv_rows in results for r in conv_rows]
    flush()

    out = BASE / "results"
    out.mkdir(exist_ok=True)
    summary = summarise(rows)
    write_csv(out / f"replay_{run_id}_turns.csv", rows)
    write_csv(out / f"replay_{run_id}_summary.csv", summary)

    print(f"\nmodel: {MODEL}, conversations: {len(convos)}")
    hdr = ["stage", "stage_name", "prompt_per_turn", "cache_read_per_turn", "output_per_turn",
           "cost_per_turn_usd", "latency_p50_s", "quality_pass_rate"]
    print("  ".join(f"{h:>14}" for h in hdr))
    for s in summary:
        print("  ".join(f"{str(s[h]):>14}" for h in hdr))
    print(f"\nwrote results/replay_{run_id}_turns.csv and _summary.csv")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--stages", type=int, nargs="+", default=list(STAGES))
    ap.add_argument("--limit", type=int, help="only the first N conversations")
    ap.add_argument("--concurrency", type=int, default=4)
    ap.add_argument("--yes", action="store_true", help="confirm you want to spend API credits")
    a = ap.parse_args()
    if not MODEL:
        raise SystemExit("Set DEMO_MODEL to the model name your LiteLLM proxy uses (see .env.example).")
    if not pricing.ENABLED:
        print("Langfuse keys not set: costs will be empty (LiteLLM's own cost is still recorded).")
    elif not pricing.find_model(PRICE_MODEL or MODEL):
        print(f"No Langfuse price definition matches {PRICE_MODEL or MODEL!r}; the response's model name "
              "is tried per call. Set PRICE_MODEL if costs come out empty.")
    if not a.yes:
        n = len(CONVERSATIONS[:a.limit] if a.limit else CONVERSATIONS)
        turns = sum(len(c["turns"]) for c in CONVERSATIONS[:n])
        print(f"Would replay {n} conversations ({turns} user turns) through stages {a.stages} on {MODEL}.")
        print("This calls the API and costs money. Re-run with --yes to go ahead.")
    else:
        asyncio.run(main(a.stages, a.limit, a.concurrency))
