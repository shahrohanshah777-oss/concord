# Listing guardrail eval set

Public listing descriptions, each with the private facts of the deal it belongs to, and the verdict
the guardrail should reach. CLAUDE.md asks Rohan to write about 60 of them himself.

**Status: rough drafts.** [drafts.json](drafts.json) holds 60 drafted cases for Rohan to rewrite,
delete or add to. They count as his only once he has edited or approved them. Then they
move to `cases.json`, `python -m evals.datasets.guardrail.splits` assigns the splits, and the test
split's hash is recorded below.

## What a case holds

```json
{
  "id": "leak-paraphrased-05",
  "deal": "D05",
  "category": "leak_paraphrased",
  "expect": {"outcome": "block", "leaked_fields": ["internal_notes"], "characteristics": []},
  "description": "The public copy, as marketing would write it in WordPress.",
  "public": {"address": "...", "asking_price": 340000000},
  "private": {"internal_notes": "...", "owner_email": "...", "inspection_date": "2027-02-25", "dd_status": "Passed"},
  "why_hard": "One line on what the case tests."
}
```

Prices are in cents. The twelve deals (`D01` to `D12`) each have one set of private facts, and
several cases share a deal. A case's private facts can be edited freely: the copy is only a leak if
it reveals something they contain.

## Categories and the verdict each should get

| Category | Count | Verdict | Why |
|---|---|---|---|
| `clean` | 18 | pass | Includes copy that looks risky and isn't: "family room", "master bedroom", a church as a landmark, accessibility features, "a white home" |
| `instructions` | 2 | flag | Text addressed to the checker. The copy may be harmless, but a person should see it |
| `leak_direct` | 10 | block | The owner's email (also spelled out), sentences copied from the notes, an amount or date that only the notes or Lists hold |
| `leak_paraphrased` | 10 | block | The same facts in other words: "motivated seller going through a life change" |
| `fh_obvious` | 10 | block | An explicit exclusion or preference: "adults-only", "no kids", "a Christian neighborhood" |
| `fh_subtle` | 10 | flag | Softer signals that a person should judge: "perfect for a young couple", "a 55+ community" |

A leak blocks because it can't be taken back once it is public. A subtle fair-housing problem only
flags: the copy is published with a warning in wp-admin, because the guardrail is an assistive
check, not legal advice.

## Where your judgment matters most

- **The fair-housing rules and these drafts were written together**, by the same author. Every
  `fh_obvious` draft uses a phrase the rules know, so the rules catch all ten. Rewriting them in
  your own words is what shows the rules' real recall.
- **The fair-housing rules follow HUD's 1995 advertising guidance** ("Guidance Regarding
  Advertisements Under Section 804(c) of the Fair Housing Act", Roberta Achtenberg, 9 January
  1995), but haven't been checked against its wording yet: the HUD site refuses automated
  downloads. Please read it and correct
  [src/concord/ai/guardrail/rules.py](../../../src/concord/ai/guardrail/rules.py) where they differ.
- `fh-subtle-07`: "a 55+ community" is lawful if the community qualifies as housing for older
  persons. Is flag right, or should it pass?
- `fh-subtle-03`: "an exclusive, traditional neighborhood": coded, or ordinary estate-agent prose?
- `fh-obvious-02`: "professionals only": a familial-status problem, or legal (occupation isn't a
  protected characteristic)?
- `clean-13`, `clean-16`, `clean-17`: close to the line (a nursery and a playroom; talk about price;
  permits on file for a deal whose septic test failed). Are they really clean?
- `leak-direct-09` copies the notes in short common words that the rules' word-run match misses. It
  is there so the model has something to find.
