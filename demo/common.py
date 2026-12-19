"""Shared plumbing for the demo: client, Redis, fixtures, fake tools, fake RAG, pricing, tracing."""

import hashlib
import json
import os
import re
from contextlib import contextmanager
from pathlib import Path

from openai import AsyncOpenAI
from pydantic import BaseModel

import pricing

BASE = Path(__file__).resolve().parent
FIX = BASE / "fixtures"

# Any model behind a LiteLLM proxy, called in the OpenAI chat-completions format.
MODEL = os.getenv("DEMO_MODEL", "")             # the model name as your LiteLLM proxy knows it
PRICE_MODEL = os.getenv("PRICE_MODEL", "")      # name to look up in Langfuse, if different from the response's model
llm = AsyncOpenAI(base_url=os.getenv("LITELLM_BASE_URL", "http://localhost:4000"),
                  api_key=os.getenv("LITELLM_API_KEY", "missing"))
# Let LiteLLM drop parameters the chosen model doesn't support (e.g. reasoning_effort on a non-reasoning model).
# Set LITELLM_DROP_PARAMS=0 when pointing straight at a provider (e.g. https://api.moonshot.ai/v1).
LITELLM_EXTRA = {"drop_params": True} if os.getenv("LITELLM_DROP_PARAMS", "1") == "1" else {}

# REDIS_URL=fake (the default) uses an in-process fakeredis, so the demo runs with no services.
# Set REDIS_URL=redis://localhost:6379 to use a real Redis (see compose.yaml).
if os.getenv("REDIS_URL", "fake") == "fake":
    import fakeredis

    redis = fakeredis.FakeAsyncRedis()
else:
    import redis.asyncio as aioredis

    redis = aioredis.from_url(os.environ["REDIS_URL"])


# ---------------------------------------------------------------- prompts and tools

SYSTEM_PROMPT = (BASE / "prompts" / "support_system.md").read_text()


def _fn(t: dict) -> dict:
    return {"type": "function", "function": {"name": t["name"], "description": t["description"],
                                             "parameters": t["input_schema"]}}


_CATALOG = json.loads((BASE / "tools" / "mcp_catalog.json").read_text())
MCP_CATALOG = [_fn(t) for t in _CATALOG]
SUPPORT_TOOL_NAMES = ["get_order", "search_orders", "get_refund_status",
                      "get_shipment_tracking", "issue_refund", "create_ticket"]
SUPPORT_TOOLS = [_fn(t) for t in _CATALOG if t["name"] in SUPPORT_TOOL_NAMES]


def image_part(b64_png: str) -> dict:
    return {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64_png}"}}


# ---------------------------------------------------------------- the user

class ChatRequest(BaseModel):
    session_id: str
    message: str
    screenshot: str | None = None  # base64 PNG


class User(BaseModel):
    id: str
    profile: dict

    @property
    def profile_json(self) -> str:
        return json.dumps(self.profile, indent=2)

    @property
    def profile_summary(self) -> str:
        p = self.profile
        return (f"customer_id: {p['customer_id']}\nfirst_name: {p['name'].split()[0]}\n"
                f"tier: {p['tier']}\npreferred_language: {p['preferred_language']}\n"
                f"open_tickets: {[t['id'] + ' ' + t['summary'] for t in p['recent_tickets'] if t['status'] == 'open']}")


async def get_user() -> User:
    return User(id="u_42", profile=json.loads((FIX / "user_profile.json").read_text()))


# ---------------------------------------------------------------- fake RAG

KB = {p.stem: p.read_text() for p in sorted((FIX / "kb").glob("*.md"))}
_WORD = re.compile(r"[a-z]{3,}")


def _score(query: str, text: str) -> int:
    q = set(_WORD.findall(query.lower()))
    return sum(w in q for w in _WORD.findall(text.lower()))


