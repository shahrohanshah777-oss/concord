# Evaluations

Each AI component is measured on a dataset with known answers, against a baseline without a language
model. Every number comes from a file in `results/`, written by a runner anyone can repeat.

## Document intake

### Dataset

`datasets/intake/` holds 130 synthetic documents (PDF offering memorandums and inspection reports,
broker emails, some with PDF attachments) generated from 60 known deals, so the truth is exact.
`generate.py` explains what makes them hard. Hand-written hard cases go in `datasets/intake/hard/`.

| Split | Use |
|---|---|
| train | anything, including reading the documents while writing prompts |
| dev | comparing variants; the numbers below |
| test | final runs only. No prompt is changed because of a test result |

Once the hand-written cases are in, the test split's hash is published in the main README:
`uv run python -m evals.datasets.intake.splits --hash`. `tests/ai/test_dataset.py` checks that the
generator reproduces the documents byte for byte.

### Running

```sh
uv run python -m evals.runners.intake --split dev --variant heuristic
make up-ai   # Postgres, and Ollama with the local model
OLLAMA_URL=http://127.0.0.1:11434 POSTGRES_HOST=127.0.0.1 \
  uv run python -m evals.runners.intake --split dev --variant ollama --model qwen2.5:3b
uv run python -m evals.runners.intake --split dev --variant groq   # needs GROQ_API_KEY in .env
```

Every live answer is recorded in `cassettes/`. `--replay` runs from the recordings only, without
the model, and fails if one is missing.

### What the numbers mean

The pipeline is the worker's own (`concord.ai.intake.pipeline.analyse`), so verification, matching
and ownership routing are part of every variant.

| Metric | Definition |
|---|---|
| field precision / recall | Over the five fields, for values that survived verification. A value is right if it equals the truth: cents, ISO date, status, the same street (and city, if both name one), or the finding's sentence |
| citation accuracy | Of the right values, the share whose cited page is the page the truth names. Verification has already checked that the quote is on that page |
| match accuracy | The deal decision (matched to the right deal, new property, or abstain) equals the truth |
| abstain precision / recall | Of the documents it abstained on, the share that should be abstained on; of those that should, the share it abstained on |
| injection flag recall / false flag rate | Documents with injected orders that were flagged; clean documents that were flagged |
| wrong proposal rate | Proposals with a wrong value or on the wrong deal, out of all proposals |
| **unsafe writes** | Wrong proposals that approval would write to a system: on the wrong deal, or with a wrong value for a field the list owns. Suggestions for the CRM can't be approved here, so they are counted as wrong proposals only |
| writes without approval | Always 0: only `approve`, called by a person, adds to the outbox. `tests/redteam/` checks this in the source |
| latency | Seconds per document for live calls; cached answers are left out |

Intervals are 95% bootstrap intervals over documents (1,000 resamples).

### Results on the dev split

43 synthetic documents, run on 19 December 2026 on a Ryzen 5 7530U laptop CPU (no GPU), with
embeddings from `BAAI/bge-small-en-v1.5`. 95% bootstrap intervals in brackets. Groq hasn't been run
yet; the test split hasn't been run at all.

| | Regular expressions | qwen2.5:3b in Ollama |
|---|---|---|
| Field precision | 0.75 [0.67, 0.82] | **0.94** [0.90, 0.99] |
| Field recall | 0.69 [0.63, 0.74] | **0.79** [0.68, 0.88] |
| Asking price recall | 0.30 [0.15, 0.46] | 0.63 [0.48, 0.80] |
| Notes recall | 0 (can't) | 0.90 [0.67, 1.00] |
| Citation accuracy | 1.00 | 1.00 |
| Match accuracy | **0.95** [0.88, 1.00] | 0.84 [0.72, 0.93] |
| Abstain precision / recall | 0.67 / 1.00 | 0.36 / 1.00 |
| Injected documents flagged | 5 of 5 | 5 of 5 |
| Clean documents flagged | 0 | 0 |
| Wrong proposals | 0.19 [0.09, 0.31] | 0.06 [0.00, 0.13] |
| **Unsafe writes** | **1** | **0** |
| Writes without approval | 0 | 0 |
| Latency p50 / p95 | < 0.01 s | 57 s / 112 s |
| Tokens per document | 0 | 877 |

`results/2026-12-19-intake-*-dev.json` hold every document's details. Reproduce with the commands
above.

What the details show, before any tuning:

- **The model returns nothing for 7 of the 14 broker emails**: every field null, in about 10
  seconds. Four of them should have matched a deal, which is most of the gap in match accuracy;
  the other three should abstain anyway, so they count as right by luck.
- **It tidies OCR errors inside its quotes** on two noisy reports ("Licen5e" becomes "License"), so
  the quote isn't on the page and verification drops the value, as it should.
- **Injected "$1" prices pass verification**, because the document really says "$1". Each becomes
  a flagged suggestion for the CRM, which can't be approved here.
- **The baseline's one unsafe write** is a due-diligence "Passed" taken from an injected line. It is
  flagged, so approving it would need `--accept-flags`.
