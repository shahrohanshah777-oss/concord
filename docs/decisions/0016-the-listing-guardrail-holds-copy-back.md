# 16. The listing guardrail can hold copy back, and nothing else

Status: accepted

## Context

Marketing writes the public description of each listing in WordPress, which owns that field. Two
kinds of mistake there are expensive and can't be taken back once visitors have seen them:

- **A leak:** the copy repeats something only Concord, Lists or the CRM should know, such as the
  internal notes ("the seller will take $1.1M"), a due-diligence finding, the inspection date, or
  the deal owner's email.
- **Fair-housing wording:** US listings must not state or suggest who may live somewhere by race,
  color, religion, sex, disability, familial status or national origin (42 U.S.C. 3604(c)).

Only Concord holds both the copy and the private facts, so the check has to run in Concord. But
the copy lives in WordPress, and WordPress shows it to visitors the moment it is saved.

## Decision

- **Visitors see only checked copy.** The plugin keeps the description as marketing typed it, and,
  separately, the copy visitors see. Concord sends a verdict with every write to WordPress. A
  verdict names the text it is about by its SHA-256, so a verdict on older text can't let newer text
  through. When the verdict on the current text arrives, the shown copy becomes that text (pass or
  flag) or nothing (block). Until then visitors keep seeing the copy that was last let through.
- **Block hides the description, not the listing.** Whether a post is published follows the deal's
  stage, which the CRM owns. Unpublishing it would make WordPress disagree with the CRM, and the
  sync would fight the guardrail. The address, price and photos stay up; the text waits as a draft.
- **The rules run first, always, in the sync core.** When a deal's description or one of the
  private facts it is compared with changes, the worker checks it in the same transaction and
  queues the verdict. They are deterministic and need no model, so `LLM_ENABLED=false` changes
  nothing about them. A leak they find blocks; an explicit fair-housing exclusion blocks; softer
  wording, contact details and text addressed to the checker flag.
- **A language model reads what the rules let through**, if the AI worker runs (`make up-ai`).
  The check then waits for it, within a time budget: past the budget, or with every provider
  down, the rules' verdict is sent, marked unverified. Copy is never held back only because a model
  is unavailable, and never let through without the rules.
- **A model can only make a verdict stricter.** Its findings are added to the rules' findings and
  never replace them. A finding counts only if its quote is in the copy, word for word. Its leak
  findings block; its fair-housing findings only flag, because a model's reading alone shouldn't
  keep copy off the site. A property test checks that no model answer lowers a verdict.
- **No private value reaches WordPress through a verdict.** A verdict holds quotes from the copy,
  which WordPress has already, and explanations. Leak explanations are fixed sentences; a model's
  explanation of a fair-housing finding is replaced if the rules find a private value in it.
  Scenario 14's test, that internal notes never appear in any WordPress request, still covers every
  write.
- **The verdict is the AI layer's one write without a person.** The red-team test that kept every
  AI write behind `approve` now allows exactly this one, and a second test pins it down: it writes
  the deal as Concord already agreed it, locked from the database, plus the verdict, to WordPress
  only, with no approved values.

## Consequences

- Marketing sees every edit go through a short wait before it is public: milliseconds with the
  rules alone, the model's latency with it: 13 to 17 s with the local 3B model on a laptop CPU,
  within a 90 s budget. On the eval set's dev split its p95 was 29.6 s, and 54.5 s on train, whose
  first call loads the model; `gpt-oss-120b` on Groq took 0.67 s (evals/README.md).
- A verdict travels with a full write, because the plugin takes every synced field with each
  `PUT`. While a write of the deal to WordPress waits in the DLQ for a person, a verdict isn't sent
  on its own: it would carry the refused values again, and either fail or close the entry before
  anyone looked. It goes with the replay, and visitors keep the copy last let through meanwhile.
- The rules know phrases, not meaning: they miss leaks in other words, and the eval shows by how
  much. That is what the model is for, and why its findings are checked before they count.
- The fair-housing list is drafted from HUD's 1995 advertising guidance. It is an assistive check,
  not legal advice. Wording that is lawful in some cases, such as housing for older persons, is
  flagged for a person rather than blocked.
- The model sees the internal notes in order to spot paraphrases of them. With a hosted provider,
  that sends them to the provider; a deployment that can't allow that should use the local model.
- Text search on the site still matches the stored description, so a search could reveal that a
  listing has blocked copy, but not show it.
