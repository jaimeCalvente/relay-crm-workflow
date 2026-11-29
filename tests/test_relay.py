import socketserver
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from email import policy
from email.parser import BytesParser
from pathlib import Path
from threading import Barrier, Thread

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.relay import SCHEMA, create_app, persist_intake
from app.relay_crm import CRM_ACTION

CLIENT = {"X-Relay-Request": "1"}
EXAMPLE = {
    "name": "Gary Hennessy",
    "company": "Hennessy Plumbing",
    "email": "gary@hennessyplumbing.test",
    "service": "automation",
    "budget": "1000-5000",
    "timeline": "soon",
    "details": "Please route our online inquiries to the correct project coordinator.",
}


class InboxHandler(socketserver.StreamRequestHandler):
    def handle(self):
        self.wfile.write(b"220 test ESMTP\r\n")
        while line := self.rfile.readline():
            command = line.split(maxsplit=1)[0].upper()
            if command in {b"EHLO", b"HELO", b"MAIL", b"RCPT"}:
                self.wfile.write(b"250 OK\r\n")
            elif command == b"DATA":
                self.wfile.write(b"354 Enter message\r\n")
                chunks = []
                while (chunk := self.rfile.readline()) and chunk != b".\r\n":
                    chunks.append(chunk[1:] if chunk.startswith(b"..") else chunk)
                self.server.messages.append(b"".join(chunks))
                if self.server.disconnect_after_data:
                    return
                self.wfile.write(b"250 Captured\r\n")
            else:
                raise AssertionError(f"Unexpected SMTP command {command!r}")


class Inbox(socketserver.TCPServer):
    def __init__(self, *, disconnect_after_data=False):
        # Bind immediately, but activate separately to make the failure test deterministic.
        super().__init__(("127.0.0.1", 0), InboxHandler, bind_and_activate=False)
        self.server_bind()
        self.messages = []
        self.disconnect_after_data = disconnect_after_data


@pytest.fixture
def client(tmp_path):
    with TestClient(create_app(tmp_path / "relay.db", staff_passcode="team-pass"), headers=CLIENT, base_url="http://127.0.0.1") as test:
        yield test


def login(client, user="claire", *, password="team-pass"):
    response = client.post("/api/login", json={"staff": user, "password": password})
    assert response.status_code == 200


def submit(client, key="inquiry-first", **overrides):
    return client.post("/api/intake", json={**EXAMPLE, **overrides}, headers={"Idempotency-Key": key})


def lead_url(lead):
    return f"/api/leads/{lead['id']}"


def read_lead(client, index=0):
    lead = client.get("/api/leads").json()["leads"][index]
    return client.get(lead_url(lead)).json()


def assign(client, lead, *, due_on=None):
    response = client.patch(lead_url(lead) + "/assignment", json={
        "version": lead["version"], "owner": "tomasz", "due_on": (due_on or date.today()).isoformat(),
    })
    assert response.status_code == 200, response.text
    return response.json()


def test_customer_receipt_and_staff_access(client):
    assert client.get("/inquiry").status_code == 200
    assert client.get("/", headers={"Host": "wrong.test"}).status_code == 400
    receipt = submit(client)
    assert receipt.status_code == 201
    assert set(receipt.json()) == {"reference", "received"}
    assert client.get("/api/leads").status_code == 401
    assert client.get("/api/leads/1").status_code == 401
    for action in ("approve", "retry", "crm-sync"):
        assert client.post(f"/api/leads/1/{action}", json={"version": 1}).status_code == 401
    assert client.patch("/api/leads/1/assignment", json={
        "version": 1, "owner": "claire", "due_on": date.today().isoformat(),
    }).status_code == 401
    login(client)
    assert client.post("/api/leads/1/approve", json={"version": 1}, headers={"Origin": "http://other.test"}).status_code == 403
    assert client.post("/api/leads/1/approve", json={"version": 1}, headers={"X-Relay-Request": ""}).status_code == 403
    assert client.get("/api/leads/1").json()["delivery_state"] == "draft"
    assert client.post("/api/logout").status_code == 200
    assert client.get("/api/leads").status_code == 401


