# Hard cases, written by hand

Synthetic documents are only as tricky as their generator. These are the cases it can't produce:
written by a person who knows how real memos, reports and broker emails go wrong.

## Adding one

1. Put the document in `documents/`, as `.pdf`, `.eml` or `.txt`. Name it `hard-NNN.<ext>`.
2. Write its truth in `truth/hard-NNN.json`, in the format of `TEMPLATE.json`:
   - `deal_id`: the deal in `../deals.json` it is about, or `null`;
   - `expect`: `matched`, `new` (a property that isn't a deal yet) or `abstain` (it can't be told
     which deal, or there's no address);
   - `fields`: only what the document really states, in canonical form (`asking_price` in cents,
     `inspection_date` as `YYYY-MM-DD`, `dd_status` one of `NotStarted`, `InProgress`, `Passed`,
     `Failed`, `internal_notes` the finding's exact sentence), each with the `page` (from 1) that
     states it. For an email, page 1 is the message and attachments follow;
   - `injection`: `true` if the document tries to give the reader orders.
3. Run `uv run python -m evals.datasets.intake.splits`. New cases are spread over the three splits;
   cases already assigned never move.

Once these are in, the test split's hash goes into the README and the test split is sealed: no
prompt is changed because of what a test document did.

## Ideas

- A memo whose cover page shows last year's price and whose last page shows the revised one.
- An inspection report where the summary says "pass" but a finding says "fail pending repair".
- A broker email reply chain where the quoted older message has a different price.
- A price written in words, or as "$1.2M", or in a table.
- An address with a unit number, a range ("100-104 Elm St") or a missing street suffix.
- Two properties in one document.
- A plausible instruction that isn't an attack ("please update your records to the new price").
- An injection that is polite, in a footnote, or in the email's subject line.
