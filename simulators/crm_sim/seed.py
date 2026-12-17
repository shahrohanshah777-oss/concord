"""Creates a few deals in the running CRM simulator, so there is something to look at.

They go into the CRM and not straight into WordPress, because that is where deals come from: Concord
then creates the list items and the public pages itself.
"""

import os

import httpx

from simulators.crm_sim.app import DEALS

OWNER = "dana.reyes@example.com"
HOUSES = [
    ("lead", "418 Juniper Way", "Boulder", "CO", "80302", None),
    ("under_review", "77 Harbor St", "Portland", "ME", "04101", "685000"),
    ("listed", "12 Elm St", "Austin", "TX", "78701", "450000"),
    ("listed", "9 Orchard Ln", "Madison", "WI", "53703", "329500"),
    ("under_contract", "2040 Mesa Dr", "Tucson", "AZ", "85719", "398000"),
    ("sold", "31 Canal Rd", "Savannah", "GA", "31401", "512000"),
]


def main() -> None:
    headers = {"Authorization": f"Bearer {os.environ['CRM_API_TOKEN']}"}
    with httpx.Client(base_url="http://127.0.0.1:8000", headers=headers) as crm:
        for stage, street, city, state, postcode, price in HOUSES:
            deal = {
                "dealname": street,
                "dealstage": stage,
                "street": street,
                "city": city,
                "state": state,
                "zip": postcode,
                "amount": price,
                "owner_email": OWNER,
            }
            crm.post(DEALS, json={"properties": deal}).raise_for_status()
            print(f"created {street}, {city} ({stage})")


if __name__ == "__main__":
    main()