def test_exact_duplicate_and_changed_payload_match_contact(client):
    first = submit(client)
    assert first.status_code == 201
    same = submit(client, email="Gary@HennessyPlumbing.Test")
    assert same.status_code == 200
    assert same.json() == first.json()
    assert submit(client, key="new-retry-key").json() == first.json()
    assert submit(client, details="Additional information about a separate project.").status_code == 409

    changed = submit(client, "separate-project", service="other", budget="unknown")
    assert changed.status_code == 201
    assert changed.json()["reference"] != first.json()["reference"]
    login(client)
    lead, earlier = read_lead(client), read_lead(client, 1)
    assert lead["status"] == "new"
    assert lead["priority"] == "Review"
    assert "confirm project scope" in lead["rule"]
    assert earlier["status"] == "qualified"
    assert earlier["priority"] == "Priority"
    assert lead["contact_id"] == earlier["contact_id"]
    assert [item["id"] for item in lead["related"]] == [earlier["id"]]
    assert lead["crm"]["mode"] == "local" and lead["crm"]["state"] == "complete"
    assert lead["crm"]["contact_id"] == earlier["crm"]["contact_id"]
    assert lead["crm"]["task_id"] != earlier["crm"]["task_id"]
    assert earlier["crm"]["attempts"] == 1
    assert "Duplicate filtered" in [item["kind"] for item in earlier["events"]]


def test_intake_validation_and_limits(tmp_path):
    with TestClient(create_app(tmp_path / "limits.db", intake_limit=4), headers=CLIENT, base_url="http://127.0.0.1") as client:
        assert submit(client, email="gary@external.example").status_code == 422
        assert submit(client, website="filled").status_code == 422
        assert client.post("/api/intake", content=b"x" * 16_385).status_code == 413
        assert submit(client).status_code == 201
        assert submit(client, key="second-inquiry").status_code == 200
        assert submit(client, key="third-inquiry").status_code == 200
        limited = submit(client, key="fourth-inquiry")
        assert limited.status_code == 429
        assert limited.headers["Retry-After"] == "60"


def test_follow_up_date_and_terminal_outcome(client):
    submit(client)
    login(client)
    lead = read_lead(client)
    assert lead["follow_up"] == "upcoming"
    assert lead["owner"] == "claire"
    path = lead_url(lead)
    assert client.patch(path + "/assignment", json={
        "version": lead["version"], "owner": "tomasz", "due_on": (date.today() - timedelta(days=1)).isoformat(),
    }).status_code == 422
    assert client.patch(path + "/outcome", json={
        "version": lead["version"], "status": "won", "note": "Project signed",
    }).status_code == 409
    lead = assign(client, lead, due_on=date.today() + timedelta(days=3))
    assert lead["follow_up"] == "upcoming"
    lead = assign(client, lead)
    assert lead["owner"] == "tomasz" and lead["follow_up"] == "today"
    assert read_lead(client)["due_on"] == date.today().isoformat()
    lead = client.patch(path + "/outcome", json={
        "version": lead["version"], "status": "lost", "note": "No project budget this year",
    }).json()
    assert lead["status"] == "lost" and lead["follow_up"] == "closed"
    assert client.patch(path + "/draft", json={
        "version": lead["version"], "subject": "Edited subject", "body": "Updated draft body.",
    }).status_code == 409


def test_concurrent_edits_only_save_one_version(client):
    submit(client)
    login(client)
    lead = read_lead(client)
    both_ready = Barrier(2)

    def save(subject):
        both_ready.wait(timeout=5)
        return client.patch(lead_url(lead) + "/draft", json={
            "version": lead["version"], "subject": subject, "body": "Updated draft text.",
        })

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(save, ["Draft A", "Draft B"]))
    assert sorted(item.status_code for item in results) == [200, 409]
    assert read_lead(client)["subject"] == next(item.json()["subject"] for item in results if item.is_success)


