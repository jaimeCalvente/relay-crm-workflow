"""Public demo mode: per-visitor sandboxes, on-screen outbox and hosting safeguards."""
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.relay import SANDBOX_COOKIE, create_app

CLIENT = {"X-Relay-Request": "1"}
HOST = "https://relay-demo.example.test"
EXAMPLE = {
    "name": "Gary Hennessy",
    "company": "Hennessy Plumbing",
    "email": "gary@hennessyplumbing.test",
    "service": "automation",
    "budget": "1000-5000",
    "timeline": "soon",
    "details": "Please route our online inquiries to the correct project coordinator.",
}


def public_app(tmp_path, **options):
    return create_app(
        tmp_path / "template-root.db", staff_passcode="relay-demo", public_demo=True,
        allowed_hosts=["relay-demo.example.test"], sandbox_dir=tmp_path / "sandboxes",
        # A host that would be refused outside public mode: no SMTP connection is ever made.
        smtp_host="mail.example.test", **options,
    )


def visitor(app):
    client = TestClient(app, headers=CLIENT, base_url=HOST)
    assert client.get("/workspace").status_code == 200
    assert client.post("/api/login", json={"staff": "claire", "password": "relay-demo"}).status_code == 200
    return client


def leads(client):
    response = client.get("/api/leads")
    assert response.status_code == 200, response.text
    return response.json()["leads"]


def sandbox_files(tmp_path):
    return sorted((tmp_path / "sandboxes").glob("*.db"))


def test_each_visitor_gets_a_private_seeded_sandbox(tmp_path):
    app = public_app(tmp_path)
    first, second = visitor(app), visitor(app)
    assert first.cookies.get(SANDBOX_COOKIE) != second.cookies.get(SANDBOX_COOKIE)
    assert len(leads(first)) == len(leads(second)) == 5

    receipt = first.post("/api/intake", json=EXAMPLE, headers={"Idempotency-Key": "public-first"})
    assert receipt.status_code == 201
    assert len(leads(first)) == 6
    assert len(leads(second)) == 5

    # The CRM sync queued by the enquiry ran in the first visitor's sandbox only.
    created = next(lead for lead in leads(first) if lead["email"] == EXAMPLE["email"])
    assert first.get(f"/api/leads/{created['id']}").json()["crm"]["state"] == "complete"
    assert all(lead["email"] != EXAMPLE["email"] for lead in leads(second))
    assert len(sandbox_files(tmp_path)) == 2


def test_approved_reply_goes_to_outbox_without_smtp(tmp_path):
    client = visitor(public_app(tmp_path))
    assert client.get("/api/intake/config").json() == {"demo": True, "public_demo": True, "sandbox_hours": 2.0}
    lead = next(lead for lead in leads(client) if lead["owner"] and lead["due_on"])
    detail = client.get(f"/api/leads/{lead['id']}").json()
    approved = client.post(f"/api/leads/{lead['id']}/approve", json={"version": detail["version"]})
    assert approved.status_code == 200, approved.text
    result = approved.json()
    assert result["delivery_state"] == "accepted"
    assert result["status"] == "contacted"
    assert "never sends real email" in result["delivery"]["attempts"][-1]["detail"]
    assert result["events"][0]["kind"] == "Saved to outbox"


def test_start_over_and_invalid_cookies_issue_a_fresh_sandbox(tmp_path):
    client = visitor(public_app(tmp_path))
    client.post("/api/intake", json=EXAMPLE, headers={"Idempotency-Key": "before-reset"})
    assert len(leads(client)) == 6
    original = client.cookies.get(SANDBOX_COOKIE)

    assert client.post("/api/demo/reset").status_code == 200
    assert client.cookies.get(SANDBOX_COOKIE) != original
    assert len(leads(client)) == 5

    sandbox_id, expiry, _ = client.cookies.get(SANDBOX_COOKIE).split(".")
    client.cookies.set(SANDBOX_COOKIE, f"{sandbox_id}.{expiry}.forged", domain="relay-demo.example.test")
    response = client.get("/api/leads")
    assert response.status_code == 200
    assert SANDBOX_COOKIE in response.headers["set-cookie"]
    assert not response.headers["set-cookie"].startswith(f"{SANDBOX_COOKIE}={sandbox_id}.")


def test_sandbox_count_is_capped(tmp_path):
    app = public_app(tmp_path, max_sandboxes=2)
    for _ in range(4):
        leads(visitor(app))
    assert len(sandbox_files(tmp_path)) <= 2


def test_new_sandboxes_are_rate_limited_per_client(tmp_path):
    client = TestClient(public_app(tmp_path), headers=CLIENT, base_url=HOST)
    for _ in range(30):
        client.cookies.clear()
        assert client.get("/").status_code == 200
    client.cookies.clear()
    assert client.get("/").status_code == 429


def test_only_configured_hosts_are_served(tmp_path):
    app = public_app(tmp_path)
    assert TestClient(app, base_url=HOST).get("/health").json()["public_demo"] is True
    assert TestClient(app, base_url="http://127.0.0.1").get("/").status_code == 400


def test_public_mode_refuses_a_real_crm():
    class RealCRM:
        destination = "hubspot:123"
        owner_id = "1"

    with pytest.raises(RuntimeError, match="public demo mode"):
        create_app(":memory:", staff_passcode="x" * 20, crm_provider=RealCRM(), public_demo=True,
                   sandbox_dir=Path(__import__("tempfile").mkdtemp()))


def test_sign_out_revokes_a_copied_staff_cookie(tmp_path):
    app = create_app(tmp_path / "relay.db", staff_passcode="team-pass")
    client = TestClient(app, headers=CLIENT, base_url="http://127.0.0.1")
    assert client.post("/api/login", json={"staff": "claire", "password": "team-pass"}).status_code == 200
    copied = client.cookies.get("relay_staff")
    assert client.post("/api/logout").status_code == 200
    replay = TestClient(app, headers=CLIENT, base_url="http://127.0.0.1", cookies={"relay_staff": copied})
    assert replay.get("/api/leads").status_code == 401
