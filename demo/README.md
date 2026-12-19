# Demo: where the tokens go

Code behind the numbers in the "Where the tokens go" session. A customer-support endpoint answers "where's my refund?"; the scripts measure what that request sends and costs, and how much each fix saves.

Model calls use the OpenAI chat-completions format, either through a LiteLLM proxy (any model the proxy serves) or straight to a provider with an OpenAI-compatible API. Prices come from Langfuse model definitions, the same prices Langfuse uses for its cost dashboards. Langfuse Cloud and self-hosted Langfuse both work.

The results in `results/` were produced on 18 Dec 2026 with Kimi K3, called directly through the Moonshot API (no proxy), and priced from a custom Langfuse definition with the prices below.

| File | What it is |
|---|---|
| `main.py` | The endpoint shown on the slide (`POST /support/chat`): full Redis history, the whole 32-tool MCP catalog, 8 RAG articles, the full CRM profile, an agent loop and retries |
| `staged.py` | The same request with fixes switched on one at a time (`POST /support/chat/staged?stage=N`) |
| `measure_layers.py` | Measures the input tokens each layer adds |
| `replay.py` | Replays 20 conversations through every stage and records tokens, cost, latency and a quality check |
| `pricing.py` | Looks up a model's prices (and pricing tiers) in Langfuse and prices one call |
| `add_model_price.py` | Adds a custom model price definition to Langfuse (needed for Kimi) |
| `common.py` | Shared code: LiteLLM client, Redis, fake tools, fake RAG, usage, tracing |
| `prompts/`, `tools/`, `fixtures/` | System prompt, the tool catalog, orders, CRM profile, help-centre articles, conversations |

Everything except the model is fake and deterministic. The tools read JSON fixtures, the "vector store" is keyword overlap over 8 markdown files, and Redis defaults to an in-process fakeredis.

## Stages

Stages are cumulative: stage 3 includes the fixes of stages 1 and 2.

| Stage | Change |
|---|---|
| 0 baseline | Same as `main.py` |
| 1 history | Keep the last 3 exchanges as plain text; drop earlier tool calls, tool results and reasoning |
| 2 tools | Send the 6 support tools instead of all 32 |
| 3 trim | 3 best-matching paragraphs instead of 8 full articles; tool results cut to the fields the bot uses; a 5-line profile instead of the CRM record |
| 4 cache | System prompt and tools form a stable prefix; profile and articles move into the user turn; cache breakpoints on the system prompt and the latest user message |
| 5 effort | `reasoning_effort` `low` instead of `high` |

## Setup

