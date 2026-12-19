"""
Measure how many input tokens each layer of the baseline request adds.

Each row adds one layer to the request and makes one minimal call (max_tokens=16) through
LiteLLM; the provider's own `prompt_tokens` is recorded, so hidden template and tool-use text
is included. That costs a little: about 12 calls of up to ~25k input tokens each.

    python measure_layers.py --yes            # the "where's my refund?" request on turn 3
    python measure_layers.py --yes --image    # ...with a 1000x800 screenshot attached

Writes results/layers.csv; the numbers feed the stacked bar on the "what goes in" slide.
Not measured: reasoning from earlier turns (it only exists after real calls; see replay.py).
"""

import argparse
import asyncio
import base64
import csv
import json

from common import (BASE, FIX, LITELLM_EXTRA, MCP_CATALOG, MODEL, SUPPORT_TOOLS, SYSTEM_PROMPT, call_tool,
                    get_user, image_part, llm, render, search_docs)

USER_TEXT = "where's my refund?"
DUMMY_TOOL = {"type": "function", "function": {"name": "noop", "description": "",
                                               "parameters": {"type": "object", "properties": {}}}}


def ticket(reply: str, category: str, order_id: str | None) -> str:
    return json.dumps({"reply": reply, "category": category, "needs_action": False,
                       "order_id": order_id, "priority": "normal"})


# Earlier turns of the same chat, as the baseline stores them (canned, no model calls needed).
HISTORY_TEXT = [
    {"role": "user", "content": "hi"},
    {"role": "assistant", "content": ticket("Hi Mara, how can I help you today?", "other", None)},
    {"role": "user", "content": "I sent the keyboard back last week"},
]
HISTORY_TOOLS = [
    {"role": "assistant", "content": None, "tool_calls": [
        {"id": "call_01", "type": "function",
         "function": {"name": "search_orders", "arguments": json.dumps({"customer_id": "u_42"})}}]},
    {"role": "tool", "tool_call_id": "call_01", "content": json.dumps(call_tool("search_orders", {}), indent=2)},
    {"role": "assistant", "content": None, "tool_calls": [
        {"id": "call_02", "type": "function",
         "function": {"name": "get_order", "arguments": json.dumps({"order_id": "A1001"})}}]},
    {"role": "tool", "tool_call_id": "call_02",
     "content": json.dumps(call_tool("get_order", {"order_id": "A1001"}), indent=2)},
]
HISTORY_CLOSE = [
    {"role": "assistant", "content": ticket(
        "Hi Mara, thanks. We received the keyboard from order A1001 on 11 December and it passed inspection, "
        "so your refund has been started. You'll get an email when it's paid.", "refund_status", "A1001")},
]


def user_msg(image: bool) -> dict:
    content = []
    if image:
        content.append(image_part(base64.b64encode((FIX / "screenshot.png").read_bytes()).decode()))
    content.append({"type": "text", "text": USER_TEXT})
    return {"role": "user", "content": content}


async def prompt_tokens(system: str | None, tools: list, messages: list) -> int:
    msgs = ([{"role": "system", "content": system}] if system else []) + messages
    kwargs = {"model": MODEL, "messages": msgs, "max_tokens": 16, "extra_body": LITELLM_EXTRA}
    if tools:
        kwargs["tools"] = tools
    resp = await llm.chat.completions.create(**kwargs)
    return resp.usage.prompt_tokens


async def main(image: bool):
    user = await get_user()
    docs = await search_docs(USER_TEXT, top_k=8)
    sys_empty = SYSTEM_PROMPT.format(user_profile="", docs="")
    sys_profile = SYSTEM_PROMPT.format(user_profile=user.profile_json, docs="")
    sys_full = SYSTEM_PROMPT.format(user_profile=user.profile_json, docs=render(docs))
    turn = [user_msg(False)]

    # (label, bucket, system, tools, messages). Each row is a full request; the difference is the layer.
    steps = [
        ("User message", "what the user typed", None, [], turn),
        ("Tool-use preamble (provider)", "text you never wrote", None, [DUMMY_TOOL], turn),
        ("Support tool schemas (6)", "text you wrote once", None, SUPPORT_TOOLS, turn),
        ("Rest of MCP catalog (26)", "text you wrote once", None, MCP_CATALOG, turn),
        ("System prompt", "text you wrote once", sys_empty, MCP_CATALOG, turn),
        ("Customer profile (CRM JSON)", "text that grows", sys_profile, MCP_CATALOG, turn),
        ("Retrieved articles (8)", "text that grows", sys_full, MCP_CATALOG, turn),
        ("Conversation history", "text that grows", sys_full, MCP_CATALOG, HISTORY_TEXT + HISTORY_CLOSE + turn),
        ("Earlier tool calls and results", "text that grows", sys_full, MCP_CATALOG,
         HISTORY_TEXT + HISTORY_TOOLS + HISTORY_CLOSE + turn),
    ]
    if image:
        steps.append(("Screenshot 1000x800", "what the user typed", sys_full, MCP_CATALOG,
                      HISTORY_TEXT + HISTORY_TOOLS + HISTORY_CLOSE + [user_msg(True)]))

    counts = []
    for _, _, s, t, m in steps:  # sequential: avoids rate limits and keeps results in order
        counts.append(await prompt_tokens(s, t, m))

    # The first row is a whole minimal request: the user's text plus the chat template around it.
    # Sending the text twice tells us what the text alone costs; the rest of row 1 is framing.
    doubled = await prompt_tokens(None, [], [{"role": "user", "content": [
        {"type": "text", "text": f"{USER_TEXT} {USER_TEXT}"}]}])
    text_only = doubled - counts[0]
    steps = [("Chat template and framing", "text you never wrote", None, [], turn)] + steps
    counts = [counts[0] - text_only] + counts

    rows, prev = [], 0
    for (label, bucket, *_), n in zip(steps, counts):
        rows.append({"layer": label, "bucket": bucket, "tokens": n - prev, "cumulative": n})
        prev = n

    out = BASE / "results"
    out.mkdir(exist_ok=True)
    with open(out / "layers.csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)

    print(f'"{USER_TEXT}": {len(USER_TEXT.split())} words, ~{round(len(USER_TEXT) / 4)} tokens by the chars/4 rule\n')
    print(f"{'layer':34} {'bucket':22} {'tokens':>8} {'total':>8}")
    for r in rows:
        print(f"{r['layer']:34} {r['bucket']:22} {r['tokens']:>8,} {r['cumulative']:>8,}")
    print("\nby bucket:")
    buckets: dict[str, int] = {}
    for r in rows:
        buckets[r["bucket"]] = buckets.get(r["bucket"], 0) + r["tokens"]
    for b, n in buckets.items():
        print(f"  {b:22} {n:>8,}  ({n / prev:.0%})")
    print(f"\nmodel: {MODEL}; wrote {out / 'layers.csv'}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--image", action="store_true", help="attach the 1000x800 screenshot")
    ap.add_argument("--yes", action="store_true", help="confirm the ~12 small paid calls")
    a = ap.parse_args()
    if not MODEL:
        raise SystemExit("Set DEMO_MODEL to the model name your LiteLLM proxy uses (see .env.example).")
    if not a.yes:
        raise SystemExit("This makes ~12 small paid calls (max_tokens=16). Re-run with --yes.")
    asyncio.run(main(a.image))
