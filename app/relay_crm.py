"""HubSpot contract and a persistent, offline demonstration adapter."""
import os
import re
from datetime import UTC, datetime, timedelta
from html import escape
from urllib.parse import quote
from uuid import uuid4
from zoneinfo import ZoneInfo

import httpx

SCHEMA = """
CREATE TABLE IF NOT EXISTS crm_jobs (
    lead_id INTEGER PRIMARY KEY REFERENCES leads(id),
    destination TEXT NOT NULL,
    marker TEXT NOT NULL UNIQUE,
    owner_id TEXT NOT NULL,
    due_at TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('pending','contact','task','retry','check','complete')),
    contact_id TEXT,
    task_id TEXT,
    updated_at REAL NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    detail TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS demo_crm_contacts (
    id INTEGER PRIMARY KEY,
    email TEXT UNIQUE NOT NULL,
    name TEXT NOT NULL,
    company TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS demo_crm_tasks (
    id INTEGER PRIMARY KEY,
    marker TEXT UNIQUE NOT NULL,
    contact_id INTEGER NOT NULL REFERENCES demo_crm_contacts(id),
    owner_id TEXT NOT NULL,
    due_at TEXT NOT NULL,
    body TEXT NOT NULL
);
"""
DEFAULT_OWNER = "claire"
CRM_ACTION = "Review enquiry and contact the prospect"
CRM_STALE_SECONDS = 180


class ProviderError(Exception):
    def __init__(self, message, *, uncertain=False):
        super().__init__(message)
        self.uncertain = uncertain


def task_content(marker, lead, payload):
    lines = [
        f"Relay enquiry RL-{lead['id']:04}",
        f"Service: {payload['service']} · Budget: {payload['budget']} · Timeline: {payload['timeline']}",
        f"Current tools: {payload.get('current_tools') or 'Not supplied'}",
        "",
        payload["details"],
    ]
    return f"Relay follow-up [{marker}]", "\n".join(lines)


class HubSpot:
    def __init__(self, token, owner_id, portal_id, *, transport=None):
        if not token or not re.fullmatch(r"[0-9]+", owner_id) or not re.fullmatch(r"[0-9]+", portal_id):
            raise RuntimeError("HubSpot mode requires a private app token, numeric owner ID and portal ID.")
        self.owner_id = owner_id
        self.destination = f"hubspot:{portal_id}"
        self.client = httpx.Client(
            base_url="https://api.hubapi.com",
            headers={"Authorization": f"Bearer {token}"},
            timeout=5,
            transport=transport,
            trust_env=False,
        )

    def request(self, method, path, body, *, allow=()):
        try:
            response = self.client.request(method, path, json=body)
        except httpx.RequestError:
            raise ProviderError("HubSpot did not return a usable response.", uncertain=True) from None
        if not response.is_success and response.status_code not in allow:
            code = response.status_code
            rejected = code in {400, 401, 403, 404, 405, 413, 415, 422, 429}
            raise ProviderError(f"HubSpot returned HTTP {code}.", uncertain=not rejected)
        if response.status_code in allow:
            return response.status_code, {}
        try:
            result = response.json()
        except ValueError:
            raise ProviderError("HubSpot returned an unreadable response.", uncertain=True) from None
        if not isinstance(result, dict):
            raise ProviderError("HubSpot returned an unexpected response.", uncertain=True)
        return response.status_code, result

    @staticmethod
    def record_id(result):
        identifier = str(result.get("id", ""))
        if not re.fullmatch(r"[0-9]+", identifier):
            raise ProviderError("HubSpot did not return a record ID.", uncertain=True)
        return identifier

    def upsert_contact(self, payload, owner_id):
        names = payload["name"].split(maxsplit=1)
        email = payload["email"]
        properties = {"email": email, "firstname": names[0], "lastname": names[1] if len(names) > 1 else "",
                      "company": payload["company"], "hubspot_owner_id": owner_id}
        # Email is unique in HubSpot. Patch an existing record or create it; if a
        # simultaneous create wins, patch the record that won.
        address = f"/crm/v3/objects/contacts/{quote(email, safe='')}?idProperty=email"
        status, result = self.request("PATCH", address, {"properties": properties}, allow=(404,))
        if status == 404:
            status, result = self.request("POST", "/crm/v3/objects/contacts", {"properties": properties}, allow=(409,))
            if status == 409:
                _, result = self.request("PATCH", address, {"properties": properties})
        return self.record_id(result)

    def create_task(self, job, subject, body):
        _, result = self.request("POST", "/crm/v3/objects/tasks", {
            "properties": {
                "hs_timestamp": job["due_at"], "hubspot_owner_id": job["owner_id"],
                "hs_task_subject": subject, "hs_task_body": escape(body, quote=False),
                "hs_task_status": "NOT_STARTED", "hs_task_type": "TODO",
            },
            "associations": [{"to": {"id": int(job["contact_id"])}, "types": [
                {"associationCategory": "HUBSPOT_DEFINED", "associationTypeId": 204}
            ]}],
        })
        return self.record_id(result)

    def find_task(self, job, subject):
        _, result = self.request("POST", "/crm/v3/objects/tasks/search", {
            "filterGroups": [{"filters": [
                {"propertyName": "hs_task_subject", "operator": "EQ", "value": subject},
                {"propertyName": "associations.contact", "operator": "EQ", "value": job["contact_id"]},
            ]}],
            "limit": 2,
        })
        matches = result.get("results")
        if not isinstance(matches, list) or len(matches) > 1:
            raise ProviderError("HubSpot task lookup requires manual review.", uncertain=True)
        return self.record_id(matches[0]) if matches else None


