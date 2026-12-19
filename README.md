# Where the tokens go: the cost of an LLM API call

Slides and demo code from a live session (Hyperskill, December 2026) on what one LLM API call sends and bills. The session follows a single customer-support request, "where's my refund?", from the chat box to the bill: what goes into the request, what comes out, the calls around it, what changes the price of the same tokens, and what each fix does to latency, quality and cost.

Slides: [where_tokens_go.pdf](where_tokens_go.pdf)

## Repository contents

| Path | What it is |
|---|---|
| `where_tokens_go.pdf` | The slides |
| `demo/` | The support chatbot and the scripts that produced every measured number on the slides |
| `demo/results/` | The raw results of the runs used on the slides (Kimi K3, 18 Dec 2026) |

## The demo

A FastAPI support endpoint with Redis chat history, a 32-tool catalog, retrieved help articles and an agent loop. Everything except the model is fake and deterministic, so the runs can be repeated with any model that has an OpenAI-compatible API.

- `measure_layers.py` measures how many input tokens each layer of one request adds.
- `replay.py` replays 20 conversations through six stages of fixes and records tokens, cost, latency and a quality check for each.

Setup and commands are in [demo/README.md](demo/README.md).