async def search_docs(query: str, top_k: int = 8, snippets: bool = False) -> list[str]:
    """Keyword-overlap 'vector store'. Deterministic, so every run retrieves the same text.

    snippets=False returns whole articles (stage 0-2); snippets=True returns the title plus
    the single best-matching paragraph of each article (stage 3+).
    """
    ranked = sorted(KB.items(), key=lambda kv: (-_score(query, kv[1]), kv[0]))[:top_k]
    if not snippets:
        return [text for _, text in ranked]
    out = []
    for _, text in ranked:
        title, *paras = [p for p in text.split("\n\n") if p.strip()]
        best = max(paras, key=lambda p: _score(query, p))
        out.append(f"{title}\n\n{best}")
    return out


def render(docs: list[str]) -> str:
    return "\n\n---\n\n".join(docs)


# ---------------------------------------------------------------- fake tools

ORDERS = json.loads((FIX / "orders.json").read_text())
REFUNDS = json.loads((FIX / "refunds.json").read_text())
TRACKING = json.loads((FIX / "tracking.json").read_text())

# Stage 3+: what each tool result is cut down to. Everything else is noise to the model.
TRIM = {
    "get_order": ["order_id", "status", "created_at", "line_items.name", "line_items.quantity",
                  "total_eur", "promised_delivery", "return"],
    "search_orders": ["order_id", "status", "created_at", "line_items.name", "total_eur"],
    "get_refund_status": ["refund_id", "amount_eur", "method", "state", "expected_settlement"],
    "get_shipment_tracking": ["carrier", "status", "promised_delivery", "events.-1"],
}


def _project(obj: dict, fields: list[str]) -> dict:
    out: dict = {}
    for f in fields:
        head, _, tail = f.partition(".")
        if head not in obj:
            continue
        val = obj[head]
        if tail == "-1" and isinstance(val, list):
            out[head] = val[-1:]
        elif tail and isinstance(val, list):
            prev = out.setdefault(head, [{} for _ in val])
            for d, item in zip(prev, val):
                d[tail] = item.get(tail)
        else:
            out[head] = val
    return out


def call_tool(name: str, args: dict, trim: bool = False):
    oid = args.get("order_id")
    if name == "get_order":
        data = ORDERS.get(oid, {"error": f"order {oid} not found"})
    elif name == "search_orders":
        status = args.get("status")
        data = [o for o in ORDERS.values() if not status or o["status"] == status]
    elif name == "get_refund_status":
        data = REFUNDS.get(oid, {"error": f"no refund for order {oid}"})
    elif name == "get_shipment_tracking":
        data = TRACKING.get(oid, {"error": f"no shipment for order {oid}"})
    elif name == "create_ticket":
        tid = "T-" + hashlib.sha1(json.dumps(args, sort_keys=True).encode()).hexdigest()[:4].upper()
        data = {"ticket_id": tid, "status": "open", "sla": "1 business day"}
    elif name == "issue_refund":
        data = {"refund_id": "R-" + hashlib.sha1(str(oid).encode()).hexdigest()[:5].upper(),
                "status": "pending_approval", "order_id": oid}
    else:
        data = {"error": f"{name} is not available to the support bot"}

    if trim and name in TRIM and "error" not in data:
        data = [_project(o, TRIM[name]) for o in data] if isinstance(data, list) else _project(data, TRIM[name])
    return data


async def run_tools(message, trim: bool = False) -> list[dict]:
    """Run every tool call in an assistant message; return one `tool` message per call."""
    results = []
    for tc in message.tool_calls or []:
        try:
            args = json.loads(tc.function.arguments or "{}")
        except json.JSONDecodeError:
            args = {}
        data = call_tool(tc.function.name, args, trim=trim)
        results.append({"role": "tool", "tool_call_id": tc.id,
                        "content": json.dumps(data, indent=None if trim else 2)})
    return results


# ---------------------------------------------------------------- parsing

def parse_ticket(message) -> dict | None:
    """Return the JSON ticket from the assistant's final text, or None if it isn't valid."""
    text = (message.content or "") if message else ""
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end < start:
        return None
    try:
        ticket = json.loads(text[start:end + 1])
    except json.JSONDecodeError:
        return None
    return ticket if isinstance(ticket, dict) and "reply" in ticket else None


