"""Edits a few records in both simulators and loses the webhooks, to give reconciliation some work.

Runs inside the stack, through the same control API that the tests use.
"""

import httpx

SIMULATORS = {"CRM": "http://crm-sim:8000", "list": "http://lists-sim:8000"}
EDITS = 3


def main() -> None:
    with httpx.Client() as http:
        for name, url in SIMULATORS.items():
            faults = {"drop_webhooks_rate": 1, "seed": 4}
            http.post(f"{url}/_chaos", json=faults).raise_for_status()
            edits = http.post(f"{url}/_chaos/human-edits", json={"random": EDITS})
            http.delete(f"{url}/_chaos").raise_for_status()
            for edit in edits.raise_for_status().json():
                print(f"{name} {edit['id']}: {edit.get('properties') or edit.get('fields')}")


if __name__ == "__main__":
    main()
