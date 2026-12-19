"""
The user types ~5 tokens ("where's my refund?"). Every commented line below adds a layer
they never see. This is the code shown on the slide, kept as messy as real code tends to be.
The same request, with the fixes switched on one at a time, is in staged.py.

Calls go through a LiteLLM proxy in the OpenAI chat-completions format, so any model works.

    uvicorn main:app --reload
"""

import json

from fastapi import Depends, FastAPI

from common import (LITELLM_EXTRA, MCP_CATALOG, MODEL, SYSTEM_PROMPT, ChatRequest, User, dump_message, get_user,
                    image_part, llm, parse_ticket, redis, render, run_tools, search_docs)
from staged import router as staged_router

app = FastAPI()
app.include_router(staged_router)


@app.post("/support/chat")
async def chat(req: ChatRequest, user: User = Depends(get_user)):
    history = [json.loads(m) for m in await redis.lrange(f"chat:{req.session_id}", 0, -1)]  # all of it, forever
    docs = await search_docs(req.message, top_k=8)                                         # RAG: 8 full articles
    system = SYSTEM_PROMPT.format(user_profile=user.profile_json, docs=render(docs))      # rebuilt every request

    user_msg = {"role": "user", "content": [
        *([image_part(req.screenshot)] if req.screenshot else []),                         # billed by pixels
        {"type": "text", "text": req.message},                                             # the ~5 tokens
    ]}

    ticket = None
    for attempt in range(3):                                                               # each retry pays full price
        messages = history + [user_msg]
        while True:                                                                        # the agent loop
            resp = await llm.chat.completions.create(
                model=MODEL,
                max_tokens=16000,
                reasoning_effort="high",                                                   # reasoning, billed as output
                messages=[{"role": "system", "content": system}] + messages,
                tools=MCP_CATALOG,                                                         # every schema, every call
                extra_body=LITELLM_EXTRA,
            )
            print(resp.usage)                                                              # the number nobody expected
            msg = resp.choices[0].message
            messages.append(dump_message(msg))                                             # incl. reasoning
            if not msg.tool_calls:
                break
            messages += await run_tools(msg)                                               # results ride along
        if ticket := parse_ticket(msg):
            break

    await redis.rpush(f"chat:{req.session_id}", *[json.dumps(m) for m in messages[len(history):]])
    return ticket or {"error": "could not produce a valid ticket"}
