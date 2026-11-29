"""Run the HTTP adapter against a deterministic HubSpot contract double."""
import json
from datetime import datetime

import httpx
from fastapi.testclient import TestClient
from test_relay import CLIENT, EXAMPLE, login, read_lead, submit

from app.relay import create_app
from app.relay_crm import HubSpot

PASSCODE = "long-test-passcode"


class HubSpotContract:
    def __init__(self):
        self.contacts = {}
        self.tasks = {}
        self.task_posts = 0
        self.next_task_outcome = None
        self.hide_tasks = False
        self.contact_updates = 0

    def __call__(self, request):
        assert request.url.host == "api.hubapi.com"
        assert request.headers["Authorization"] == "Bearer fake-token"
        data = json.loads(request.content)
        path = request.url.path
        contacts = "/crm/v3/objects/contacts"
        tasks = "/crm/v3/objects/tasks"
        if request.method == "PATCH" and path.startswith(contacts + "/"):
            properties = data["properties"]
            email = properties["email"]
            assert path == f"{contacts}/{email}"
            assert request.url.params["idProperty"] == "email"
            assert properties["hubspot_owner_id"] == "555"
            if email not in self.contacts:
                return httpx.Response(404)
            self.contact_updates += 1
            contact_id, _ = self.contacts[email]
            self.contacts[email] = (contact_id, properties)
            return httpx.Response(200, json={"id": contact_id})
        if request.method == "POST" and path == contacts:
            properties = data["properties"]
            assert properties["firstname"] == EXAMPLE["name"].split()[0]
            assert properties["hubspot_owner_id"] == "555"
            email = properties["email"]
            assert email not in self.contacts
            contact_id = str(100 + len(self.contacts))
            self.contacts[email] = (contact_id, properties)
            return httpx.Response(201, json={"id": contact_id})
        if request.method == "POST" and path == tasks:
            self.task_posts += 1
            properties = data["properties"]
            link, = data["associations"]
            assert link["types"] == [{"associationCategory": "HUBSPOT_DEFINED", "associationTypeId": 204}]
            contact_id = str(link["to"]["id"])
            assert contact_id in {contact[0] for contact in self.contacts.values()}
            assert properties["hubspot_owner_id"] == "555"
            assert properties["hs_task_status"] == "NOT_STARTED"
            assert properties["hs_task_type"] == "TODO"
            due = datetime.fromisoformat(properties["hs_timestamp"])
            assert due.weekday() < 5 and due.hour == 10 and due.tzinfo is not None
            outcome, self.next_task_outcome = self.next_task_outcome, None
            if outcome == "rejected":
                return httpx.Response(429)
            subject = properties["hs_task_subject"]
            assert subject not in self.tasks
            task_id = str(200 + len(self.tasks))
            self.tasks[subject] = (task_id, contact_id, properties)
            if outcome == "committed-timeout":
                raise httpx.ReadTimeout("Simulate timeout after HubSpot committed the task.")
            return httpx.Response(201, json={"id": task_id})
        if request.method == "POST" and path == tasks + "/search":
            filters = {item["propertyName"]: item["value"] for item in data["filterGroups"][0]["filters"]}
            task = self.tasks.get(filters["hs_task_subject"])
            results = [{"id": task[0]}] if task and task[1] == filters["associations.contact"] and not self.hide_tasks else []
            return httpx.Response(200, json={"results": results})
        raise AssertionError(f"Unexpected request: {request.method} {path}")


def client_for(db_path, contract):
    provider = HubSpot("fake-token", "555", "321", transport=httpx.MockTransport(contract))
    return TestClient(create_app(db_path, crm_provider=provider, staff_passcode=PASSCODE),
                      headers=CLIENT, base_url="http://127.0.0.1")


def test_hubspot_contract_preserves_distinct_enquiries_and_retries_only_failed_stage(tmp_path):
    contract = HubSpotContract()
    contract.next_task_outcome = "rejected"
    path = tmp_path / "crm.db"
    with client_for(path, contract) as client:
        assert client.get("/api/intake/config").json() == {"demo": False}
        first = submit(client, email="gary@example.com")
        assert first.status_code == 201
        login(client, password=PASSCODE)
        assert read_lead(client)["crm"]["state"] == "retry"
        assert read_lead(client)["crm"]["contact_id"] == "100"
    with client_for(path, contract) as client:
        login(client, password=PASSCODE)
        recovered = client.post("/api/leads/1/crm-sync").json()["crm"]
        assert recovered["state"] == "complete" and recovered["attempts"] == 2
        assert contract.contact_updates == 0
        assert submit(client, email="GARY@example.com", key="another-retry").json() == first.json()
        assert submit(client, email="gary@example.com", key="different-project",
                      details="This is another project for the same business.").status_code == 201
        second = read_lead(client)["crm"]
        assert second["state"] == "complete"
        assert recovered["contact_id"] == second["contact_id"]
        assert recovered["task_id"] != second["task_id"]
        assert len(contract.contacts) == 1 and len(contract.tasks) == 2 and contract.task_posts == 3
        assert contract.contact_updates == 1
        assert {task[2]["hs_task_body"].splitlines()[0] for task in contract.tasks.values()} == {
            "Relay enquiry RL-0001", "Relay enquiry RL-0002",
        }
        assert client.post("/api/leads/1/approve", json={"version": 1}).status_code == 409


def test_hubspot_contract_checks_timed_out_task_without_a_second_create(tmp_path):
    contract = HubSpotContract()
    contract.next_task_outcome = "committed-timeout"
    contract.hide_tasks = True
    with client_for(tmp_path / "uncertain.db", contract) as client:
        assert submit(client).status_code == 201
        login(client, password=PASSCODE)
        assert read_lead(client)["crm"]["state"] == "check"
        assert client.post("/api/leads/1/crm-sync").json()["crm"]["state"] == "check"
        contract.hide_tasks = False
        recovered = client.post("/api/leads/1/crm-sync").json()
        assert recovered["crm"]["state"] == "complete"
        assert recovered["crm"]["task_id"] == "200"
        assert "CRM task needs checking" in [event["kind"] for event in recovered["events"]]
        assert contract.task_posts == 1
