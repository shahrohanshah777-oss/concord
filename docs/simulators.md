# The simulators

The CRM and Microsoft Lists are simulated, so the project runs for free and can fail on demand.
WordPress is real. Each simulator's README lists what it reproduces, with a link to the API
documentation behind it, and what we had to assume:

- [CRM simulator](../simulators/crm_sim/README.md), modelled on HubSpot
- [Microsoft Lists simulator](../simulators/lists_sim/README.md), modelled on Microsoft Graph

Both keep their data in memory, so a restart empties them. New records never get an id that was used
before the restart.

## Switching faults on

Everything under `/_chaos` exists for tests and isn't part of the real APIs. It needs no token, which
is one reason the ports are only published on `127.0.0.1`.

```sh
curl -X POST localhost:8081/_chaos -H 'Content-Type: application/json' \
  -d '{"duplicate_webhooks": 5, "error_rate": 0.3, "seed": 42}'
```

`make drift` uses these to edit a few records in both simulators and lose the webhooks, which gives
`make reconcile` something to find.

A `POST` replaces all settings, so anything left out is switched off. The same `seed` gives the same
random choices, as long as requests arrive in the same order.

| Setting | Effect |
|---|---|
| `duplicate_webhooks` | Send this many copies of each event |
| `drop_webhooks_rate` | Never send this share of events |
| `delay_webhooks_seconds` | Hold each event for a random time up to this |
| `reorder_window_seconds` | Collect events for this long, then shuffle them |
| `newest_first` | In that window, reverse the events instead of shuffling them |
| `throttle_seconds` | Answer 429 to everything for this long |
| `error_rate`, `error_status` | Fail this share of requests with 500, 502 or 503, before doing anything |
| `lose_response_rate` | Do the write, then answer 504 |
| `slow_rate`, `slow_seconds` | Delay this share of responses; longer than the client's timeout makes it a timeout |
| `stale_read_rate` | Answer this share of reads of one record with the record as it was before its last change, as a lagging read replica would |
| `reuse_event_id_rate` (CRM) | Give this share of events the same `eventId` as the previous event |
| `conflict_rate` (Lists) | Let someone else save the item just before a write that uses `If-Match` |

| Endpoint | Effect |
|---|---|
| `GET /_chaos` | Show the active faults and how many webhooks are pending, dropped or given up on |
| `DELETE /_chaos` | Switch all faults off |
| `POST /_chaos/human-edits` | Edit records as a person would, including fields the system doesn't own: `{"random": 10}` or exact `edits`. Returns the edits in order |
| `GET /_chaos/requests` | List the API requests received. `DELETE` empties the list |
| `POST /_chaos/reset` | Forget all records, faults and pending webhooks |
| `POST /_chaos/expire-subscriptions` (Lists) | Expire every subscription now |
| `POST /_chaos/expire-tokens` (Lists) | Expire every paging and delta token now |