Requires [uv](https://docs.astral.sh/uv/). It installs Python 3.12 or later if you don't have it.

```bash
cd demo
uv sync                     # creates .venv from pyproject.toml and uv.lock
cp .env.example .env        # LiteLLM URL, key and model name; Langfuse keys
```

Every command below runs through `uv run --env-file .env`, which loads `.env` for that one command. Variables already exported in your shell take precedence over the file, so if you change `.env` and nothing changes, check `env | grep -E 'LANGFUSE|LITELLM|DEMO'` and unset the old values.

Without uv: `python -m venv .venv && source .venv/bin/activate && pip install -r requirements.txt`, then `set -a; source .env; set +a` and drop the `uv run --env-file .env` prefix from the commands.

To skip the proxy and call Moonshot (Kimi) directly, point `LITELLM_BASE_URL` at `https://api.moonshot.ai/v1`, use the Moonshot key, and set `LITELLM_DROP_PARAMS=0` (see `.env.example`). The cost cross-check column stays empty without LiteLLM.

Check that Langfuse has a price for your model:

```bash
uv run --env-file .env python pricing.py kimi-k3     # or whatever DEMO_MODEL is
```

If the proxy's model name is an alias such as `support-default`, Langfuse can't match it. Set `PRICE_MODEL` to the underlying model name (for example `claude-opus-5-5` or `gpt-5.5`), or add a custom model definition in Langfuse under Project Settings > Models.

Langfuse has no built-in prices for Kimi models, so the definition was added by hand with `add_model_price.py`, which creates it through the Langfuse SDK. Prices are in USD per 1M tokens. The values below are Kimi K3's, copied from [Moonshot's pricing page](https://platform.kimi.ai/docs/pricing/chat) on 18 Dec 2026: $3 uncached input, $15 output, $0.30 cache read, $3 cache write with the default 5-minute TTL and $6 with the 1-hour TTL. Prices change, so check the page before you run it:

```bash
uv run --env-file .env python add_model_price.py --model kimi-k3 \
  --input 3 --output 15 --cache-read 0.30 --cache-write 3 --cache-write-1h 6           # dry run
uv run --env-file .env python add_model_price.py --model kimi-k3 \
  --input 3 --output 15 --cache-read 0.30 --cache-write 3 --cache-write-1h 6 --yes     # create it
```

`uv run python fixtures/build_fixtures.py` regenerates the tool catalog, orders, profile and screenshot. The committed files are already its output, so you only need it if you change the generator.

## Reproduce the numbers

**1. Layer breakdown.** Makes about 12 minimal calls (`max_tokens=16`) and records the provider's own `prompt_tokens` for each layer, so the hidden template and tool-use text are included. Writes `results/layers.csv`.

```bash
uv run --env-file .env python measure_layers.py --yes
uv run --env-file .env python measure_layers.py --yes --image     # with a 1000x800 screenshot attached
```

**2. Stage comparison.** Writes `results/replay_<timestamp>_turns.csv` and `_summary.csv`.

```bash
uv run --env-file .env python replay.py                              # dry run: prints what it would do
uv run --env-file .env python replay.py --yes --stages 0 --limit 3   # small smoke test
uv run --env-file .env python replay.py --yes                        # 20 conversations x 6 stages
```

The full run is 31 user turns per stage, 186 in total, each with one or more model calls. Run the smoke test first and multiply its cost out before you start the full run. Model output varies between runs, so tokens, cost and the quality pass rate will differ a little each time. The fixtures and the request code don't change.

**3. Run the app by hand.**

```bash
uv run --env-file .env uvicorn main:app --reload
curl -s localhost:8000/support/chat -H 'content-type: application/json' \
  -d '{"session_id": "demo", "message": "where'"'"'s my refund?"}'
curl -s 'localhost:8000/support/chat/staged?stage=4' -H 'content-type: application/json' \
  -d '{"session_id": "demo", "message": "where'"'"'s my refund?"}'
```

`main.py` prints the usage block for every model call. The staged route returns usage, cost and latency in its response.

## How cost is calculated

For each call, `common.usage_of` turns the OpenAI-format usage into exclusive buckets, the way Langfuse counts them:

- uncached input = `prompt_tokens` − cached reads − cache writes
- cached reads = `prompt_tokens_details.cached_tokens`
- cache writes = `prompt_tokens_details.cache_write_tokens`, or LiteLLM's `cache_creation_input_tokens` for Anthropic models
- output = `completion_tokens`, which includes reasoning; `reasoning_tokens` is recorded separately

`pricing.py` then finds the Langfuse model definition the same way Langfuse does: by match pattern, with project definitions winning over organization ones, and organization over Langfuse defaults. It picks the pricing tier (long-context tiers, for example) from the call's usage and multiplies. If a definition has no separate cache price, cached tokens are priced as normal input.

As a cross-check, each call also records the cost LiteLLM reports in its `x-litellm-response-cost` header (`litellm_cost_usd` in the CSVs). The two should be close. If they differ a lot, look at the matched definition with `uv run --env-file .env python pricing.py <model>`.

## Tracing

With the Langfuse keys set, each user turn becomes one trace tagged `stage-N`, with one generation per model call. Each generation carries the exclusive usage, using the matched definition's usage keys, plus the cost. Filter or group by tag in the dashboard to compare the stages.

## Notes and limits

- Caching depends on the provider. Anthropic models need the `cache_control` breakpoints, which LiteLLM passes through. OpenAI and Gemini cache stable prefixes automatically above a minimum length; `prompt_cache_key` improves the hit rate on OpenAI models before GPT-5.6. Kimi caches automatically, in blocks of 256 tokens, and puts the tool schemas before the system prompt, so even stage 0 reads most of its input from cache. Some providers don't cache at all. If `cache_read` stays at 0 in stage 4, the provider isn't caching.
- Reasoning depends on the model. Kimi K3 always reasons, and `reasoning_effort` changes how much. On a model without reasoning, LiteLLM drops `reasoning_effort` (the requests send `drop_params`), and stage 5 changes nothing.
- There's no web search tool. The earlier Anthropic-only version included the provider's web search tool. It isn't portable across providers, so the baseline leaves it out.
- The quality check in `replay.py` passes a conversation when the final answer is valid JSON with the expected category and, where the conversation specifies them, the expected order ID, `needs_action` value and a call to the expected tool.