class LocalCRM:
    destination = "local"
    owner_id = "local-claire"

    def __init__(self, db):
        self.db = db

    def upsert_contact(self, payload, owner_id):
        with self.db(write=True) as conn:
            row = conn.execute(
                """INSERT INTO demo_crm_contacts(email,name,company) VALUES (?,?,?)
                ON CONFLICT(email) DO UPDATE SET name=excluded.name,company=excluded.company RETURNING id""",
                (payload["email"], payload["name"], payload["company"]),
            ).fetchone()
            return str(row["id"])

    def create_task(self, job, subject, body):
        with self.db(write=True) as conn:
            row = conn.execute(
                """INSERT INTO demo_crm_tasks(marker,contact_id,owner_id,due_at,body) VALUES (?,?,?,?,?)
                ON CONFLICT(marker) DO NOTHING RETURNING id""",
                (job["marker"], job["contact_id"], job["owner_id"], job["due_at"], body),
            ).fetchone()
        return str(row["id"]) if row else self.find_task(job, subject)

    def find_task(self, job, subject):
        with self.db() as conn:
            row = conn.execute(
                "SELECT id FROM demo_crm_tasks WHERE marker=? AND contact_id=?",
                (job["marker"], job["contact_id"]),
            ).fetchone()
            return str(row["id"]) if row else None


def configure(db):
    mode = os.getenv("RELAY_CRM_MODE", "local")
    if mode == "local":
        return LocalCRM(db)
    if mode == "hubspot":
        return HubSpot(os.getenv("RELAY_HUBSPOT_TOKEN", ""), os.getenv("RELAY_HUBSPOT_OWNER_ID", ""),
                       os.getenv("RELAY_HUBSPOT_PORTAL_ID", ""))
    raise RuntimeError("RELAY_CRM_MODE must be local or hubspot.")


def schedule_job(conn, lead_id, provider, time_zone, timestamp):
    today = datetime.now(time_zone).date()
    due = today + timedelta(days=1)
    while due.weekday() >= 5:
        due += timedelta(days=1)
    due_at = datetime(due.year, due.month, due.day, 10, tzinfo=time_zone).astimezone(UTC)
    conn.execute("UPDATE leads SET owner=?,due_on=?,next_action=? WHERE id=?",
                 (DEFAULT_OWNER, due.isoformat(), CRM_ACTION, lead_id))
    conn.execute(
        """INSERT INTO crm_jobs(lead_id,destination,marker,owner_id,due_at,state,updated_at,detail)
        VALUES (?,?,?,?,?,'pending',?,'Enquiry saved and CRM sync queued.')""",
        (lead_id, provider.destination, uuid4().hex, provider.owner_id, due_at.isoformat().replace("+00:00", "Z"), timestamp),
    )
    return due.isoformat()


def configured_timezone():
    name = os.getenv("RELAY_CRM_TIME_ZONE", "UTC")
    return UTC if name == "UTC" else ZoneInfo(name)