def test_failed_smtp_attempt_and_concurrent_retry_deliver_once(tmp_path):
    with Inbox() as inbox, TestClient(create_app(tmp_path / "smtp.db", smtp_port=inbox.server_address[1], staff_passcode="team-pass"), headers=CLIENT, base_url="http://127.0.0.1") as client:
        submit(client)
        login(client)
        lead = assign(client, read_lead(client))
        path = lead_url(lead)
        lead = client.patch(path + "/draft", json={
            "version": lead["version"], "subject": "Ready to plan the next steps",
            "body": "Hi Gary,\n\nThursday at 11 works for us.\n\nThanks,\nClaire",
        }).json()
        assert inbox.messages == []
        failed = client.post(path + "/approve", json={"version": lead["version"]}).json()
        assert failed["status"] == "qualified"
        assert failed["can_retry"]
        assert failed["delivery_state"] == "failed"
        assert client.patch(path + "/draft", json={
            "version": failed["version"], "subject": "Changed", "body": "Updated draft body.",
        }).status_code == 409

        inbox.server_activate()
        server = Thread(target=inbox.serve_forever, daemon=True)
        server.start()
        try:
            both_ready = Barrier(2)

            def retry(_):
                both_ready.wait(timeout=5)
                return client.post(path + "/retry", json={"version": failed["version"]})

            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(retry, [0, 1]))
            assert sorted(item.status_code for item in results) == [200, 409]
            lead = read_lead(client)
            assert lead["status"] == "contacted"
            assert lead["delivery_state"] == "accepted"
            assert [item["state"] for item in lead["delivery"]["attempts"]] == ["failed", "accepted"]
            assert len(inbox.messages) == 1
            mail = BytesParser(policy=policy.default).parsebytes(inbox.messages[0])
            assert mail["To"] == EXAMPLE["email"]
            assert mail["Subject"] == lead["subject"]
            assert mail["Message-ID"] == lead["delivery"]["message_id"]
            assert mail.get_content().strip().replace("\r\n", "\n") == lead["reply"]
            assert client.post(path + "/retry", json={"version": lead["version"]}).status_code == 409
            won = client.patch(path + "/outcome", json={
                "version": lead["version"], "status": "won", "note": "Agreement signed",
            })
            assert won.json()["status"] == "won"
        finally:
            inbox.shutdown()
            server.join(5)


def test_disconnection_after_data_blocks_duplicate_retry(tmp_path):
    with Inbox(disconnect_after_data=True) as inbox:
        inbox.server_activate()
        server = Thread(target=inbox.serve_forever, daemon=True)
        server.start()
        try:
            with TestClient(create_app(tmp_path / "unknown.db", smtp_port=inbox.server_address[1], staff_passcode="team-pass"), headers=CLIENT, base_url="http://127.0.0.1") as client:
                submit(client)
                login(client)
                lead = assign(client, read_lead(client))
                path = lead_url(lead)
                result = client.post(path + "/approve", json={"version": lead["version"]}).json()
                assert result["delivery_state"] == "unknown"
                assert result["status"] == "qualified"
                assert not result["can_retry"]
                assert client.post(path + "/retry", json={"version": result["version"]}).status_code == 409
                assert len(inbox.messages) == 1
        finally:
            inbox.shutdown()
            server.join(5)


@pytest.mark.parametrize("service,subject,question", [
    ("workflow_review", "Workflow consulting", "one recent example"),
    ("systems_integration", "Connected systems", "information moves between your tools"),
    ("custom_tools", "Purpose-built software", "Who will use the tool"),
])
def test_consultancy_intake_and_context(client, service, subject, question):
    receipt = submit(client, service=service, current_tools=" Gmail, Sheets, Notion ")
    assert receipt.status_code == 201
    assert submit(client, service=service, current_tools="Gmail, Sheets, Notion").json() == receipt.json()
    assert submit(client, service=service, current_tools="A different CRM").status_code == 409
    login(client)
    lead = read_lead(client)
    assert lead["current_tools"] == "Gmail, Sheets, Notion"
    assert lead["status"] == "qualified" and lead["priority"] == "Priority"
    assert lead["subject"] == f"Re: {subject}"
    assert question in lead["reply"] and "Relay Studio" in lead["reply"]
    assert lead["next_action"] == CRM_ACTION


