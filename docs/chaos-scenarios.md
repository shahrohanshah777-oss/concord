# Chaos scenarios

Each scenario injects one kind of failure and checks the state stored in every system afterwards.
Each will have one named test in `tests/chaos/`. None of them is implemented yet.

| # | What goes wrong | What must be true afterwards |
|---:|---|---|
| 1 | The same webhook is delivered 2, 5 and 50 times | Exactly one write per target |
| 2 | Events for one deal arrive in reverse order | Every system holds the newest version |
| 3 | A target answers 429 with `Retry-After` for 2 minutes | No requests in that window, then success; DLQ empty |
| 4 | A target answers 500 for 30% of calls | Every write succeeds in the end; DLQ holds only permanent errors |
| 5 | A target rejects a write with 422 | Straight to the DLQ without retries; replay works after the fix |
| 6 | A worker is killed (`kill -9`) in the middle of a job | The job is picked up again; nothing lost or duplicated |
| 7 | Postgres restarts during a run | The service recovers; nothing lost |
| 8 | WordPress is unreachable for 5 minutes | The breaker opens, then closes; the backlog drains |
| 9 | 20% of webhooks are never sent | Reconciliation repairs everything and reports each repair |
| 10 | Our own write triggers a webhook back to us | No further writes once things settle |
| 11 | Someone changes the price directly in WordPress | The CRM price is restored and a conflict is recorded |
| 12 | A valid webhook is sent again 10 minutes later | It is rejected |
| 13 | The Lists subscription expires without renewal | The gap is detected and repaired |
| 14 | Internal notes are edited during normal traffic | They never appear in a WordPress request or post |
| 15 | A target saves our write, but the response is lost | The retry creates no second record |
| 16 | An old DLQ entry is replayed after a newer change | The newer value survives |
| 17 | Someone edits the notes on a List item between our read and our write (412) | Both their edit and ours survive |
| 18 | People keep editing while reconciliation runs | No fresh edit is reverted |
| 19 | Two events for a brand-new deal are processed at once | One record per system |

## The less obvious ones

- **15** is the case idempotency keys exist for. Scenario 6 kills a worker, but doesn't say whether
  the target had already saved the write.
- **16** is how an operator can cause damage with a correct tool.
- **17** and **18** are races between Concord and a person, where the likely bug is silently losing
  the person's edit.
- **19** is the one moment when there is no mapping yet to prevent a duplicate.
