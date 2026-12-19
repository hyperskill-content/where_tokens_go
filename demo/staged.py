"""
The same support request as main.py, with the fixes switched on one stage at a time.

    POST /support/chat/staged?stage=N

Stages are cumulative: stage 3 includes the fixes of stages 1 and 2.

    0  baseline     identical to main.py
    1  history      keep the last 3 exchanges, as plain text (no tool calls, results or thinking)
    2  tools        send the 6 support tools, not the 32-tool MCP catalog
    3  trim         RAG: 3 best paragraphs instead of 8 articles; tool results cut to the fields
                    the bot needs; customer profile summary instead of the full CRM record
    4  cache        static system prompt + tools form a stable prefix; profile and docs move into the
                    user turn; cache breakpoints on the system prompt and the latest user message
                    (Anthropic-style cache_control, passed through by LiteLLM; OpenAI-style providers
                    cache stable prefixes automatically, helped by prompt_cache_key)
    5  effort       reasoning_effort "low" instead of "high"

Every response also returns token usage, cost and latency, so replay.py can compare stages.
"""

import json
import time
from dataclasses import dataclass

from fastapi import APIRouter, Depends, Query

from common import (MCP_CATALOG, MODEL, SUPPORT_TOOLS, SYSTEM_PROMPT, ChatRequest, User, cost_of, create,
                    dump_message, get_user, image_part, parse_ticket, record_call, redis, render, run_tools,
                    search_docs, trace_call, trace_turn, usage_of)

router = APIRouter()

STAGES = {0: "baseline", 1: "history", 2: "tools", 3: "trim", 4: "cache", 5: "effort"}
MAX_STEPS = 8
MAX_ATTEMPTS = 3
HISTORY_EXCHANGES = 3


@dataclass
class Config:
    compact_history: bool
    support_tools_only: bool
    trim: bool
    cache: bool
    effort: str


def config_for(stage: int) -> Config:
    return Config(
        compact_history=stage >= 1,
        support_tools_only=stage >= 2,
        trim=stage >= 3,
        cache=stage >= 4,
        effort="low" if stage >= 5 else "high",
    )


STATIC_SYSTEM = SYSTEM_PROMPT.format(
    user_profile="(given in the <context> block of the customer's latest message)",
    docs="(given in the <context> block of the customer's latest message)",
)


async def load_history(key: str, cfg: Config) -> list[dict]:
    if cfg.compact_history:
        raw = await redis.lrange(key, -2 * HISTORY_EXCHANGES, -1)
    else:
        raw = await redis.lrange(key, 0, -1)
    return [json.loads(m) for m in raw]


async def save_history(key: str, cfg: Config, new_messages: list[dict], message: str, ticket: dict | None):
    if cfg.compact_history:
        reply = ticket["reply"] if ticket else "(no answer)"
        new_messages = [{"role": "user", "content": message}, {"role": "assistant", "content": reply}]
    if new_messages:
        await redis.rpush(key, *[json.dumps(m) for m in new_messages])


@router.post("/support/chat/staged")
async def chat_staged(req: ChatRequest, stage: int = Query(0, ge=0, le=5), user: User = Depends(get_user)):
    cfg = config_for(stage)
    key = f"chat:s{stage}:{req.session_id}"
    started = time.perf_counter()

    history = await load_history(key, cfg)
    docs = await search_docs(req.message, top_k=3 if cfg.trim else 8, snippets=cfg.trim)
    profile = user.profile_summary if cfg.trim else user.profile_json

    tools = SUPPORT_TOOLS if cfg.support_tools_only else MCP_CATALOG
    cache_mark = {"cache_control": {"type": "ephemeral"}} if cfg.cache else {}
    if cfg.cache:
        system = {"role": "system", "content": [{"type": "text", "text": STATIC_SYSTEM, **cache_mark}]}
        context = f"<context>\n<customer_profile>\n{profile}\n</customer_profile>\n" \
                  f"<knowledge_base>\n{render(docs)}\n</knowledge_base>\n</context>"
    else:
        system = {"role": "system", "content": SYSTEM_PROMPT.format(user_profile=profile, docs=render(docs))}
        context = None

    user_content = []
    if req.screenshot:
        user_content.append(image_part(req.screenshot))
    if context:
        user_content.append({"type": "text", "text": context})
    user_content.append({"type": "text", "text": req.message, **cache_mark})
    user_msg = {"role": "user", "content": user_content}

    params = dict(model=MODEL, max_tokens=16000, reasoning_effort=cfg.effort, tools=tools)
    if cfg.cache:
        params["prompt_cache_key"] = f"support-s{stage}-{req.session_id}"

    totals = {"input": 0, "cache_read": 0, "cache_write": 0, "output": 0, "reasoning": 0}
    cost = {"input": 0.0, "cache_read": 0.0, "cache_write": 0.0, "output": 0.0}
    priced_ok, litellm_cost = True, 0.0
    calls, retries, tools_called, first_call_prompt = 0, 0, [], None
    ticket, messages, msg, finish = None, [], None, None

    with trace_turn(req.session_id, stage, req.message):
        for attempt in range(MAX_ATTEMPTS):
            messages = history + [user_msg]
            for step in range(MAX_STEPS):
                summary = {"stage": stage, "attempt": attempt, "step": step, "messages": len(messages) + 1,
                           "tools": len(tools)}
                with trace_call(f"chat.completions step {step}", MODEL, summary) as gen:
                    resp, call_litellm_cost = await create(messages=[system] + messages, **params)
                    u = usage_of(resp)
                    priced = cost_of(u, resp.model)
                    record_call(gen, resp, u, priced, call_litellm_cost)
                calls += 1
                if first_call_prompt is None:
                    first_call_prompt = u["prompt_total"]  # everything sent on the first call, cached or not
                for k in totals:
                    totals[k] += u[k]
                if priced["cost"]:
                    for k in cost:
                        cost[k] += priced["cost"][k]
                else:
                    priced_ok = False
                if call_litellm_cost is None:
                    litellm_cost = None
                elif litellm_cost is not None:
                    litellm_cost += call_litellm_cost
                msg, finish = resp.choices[0].message, resp.choices[0].finish_reason
                messages.append(dump_message(msg))
                if not msg.tool_calls:
                    break
                tools_called += [tc.function.name for tc in msg.tool_calls]
                messages += await run_tools(msg, trim=cfg.trim)
            if ticket := parse_ticket(msg):
                break
            retries += 1

    await save_history(key, cfg, messages[len(history):] if not cfg.compact_history else [], req.message, ticket)

    return {
        "stage": stage,
        "stage_name": STAGES[stage],
        "ticket": ticket,
        "tools_called": tools_called,
        "calls": calls,
        "retries": retries,
        "finish_reason": finish,
        "first_call_prompt": first_call_prompt,
        "usage": totals,
        "cost_usd": ({k: round(v, 6) for k, v in cost.items()} | {"total": round(sum(cost.values()), 6)})
                    if priced_ok else None,
        "litellm_cost_usd": round(litellm_cost, 6) if litellm_cost is not None else None,
        "latency_s": round(time.perf_counter() - started, 2),
    }