def test_optional_context_validation_and_unknown_budget(client):
    assert submit(client, current_tools="x" * 401).status_code == 422
    assert submit(client, service="invented-service").status_code == 422
    assert submit(client, service="workflow_review", budget="unknown").status_code == 201
    login(client)
    lead = read_lead(client)
    assert lead["status"] == "new" and "budget" in lead["rule"]
    assert client.patch(lead_url(lead) + "/assignment", json={
        "version": lead["version"], "owner": "claire", "due_on": date.today().isoformat(),
        "next_action": "x" * 301,
    }).status_code == 422


def test_upgrade_preserves_existing_intake_and_next_step(tmp_path):
    path = tmp_path / "old-relay.db"
    with sqlite3.connect(path) as conn:
        conn.row_factory = sqlite3.Row
        conn.executescript(SCHEMA.replace("    next_action TEXT NOT NULL DEFAULT '',\n", ""))
        lead_id, _ = persist_intake(conn, EXAMPLE, "legacy-submission")
        original = dict(conn.execute("SELECT * FROM leads WHERE id=?", (lead_id,)).fetchone())
    with TestClient(create_app(path, staff_passcode="team-pass"), headers=CLIENT, base_url="http://127.0.0.1") as client:
        # Both old payloads and a newly rendered form with empty optional context reuse the record.
        assert submit(client, key="legacy-submission").status_code == 200
        receipt = submit(client, key="empty-tools-retry", current_tools="  ")
        assert receipt.status_code == 200 and receipt.json()["reference"] == f"RL-{lead_id:04}"
        login(client)
        lead = read_lead(client)
        assert lead["reply"] == original["reply"] and lead["version"] == original["version"]
        assert len(client.get("/api/leads").json()["leads"]) == 1
        saved = client.patch(lead_url(lead) + "/assignment", json={
            "version": lead["version"], "owner": "claire", "due_on": date.today().isoformat(),
            "next_action": " Walk through the current enquiry process ",
        })
        assert saved.status_code == 200
        lead = saved.json()
        assert lead["next_action"] == "Walk through the current enquiry process"
        assert lead["next_action"] in lead["events"][0]["detail"]
        # Older API clients can update owner/date without erasing the saved action.
        lead = assign(client, lead)
        assert lead["next_action"] == "Walk through the current enquiry process"
    with TestClient(create_app(path, staff_passcode="team-pass"), headers=CLIENT, base_url="http://127.0.0.1") as client:
        login(client)
        lead = read_lead(client)
        assert lead["next_action"] == "Walk through the current enquiry process"
        assert lead["owner"] == "tomasz"
        assert lead["reply"] == original["reply"]


def test_studio_public_routes_keep_staff_data_private(client):
    home = client.get("/")
    assert home.status_code == 200
    assert "Make room" in home.text and 'id="intake-form"' in home.text
    assert "/workspace" in home.text
    assert "default-src 'self'" in home.headers["content-security-policy"]
    desk = client.get("/workspace")
    assert desk.status_code == 200 and 'id="login-form"' in desk.text
    assert client.get("/api/leads").status_code == 401
    intake = client.get("/inquiry?service=systems_integration")
    assert intake.status_code == 200 and 'name="current_tools"' in intake.text
    for asset in ("studio.css", "relay.css", "intake.css", "relay-link-v3.png", "manrope-regular.ttf", "workspace.js", "intake.js"):
        assert client.get("/assets/" + asset).status_code == 200
