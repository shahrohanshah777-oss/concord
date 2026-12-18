<!-- Made on a fresh stack with `make seed`, `make drift` and `make reconcile dry=1`. Prices are in cents. -->

# Drift report 2

- Started: 2026-12-18 12:01:33 UTC
- Mode: dry run, nothing was changed
- Correlation id of the repairs: `b84927d8-63b1-4087-8da3-fbbdfd3de8a9`
- Records in use and checked again later: 0

| System | Records read | new deal | missing | mismatch | conflict | orphan |
|---|---:|---:|---:|---:|---:|---:|
| crm | 6 | 0 | 0 | 2 | 1 | 0 |
| lists | 6 | 0 | 0 | 2 | 1 | 0 |
| wordpress | 6 | 0 | 0 | 0 | 0 | 0 |

| System | Record | Deal | Kind | Problem | Differences | Repair |
|---|---|---|---|---|---|---|
| crm | 1797595237239 | e74e14e5-d91c-4d9e-9ef9-b2f59a785e65 | mismatch | a change made here never arrived | asking_price: 14000000, but null in Concord | copy to lists and wordpress |
| crm | 1797595237240 | 6297512b-2140-4761-b384-48ea58260809 | mismatch | a change made here never arrived | asking_price: 119900000, but 68500000 in Concord | copy to lists and wordpress |
| crm | 1797595237240 | 6297512b-2140-4761-b384-48ea58260809 | conflict | changed in a system that doesn't own it | dd_status: Failed, but NotStarted in Concord | restore the owner's value |
| lists | 1797595237 | 6297512b-2140-4761-b384-48ea58260809 | mismatch | a change made here never arrived | inspection_date: 2027-07-25, but null in Concord | update Concord's copy |
| lists | 1797595238 | 4d6b8d9e-2f1a-4c37-ae63-04140c96eb6e | conflict | changed in a system that doesn't own it | asking_price: 108000000, but 45000000 in Concord | restore the owner's value |
| lists | 1797595239 | df2ecae7-69a1-44bc-a19a-186a964b1529 | mismatch | a change made here never arrived | inspection_date: 2027-03-30, but null in Concord | update Concord's copy |
