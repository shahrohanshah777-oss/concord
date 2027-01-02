"""The two kinds of load, as Locust users. `tests/load/run.py` starts them; see its docstring.

- CrmEditor: a person changing a deal's asking price in the CRM simulator, once a second each.
  The simulator then sends its webhook, and Concord syncs the change to Lists and WordPress.
- CrmWebhooks: the CRM's webhook calls themselves, signed, sent straight to Concord's ingress,
  each a new event. Measures how fast the ingress verifies and stores them, nothing after.

Deal ids and secrets come from environment variables that run.py sets.
"""

# ruff: noqa: S311 - random load, not secrets

import json
import os
import random
import time

from locust import HttpUser, constant_throughput, task

from simulators.crm_sim.webhooks import APP_ID, PORTAL_ID, SUBSCRIPTION_IDS, sign

DEAL_IDS = [int(i) for i in os.environ.get("LOAD_CRM_IDS", "1").split(",")]


class Spread(HttpUser):
    """Users that start at a random moment of their first second.

    Started together, they would stay in step and send their requests in one burst a second, which
    measures the burst instead of the rate.
    """

    abstract = True
    wait_time = constant_throughput(1)

    def on_start(self) -> None:
        time.sleep(random.random())  # Locust patches it to let the other users run


class CrmEditor(Spread):
    @task
    def edit_price(self) -> None:
        edit = {"id": str(random.choice(DEAL_IDS)), "properties": {"amount": _price()}}
        self.client.post("/_chaos/human-edits", json={"edits": [edit]}, name="edit a price")


class CrmWebhooks(Spread):
    signed_url = os.environ.get("CRM_WEBHOOK_URL", "")
    secret = os.environ.get("CRM_WEBHOOK_SECRET", "")

    @task
    def deliver(self) -> None:
        event = {
            "eventId": random.randrange(1, 2**62),
            "subscriptionId": SUBSCRIPTION_IDS["deal.propertyChange"],
            "portalId": PORTAL_ID,
            "appId": APP_ID,
            "occurredAt": time.time_ns() // 1_000_000,
            "subscriptionType": "deal.propertyChange",
            "attemptNumber": 0,
            "objectId": random.choice(DEAL_IDS),
            "changeSource": "CRM_UI",
            "propertyName": "amount",
            "propertyValue": _price(),
        }
        body = json.dumps([event]).encode()
        timestamp = str(time.time_ns() // 1_000_000)
        headers = {
            "Content-Type": "application/json",
            "X-HubSpot-Request-Timestamp": timestamp,
            "X-HubSpot-Signature-v3": sign(self.secret, "POST", self.signed_url, body, timestamp),
        }
        self.client.post("/webhooks/crm", data=body, headers=headers, name="webhook")


def _price() -> str:
    return str(random.randrange(300, 900) * 1000)
