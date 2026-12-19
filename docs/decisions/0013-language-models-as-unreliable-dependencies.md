# 13. Treat language models like any other unreliable system

Status: accepted

## Context

The AI layer calls hosted and local language models. They fail the way the CRM or WordPress fail:
they time out, return 429 or 503, go down, and have quotas. They also fail in ways those systems
don't: an answer can be well-formed JSON that says something untrue. The project must stay free,
run on a laptop without a GPU, and test in CI without calling any model.

## Decision

- **A small provider interface of our own**, not a framework: `complete(request) -> response`.
  Groq is called through its OpenAI-style [chat completions API][groq-json] and Ollama through
  [`/api/chat`][ollama-json]. Both are given the answer's JSON schema and temperature 0.
- **Each provider gets a `Gateway`, the same one the sync targets use** ([ADR 8](0008-delivery-failures.md)):
  a rate limit and a circuit breaker kept in Postgres and shared by every process. For Groq the
  rate counts tokens, because its free tier runs out of tokens per minute before requests.
- **`LlmClient` tries the providers in order**: Groq, then local Ollama. Retryable errors are retried
  with backoff as long as the client's patience allows. Anything else (a permanent error, an answer
  that doesn't match the schema, a used-up daily budget) passes to the next provider. When none is
  left, it raises `LlmUnavailableError`, and the document waits in its queue. This is the "queue for
  later" step: nothing is dropped.
- **Budgets** cap each provider's requests and tokens per UTC day, below the free tier, in an
  `llm_usage` row. A document too large for the input budget is refused before anything is sent.
- **Answers are cached by a hash of the whole request**: provider, model, prompt file, schema and
  messages. Only answers that passed validation are cached.
- **Prompts are versioned files** in `src/concord/ai/prompts/`. The request hash covers the file's
  digest, not only its version number, so an edit can't reuse old answers.
- **Recordings instead of live calls in tests.** `RecordingProvider` stores each answer under
  `evals/cassettes/<prompt>/<hash>.json`; `RecordedProvider` replays them. A request without a
  recording raises `MissingRecordingError`, which isn't a provider failure, so there is no fallback
  that could hide it. A changed prompt fails CI until its answers are recorded again.
- **Tracing in Postgres, not Langfuse.** Every call writes a row to `llm_calls`: prompt id, provider,
  model, tokens, latency, cache hit, outcome and error, with the document and correlation id. The same
  numbers go to Prometheus. Langfuse's self-hosted version needs [ClickHouse, Redis and S3-compatible
  storage][langfuse], and asks for 2 CPUs and 8 GiB of memory for ClickHouse alone. On a laptop that already
  runs the stack and a 3B model, that didn't fit. A table answers the questions we have ("which prompt
  version, which model, how many tokens, how slow, did it validate") and can be exported later.
- **Embeddings with [FastEmbed][fastembed]** (`BAAI/bge-small-en-v1.5`, 384 dimensions, ONNX on the
  CPU) into pgvector, in the Postgres we already run.

## Consequences

- With `LLM_ENABLED=false` nothing calls a model and the sync core doesn't notice; its tests never
  import the AI layer.
- Groq's free-tier limits are not stated per plan on its [rate-limits page][groq-limits]. The
  defaults here assume 8,000 tokens per minute and 200,000 per day for `openai/gpt-oss-120b`, the
  numbers that page shows. They are settings, and the console's own limits page is the authority.
- Recordings must be refreshed when a prompt changes, with a live model (`evals/README.md`).
- The trace table grows with every call. It needs a retention job before real use.
- A local 3B model on a CPU takes about a minute per document. That is fine for a queue that a person
  reviews, and too slow for anything a user waits on.

[groq-json]: https://console.groq.com/docs/structured-outputs
[groq-limits]: https://console.groq.com/docs/rate-limits
[ollama-json]: https://ollama.com/blog/structured-outputs
[langfuse]: https://langfuse.com/self-hosting
[fastembed]: https://github.com/qdrant/fastembed