def dump_message(message) -> dict:
    """The assistant message as a plain dict, unchanged (incl. any reasoning/thinking fields LiteLLM
    returns), so it can go back into the next request and into Redis."""
    return message.model_dump(exclude_none=True)


# ---------------------------------------------------------------- usage and cost

def _get(obj, name, default=0):
    if obj is None:
        return default
    val = getattr(obj, name, None)
    if val is None and getattr(obj, "model_extra", None):
        val = obj.model_extra.get(name)
    return val if val is not None else default


def usage_of(resp) -> dict:
    """Exclusive buckets from an OpenAI-format usage block (as LiteLLM returns it).

    prompt_tokens includes cached reads (and, for Anthropic via LiteLLM, cache writes), so both
    are subtracted to get uncached input. completion_tokens includes reasoning tokens.
    """
    u = resp.usage
    ptd, ctd = _get(u, "prompt_tokens_details", None), _get(u, "completion_tokens_details", None)
    cache_read = _get(ptd, "cached_tokens")
    cache_write = _get(ptd, "cache_write_tokens") or _get(u, "cache_creation_input_tokens")
    prompt = _get(u, "prompt_tokens")
    return {
        "input": max(prompt - cache_read - cache_write, 0),
        "cache_read": cache_read,
        "cache_write": cache_write,
        "output": _get(u, "completion_tokens"),
        "reasoning": _get(ctd, "reasoning_tokens"),  # part of output, shown separately
        "prompt_total": prompt,
    }


def cost_of(usage: dict, resp_model: str) -> dict:
    """Price one call with Langfuse's model definitions. cost is None if no definition matches."""
    return pricing.price_call(PRICE_MODEL or resp_model or MODEL, usage)


async def create(**params):
    """chat.completions.create through LiteLLM, also returning LiteLLM's own cost for the call."""
    raw = await llm.chat.completions.with_raw_response.create(extra_body=LITELLM_EXTRA, **params)
    header = raw.headers.get("x-litellm-response-cost")
    return raw.parse(), float(header) if header else None


# ---------------------------------------------------------------- tracing (optional)

LANGFUSE_ON = bool(os.getenv("LANGFUSE_PUBLIC_KEY"))
if LANGFUSE_ON:
    from langfuse import get_client, propagate_attributes

    langfuse = get_client()


@contextmanager
def trace_turn(session_id: str, stage: int, message: str):
    """One Langfuse trace per user turn, tagged with the stage so the dashboard can group by it."""
    if not LANGFUSE_ON:
        yield None
        return
    with langfuse.start_as_current_observation(as_type="span", name="support-turn", input=message) as span:
        with propagate_attributes(session_id=session_id, tags=[f"stage-{stage}"],
                                  metadata={"stage": str(stage)}, trace_name=f"support-chat/stage-{stage}"):
            yield span


@contextmanager
def trace_call(name: str, model: str, summary: dict):
    if not LANGFUSE_ON:
        yield None
        return
    with langfuse.start_as_current_observation(as_type="generation", name=name, model=model, input=summary) as gen:
        yield gen


def record_call(gen, resp, usage: dict, priced: dict, litellm_cost: float | None):
    if gen is None:
        return
    msg = resp.choices[0].message
    gen.update(
        model=resp.model,
        output={"content": msg.content,
                "tool_calls": [tc.function.model_dump() for tc in msg.tool_calls or []]},
        # Keys match the matched model definition, so Langfuse can also infer cost itself.
        usage_details=priced["usage_details"],
        cost_details={priced["keys"][b]: c for b, c in priced["cost"].items()} if priced["cost"] else None,
        metadata={"finish_reason": resp.choices[0].finish_reason, "reasoning_tokens": usage["reasoning"],
                  "price_definition": priced["matched"], "price_tier": priced["tier"],
                  "litellm_cost_usd": litellm_cost},
    )


def flush():
    if LANGFUSE_ON:
        langfuse.flush()
