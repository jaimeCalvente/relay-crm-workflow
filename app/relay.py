"""Relay's local sales workspace and SMTP approval workflow."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import smtplib
import sqlite3
import time
from collections import deque
from contextlib import closing, contextmanager
from contextvars import ContextVar
from datetime import UTC, date, datetime, timedelta
from email import policy
from email.message import EmailMessage
from email.utils import format_datetime
from pathlib import Path
from threading import Lock
from typing import Annotated, Literal

from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool
from starlette.middleware.trustedhost import TrustedHostMiddleware

from . import relay_crm

ROOT = Path(__file__).resolve().parents[1]
PUBLIC = ROOT / "public"
COOKIE = "relay_staff"
SANDBOX_COOKIE = "relay_demo"
PAGES = {"/", "/workspace", "/inquiry"}
# The database the current request works in. In public demo mode each visitor gets their own copy.
WORKSPACE: ContextVar[Path | None] = ContextVar("relay_workspace", default=None)
STAFF = {"claire": "Claire Dunne", "tomasz": "Tomasz Nowak", "paul": "Paul Geraghty"}
SERVICES = {
    "workflow_review": "Workflow consulting",
    "systems_integration": "Connected systems",
    "custom_tools": "Purpose-built software",
    "website": "Website project",
    "automation": "Workflow automation",
    "other": "Other or unsure",
}
BUDGETS = {
    "unknown": "Still planning",
    "under-1000": "Under €1,000",
    "1000-5000": "€1,000–€5,000",
    "over-5000": "Over €5,000",
}
TIMELINES = {"soon": "Within 30 days", "later": "1–3 months", "unknown": "Flexible or unsure"}
TRANSITIONS = {
    "new": {"lost"},
    "qualified": {"lost"},
    "contacted": {"won", "lost"},
    "won": set(),
    "lost": set(),
}
EMAIL = r"^[a-z0-9](?:[a-z0-9._+-]{0,60}[a-z0-9])?@[a-z0-9](?:[a-z0-9-]{0,50}[a-z0-9])?\.test$"
CRM_EMAIL = r"^[a-z0-9][a-z0-9._%+-]{0,63}@[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+$"
SENDER = "hello@relay.test"
SESSION_SECONDS = 8 * 3600
SEND_TIMEOUT = 3
STALE_SEND_SECONDS = 45
MAX_ATTEMPTS = 6

SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS contacts (
    id INTEGER PRIMARY KEY,
    email TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS leads (
    id INTEGER PRIMARY KEY,
    contact_id INTEGER NOT NULL REFERENCES contacts(id),
    fingerprint TEXT NOT NULL UNIQUE,
    intake TEXT NOT NULL,
    rule TEXT NOT NULL,
    priority TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('new','qualified','contacted','won','lost')),
    owner TEXT,
    due_on TEXT,
    next_action TEXT NOT NULL DEFAULT '',
    subject TEXT NOT NULL,
    reply TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS leads_contact ON leads(contact_id, id);
CREATE TABLE IF NOT EXISTS submissions (
    key TEXT PRIMARY KEY,
    fingerprint TEXT NOT NULL,
    lead_id INTEGER NOT NULL REFERENCES leads(id)
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    lead_id INTEGER NOT NULL REFERENCES leads(id),
    actor TEXT NOT NULL,
    kind TEXT NOT NULL,
    detail TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_lead ON events(lead_id, id);
CREATE TABLE IF NOT EXISTS deliveries (
    id INTEGER PRIMARY KEY,
    lead_id INTEGER NOT NULL REFERENCES leads(id) UNIQUE,
    recipient TEXT NOT NULL,
    subject TEXT NOT NULL,
    body TEXT NOT NULL,
    message_id TEXT NOT NULL UNIQUE,
    approved_by TEXT NOT NULL,
    approved_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS smtp_attempts (
    id INTEGER PRIMARY KEY,
    delivery_id INTEGER NOT NULL REFERENCES deliveries(id),
    state TEXT NOT NULL CHECK (state IN ('sending','accepted','failed','unknown')),
    detail TEXT NOT NULL,
    started_at REAL NOT NULL,
    finished_at TEXT
);
CREATE INDEX IF NOT EXISTS attempts_delivery ON smtp_attempts(delivery_id, id);
"""


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Intake(Input):
    name: str = Field(min_length=2, max_length=80)
    company: str = Field(min_length=2, max_length=100)
    email: str = Field(min_length=6, max_length=120)
    service: Literal["website", "automation", "other", "workflow_review", "systems_integration", "custom_tools"]
    budget: Literal["unknown", "under-1000", "1000-5000", "over-5000"]
    timeline: Literal["soon", "later", "unknown"]
    details: str = Field(min_length=12, max_length=2000)
    current_tools: str = Field(default="", max_length=400)
    website: str = Field("", max_length=0)


class Login(Input):
    staff: Literal["claire", "tomasz", "paul"]
    password: str = Field(min_length=1, max_length=160)


class Versioned(Input):
    version: int = Field(gt=0)


class Assignment(Versioned):
    owner: Literal["claire", "tomasz", "paul"]
    due_on: date
    next_action: str | None = Field(default=None, max_length=300)


class Draft(Versioned):
    subject: str = Field(min_length=3, max_length=120, pattern=r"^[^\r\n\x00]+$")
    body: str = Field(min_length=8, max_length=4000)


class Outcome(Versioned):
    status: Literal["won", "lost"]
    note: str = Field(min_length=3, max_length=500)


def now_iso():
    return datetime.now(UTC).isoformat(timespec="seconds")


def qualify(payload):
    missing = []
    if payload["service"] == "other":
        missing.append("confirm project scope")
    if payload["budget"] in {"unknown", "under-1000"}:
        missing.append("confirm a budget of at least €1,000")
    if missing:
        return "new", "Review", "Needs review: " + " and ".join(missing) + "."
    if payload["timeline"] == "soon":
        return "qualified", "Priority", "Supported service, budget of at least €1,000 and a start within 30 days."
    return "qualified", "Standard", "Supported service and budget of at least €1,000. No immediate start requested."


def reply_template(payload, status):
    first_name = payload["name"].split()[0]
    if status == "new":
        body = "Could you share the outcome you’re looking for and the budget you have in mind? That will help us recommend the right next step."
    else:
        body = {
            "workflow_review": "Could you walk us through one recent example of this process, including where it slowed down? We can use that to agree on a focused first step.",
            "systems_integration": "Could you walk us through how information moves between your tools today, and which handoff needs the most attention? That will help us identify a useful first connection.",
            "custom_tools": "Who will use the tool, and what is the main job they need to complete? We can use that to agree on a small first version.",
        }.get(payload["service"], "We’d like to hear more about your project. Do you have 20 minutes this week to go over the scope and your preferred start date?")
    return f"Re: {SERVICES[payload['service']]}", f"Hi {first_name},\n\nThanks for getting in touch with Relay Studio.\n\n{body}\n\nBest,\nRelay Studio"


def event(conn, lead_id, actor, kind, detail):
    conn.execute(
        "INSERT INTO events(lead_id,actor,kind,detail,created_at) VALUES (?,?,?,?,?)",
        (lead_id, actor, kind, detail, now_iso()),
    )


def persist_intake(conn, payload, key, created_at=None):
    fingerprint = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
    prior = conn.execute("SELECT * FROM submissions WHERE key=?", (key,)).fetchone()
    if prior:
        if prior["fingerprint"] != fingerprint:
            raise HTTPException(409, "This submission key belongs to a different inquiry.")
        return prior["lead_id"], True

    existing = conn.execute("SELECT id FROM leads WHERE fingerprint=?", (fingerprint,)).fetchone()
    if existing:
        lead_id = existing["id"]
        duplicate = True
    else:
        conn.execute("INSERT OR IGNORE INTO contacts(email) VALUES (?)", (payload["email"],))
        contact_id = conn.execute("SELECT id FROM contacts WHERE email=?", (payload["email"],)).fetchone()["id"]
        matches = conn.execute("SELECT count(*) FROM leads WHERE contact_id=?", (contact_id,)).fetchone()[0]
        status, priority, rule = qualify(payload)
        subject, reply = reply_template(payload, status)
        cursor = conn.execute(
            """INSERT INTO leads(contact_id,fingerprint,intake,rule,priority,status,subject,reply,created_at)
            VALUES (?,?,?,?,?,?,?,?,?)""",
            (contact_id, fingerprint, json.dumps(payload), rule, priority, status, subject, reply, created_at or now_iso()),
        )
        lead_id = cursor.lastrowid
        event(conn, lead_id, "Intake", "Received", "Inquiry saved from the customer form.")
        event(conn, lead_id, "Routing", "Qualification", rule)
        if matches:
            event(conn, lead_id, "Routing", "Contact matched", f"Linked to an existing contact with {matches} earlier inquiries.")
        duplicate = False
    conn.execute("INSERT INTO submissions VALUES (?,?,?)", (key, fingerprint, lead_id))
    if duplicate:
        event(conn, lead_id, "Intake", "Duplicate filtered", "An identical inquiry was linked to this record.")
    return lead_id, duplicate


def seed_workspace(conn):
    if conn.execute("SELECT 1 FROM leads LIMIT 1").fetchone():
        return
    examples = [
        ("Siobhan Kearney", "Kearney School of Dance", "siobhan@kearneydance.test", "website", "over-5000", "soon",
         "We’re opening a second studio next month and need a new site with a clear way for clients to inquire about projects.", "claire", -1),
        ("Martin Coyle", "Coyle Bakery Ltd", "martin@coylebakery.test", "automation", "1000-5000", "later",
         "We collect wholesale orders in two different inboxes. Can you help route them into one approval queue?", "tomasz", 0),
        ("Deirdre Fallon", "Fallon Hardware", "deirdre@fallonhardware.test", "other", "unknown", "unknown",
         "We need help figuring out what to improve first. We have a storefront, an order form and a few shared spreadsheets.", None, None),
        ("Kevin Moran", "Moran Joinery Ltd", "kevin@moranjoinery.test", "website", "under-1000", "later",
         "Our site needs new opening hours and a project gallery. We'd like to know what is possible on our current budget.", "paul", 2),
        ("Martin Coyle", "Coyle Bakery Ltd", "martin@coylebakery.test", "website", "1000-5000", "later",
         "Separate from the wholesale inbox work, we’re also considering a retailer information page for our existing website.", None, None),
    ]
    today = date.today()
    for i, (name, company, email, service, budget, timeline, details, owner, offset) in enumerate(examples):
        intake = {"name": name, "company": company, "email": email, "service": service, "budget": budget,
                  "timeline": timeline, "details": details}
        stamp = datetime.now(UTC) - timedelta(hours=i + 1)
        lead_id, _ = persist_intake(conn, intake, f"sample-{i}", stamp.isoformat(timespec="seconds"))
        if owner:
            due_on = (today + timedelta(days=offset)).isoformat()
            conn.execute("UPDATE leads SET owner=?,due_on=? WHERE id=?", (owner, due_on, lead_id))
            event(conn, lead_id, "Demo setup", "Follow-up scheduled", f"{STAFF[owner]} · {due_on}")


def send_local(host, port, delivery):
    """Perform one explicit SMTP transaction and classify whether retry is safe."""
    mail = EmailMessage(policy=policy.SMTP)
    mail["From"] = SENDER
    mail["To"] = delivery["recipient"]
    mail["Subject"] = delivery["subject"]
    mail["Message-ID"] = delivery["message_id"]
    mail["Date"] = format_datetime(datetime.fromisoformat(delivery["approved_at"]))
    mail.set_content(delivery["body"], cte="quoted-printable")
    smtp = None
    submitting_data = False
    try:
        smtp = smtplib.SMTP(host, port, local_hostname="relay.test", timeout=SEND_TIMEOUT)
        smtp.ehlo_or_helo_if_needed()
        for command, address in ((smtp.mail, SENDER), (smtp.rcpt, delivery["recipient"])):
            code, _ = command(address)
            if not (200 <= code < 300):
                return "failed", f"The local SMTP inbox refused the envelope (SMTP {code})."
        submitting_data = True
        code, _ = smtp.data(mail.as_bytes())
        if 200 <= code < 300:
            return "accepted", f"The local SMTP inbox accepted the message (SMTP {code})."
        return "failed", f"The local SMTP inbox declined the message (SMTP {code})."
    except smtplib.SMTPDataError as exc:
        return "failed", f"The local SMTP inbox declined DATA (SMTP {exc.smtp_code})."
    except (OSError, smtplib.SMTPException):
        if submitting_data:
            return "unknown", "The SMTP connection ended during DATA. Check Mailpit by Message-ID before taking further action."
        return "failed", "The local SMTP inbox was unavailable before message submission. Retry after restoring it."
    finally:
        if smtp:
            smtp.close()


class Sandboxes:
    """Per-visitor copies of a seeded workspace for the public demo.

    Each visitor works in a private SQLite file copied from a template, so nobody sees or
    disturbs anyone else's records. Idle copies older than `lifetime` seconds are removed,
    and at most `limit` copies are kept (the least recently used go first).
    """

    def __init__(self, directory, prepare, lifetime, limit):
        self.directory = directory
        self.template_path = directory / "_template.sqlite3"
        self.prepare = prepare
        self.lifetime = lifetime
        self.limit = max(1, limit)
        self.lock = Lock()
        self.built_on = None

    def template(self):
        """Build the seeded template, rebuilding it daily so sample follow-up dates stay current."""
        with self.lock:
            today = date.today()
            if self.built_on == today and self.template_path.exists():
                return self.template_path
            self.directory.mkdir(parents=True, exist_ok=True)
            building = self.template_path.with_name("_template.building")
            self.discard(building)
            token = WORKSPACE.set(building)
            try:
                self.prepare(True)
            finally:
                WORKSPACE.reset(token)
            # A single self-contained file can be copied safely for each visitor.
            with closing(sqlite3.connect(building)) as conn:
                conn.execute("PRAGMA journal_mode=DELETE")
            os.replace(building, self.template_path)
            self.built_on = today
            return self.template_path

    def path(self, sandbox_id):
        return self.directory / f"{sandbox_id}.db"

    def ensure(self, sandbox_id):
        target = self.path(sandbox_id)
        if target.exists():
            return target
        template = self.template()
        with self.lock:
            if not target.exists():
                self.evict()
                partial = target.with_suffix(".partial")
                shutil.copyfile(template, partial)
                os.replace(partial, target)
        return target

    def evict(self):
        def last_used(file):
            try:
                return file.stat().st_mtime
            except OSError:
                return 0
        files = sorted(self.directory.glob("*.db"), key=last_used)
        cutoff = time.time() - self.lifetime
        excess = len(files) - self.limit + 1
        for index, file in enumerate(files):
            if index < excess or last_used(file) < cutoff:
                self.discard(file)

    @staticmethod
    def discard(target):
        for suffix in ("", "-journal", "-wal", "-shm"):
            try:
                Path(str(target) + suffix).unlink(missing_ok=True)
            except OSError:
                pass  # Still open on another request; the next eviction pass removes it.


def env_flag(name):
    return os.getenv(name, "").strip().lower() in {"1", "true", "yes"}


def create_app(db_path=None, *, staff_passcode=None, smtp_host=None, smtp_port=None, seed=False, intake_limit=20,
               crm_provider=None, public_demo=None, allowed_hosts=None, sandbox_dir=None, sandbox_seconds=None,
               max_sandboxes=None):
    public_demo = env_flag("RELAY_PUBLIC_DEMO") if public_demo is None else public_demo
    hosts = allowed_hosts or [h.strip() for h in os.getenv("RELAY_ALLOWED_HOSTS", "127.0.0.1,localhost").split(",") if h.strip()]
    app = FastAPI(title="Relay local sales workspace", docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=hosts, www_redirect=False)
    path = Path(db_path or os.getenv("RELAY_DB_PATH", str(ROOT / "data" / "relay.db")))
    passcode = staff_passcode if staff_passcode is not None else os.getenv("RELAY_STAFF_PASSCODE", "relay-demo")
    host = smtp_host or os.getenv("RELAY_SMTP_HOST", "127.0.0.1")
    port = smtp_port or int(os.getenv("RELAY_SMTP_PORT", "1025"))
    origin = os.getenv("RELAY_ORIGIN", "").rstrip("/")
    secure_cookies = origin.startswith("https://")
    if not public_demo and host not in {"127.0.0.1", "::1", "mailpit"}:
        raise RuntimeError("Relay SMTP must use the local Mailpit service or a loopback address.")
    path.parent.mkdir(parents=True, exist_ok=True)
    secret = os.getenv("RELAY_SECRET", "")
    session_key = hashlib.sha256(secret.encode()).digest() if len(secret) >= 32 else secrets.token_bytes(32)
    rate_lock = Lock()
    buckets: dict[tuple[str, str], deque] = {}
    revoked: dict[str, float] = {}

    @contextmanager
    def db(*, write=False):
        target = WORKSPACE.get() or path
        with closing(sqlite3.connect(target, timeout=6)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            with conn:
                if write:
                    conn.execute("BEGIN IMMEDIATE")
                yield conn

    def prepare(seed_records):
        with db() as conn:
            conn.executescript(SCHEMA + relay_crm.SCHEMA)
            # Keep existing demo records and delivery snapshots when upgrading an older schema.
            if "next_action" not in {row["name"] for row in conn.execute("PRAGMA table_info(leads)")}:
                conn.execute("ALTER TABLE leads ADD COLUMN next_action TEXT NOT NULL DEFAULT ''")
        if seed_records:
            with db(write=True) as conn:
                seed_workspace(conn)

    sandboxes = None
    if public_demo:
        sandboxes = Sandboxes(
            Path(sandbox_dir or os.getenv("RELAY_SANDBOX_DIR", str(path.parent / "sandboxes"))), prepare,
            int(sandbox_seconds or os.getenv("RELAY_SANDBOX_SECONDS", str(2 * 3600))),
            int(max_sandboxes or os.getenv("RELAY_MAX_SANDBOXES", "200")),
        )
        # Requests without a sandbox (only /health) read the shared template, never a visitor's copy.
        path = sandboxes.template()
    else:
        prepare(seed)
    crm = crm_provider or relay_crm.configure(db)
    crm_timezone = relay_crm.configured_timezone()
    crm_mode = "local" if crm.destination == "local" else "hubspot"
    if crm_mode == "hubspot" and (len(passcode) < 16 or seed or public_demo):
        raise RuntimeError("HubSpot mode requires a staff passcode of at least 16 characters, demo seeding "
                           "disabled and public demo mode off.")

    def in_workspace(target, function, *args, **kwargs):
        """Run deferred work (such as CRM sync) in the sandbox of the request that queued it."""
        token = WORKSPACE.set(target)
        try:
            return function(*args, **kwargs)
        finally:
            WORKSPACE.reset(token)

    def crm_snapshot(conn, lead_id):
        row = conn.execute("SELECT * FROM crm_jobs WHERE lead_id=?", (lead_id,)).fetchone()
        if row is None:
            return None
        job = dict(row)
        if job["state"] in {"contact", "task"} and time.time() - job["updated_at"] > relay_crm.CRM_STALE_SECONDS:
            job["state"] = "check" if job["state"] == "task" else "retry"
            job["detail"] = "An earlier CRM attempt was interrupted."
        return job

    def crm_update(conn, job, state, detail, *, contact_id=None, task_id=None):
        result = conn.execute(
            """UPDATE crm_jobs SET state=?,detail=?,updated_at=?,
            contact_id=COALESCE(?,contact_id),task_id=COALESCE(?,task_id) WHERE lead_id=? AND attempts=?""",
            (state, detail, time.time(), contact_id, task_id, job["lead_id"], job["attempts"]),
        )
        if not result.rowcount:
            return False
        event(conn, job["lead_id"], "CRM", {
            "task": "CRM contact saved", "complete": "CRM follow-up saved",
            "retry": "CRM retry needed", "check": "CRM task needs checking",
        }[state], detail)
        return True

    def sync_crm(lead_id, *, queued_only=False):
        with db(write=True) as conn:
            job = crm_snapshot(conn, lead_id)
            if not job or job["destination"] != crm.destination:
                return
            ready = {"pending"} if queued_only else {"pending", "retry", "check"}
            if job["state"] not in ready:
                return
            lookup_only = job["state"] == "check"
            stage = "task" if job["contact_id"] else "contact"
            lead = dict(conn.execute("SELECT id,intake FROM leads WHERE id=?", (lead_id,)).fetchone())
            conn.execute(
                "UPDATE crm_jobs SET state=?,updated_at=?,attempts=attempts+1,detail=? WHERE lead_id=?",
                (stage, time.time(), "CRM request in progress.", lead_id),
            )
            job["attempts"] += 1

        payload = json.loads(lead["intake"])
        subject, body = relay_crm.task_content(job["marker"], lead, payload)
        try:
            if stage == "contact":
                job["contact_id"] = crm.upsert_contact(payload, job["owner_id"])
                with db(write=True) as conn:
                    claimed = crm_update(conn, job, "task", "Contact matched or created.", contact_id=job["contact_id"])
                if not claimed:
                    return
                stage = "task"
            task_id = crm.find_task(job, subject) if lookup_only else crm.create_task(job, subject, body)
        except relay_crm.ProviderError as failure:
            state = "check" if lookup_only or (stage == "task" and failure.uncertain) else "retry"
            with db(write=True) as conn:
                crm_update(conn, job, state, str(failure))
            return
        with db(write=True) as conn:
            if task_id:
                crm_update(conn, job, "complete", "Assigned, dated follow-up linked to the CRM contact.", task_id=task_id)
            else:
                crm_update(conn, job, "check", "The task is not visible yet. Check again or reconcile in the CRM.")

    def limit(request, bucket, count, window):
        key = (bucket, request.client.host if request.client else "unknown")
        now = time.monotonic()
        with rate_lock:
            if len(buckets) >= 2048 and key not in buckets:
                expired = [k for k, history in buckets.items() if history[-1] <= now - 300]
                for old in expired:
                    del buckets[old]
                if len(buckets) >= 2048:
                    raise HTTPException(429, "Relay is busy. Try again shortly.")
            history = buckets.setdefault(key, deque())
            while history and history[0] <= now - window:
                history.popleft()
            if len(history) >= count:
                raise HTTPException(429, "Too many requests. Try again shortly.", headers={"Retry-After": str(window)})
            history.append(now)

    @app.middleware("http")
    async def safeguards(request: Request, call_next):
        if request.method in {"POST", "PUT", "PATCH"}:
            supplied = request.headers.get("origin")
            if (supplied and supplied != (origin or str(request.base_url).rstrip("/"))) or request.headers.get("sec-fetch-site") == "cross-site":
                return JSONResponse({"detail": "Cross-site requests are blocked."}, status_code=403)
            if request.headers.get("X-Relay-Request") != "1":
                return JSONResponse({"detail": "Open the Relay form to make this request."}, status_code=403)
            length = request.headers.get("content-length")
            if length and (not re.fullmatch(r"[0-9]{1,5}", length) or int(length) > 16_384):
                return JSONResponse({"detail": "Request exceeds the 16 KB limit."}, status_code=413)
            chunks = bytearray()
            async for chunk in request.stream():
                chunks.extend(chunk)
                if len(chunks) > 16_384:
                    return JSONResponse({"detail": "Request exceeds the 16 KB limit."}, status_code=413)
            request._body = bytes(chunks)
        issued = None
        workspace_token = None
        if sandboxes and (request.url.path.startswith("/api/") or request.url.path in PAGES):
            sandbox_id = read_sandbox(request.cookies.get(SANDBOX_COOKIE, ""))
            if sandbox_id is None:
                try:
                    limit(request, "sandbox", 30, 3600)
                except HTTPException as exc:
                    return JSONResponse({"detail": exc.detail}, status_code=exc.status_code, headers=exc.headers)
                sandbox_id = issued = secrets.token_hex(12)
            if request.url.path.startswith("/api/"):
                workspace_token = WORKSPACE.set(await run_in_threadpool(sandboxes.ensure, sandbox_id))
        try:
            response = await call_next(request)
        finally:
            if workspace_token is not None:
                WORKSPACE.reset(workspace_token)
        already_set = any(value.startswith(SANDBOX_COOKIE + "=") for value in response.headers.getlist("set-cookie"))
        if issued and not already_set:
            set_sandbox_cookie(response, issued)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
            "frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        )
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    def sign(message):
        return hmac.new(session_key, message.encode(), "sha256").hexdigest()

    def read_sandbox(token):
        parts = token.split(".")
        if len(parts) == 3:
            sandbox_id, expiry, signature = parts
            if (re.fullmatch(r"[0-9a-f]{24}", sandbox_id) and re.fullmatch(r"\d{1,12}", expiry)
                    and int(expiry) >= time.time()
                    and hmac.compare_digest(signature.encode(), sign(f"sandbox.{sandbox_id}.{expiry}").encode())):
                return sandbox_id
        return None

    def set_sandbox_cookie(response, sandbox_id):
        expiry = int(time.time()) + sandboxes.lifetime
        value = f"{sandbox_id}.{expiry}.{sign(f'sandbox.{sandbox_id}.{expiry}')}"
        # Lax so a visitor arriving from a portfolio link keeps the same sandbox.
        response.set_cookie(SANDBOX_COOKIE, value, httponly=True, samesite="lax", secure=secure_cookies,
                            max_age=sandboxes.lifetime)

    def read_staff(token):
        parts = token.split(".")
        if len(parts) == 4:
            user, expiry, nonce, signature = parts
            message = f"{user}.{expiry}.{nonce}"
            if (user in STAFF and re.fullmatch(r"\d{1,12}", expiry) and int(expiry) >= time.time()
                    and hmac.compare_digest(signature.encode(), sign(message).encode()) and nonce not in revoked):
                return user, nonce, int(expiry)
        return None

    def staff(request: Request):
        session = read_staff(request.cookies.get(COOKIE, ""))
        if session:
            return session[0]
        raise HTTPException(401, "Sign in to the staff workspace.")

    def staff_write(request: Request, actor=Depends(staff)):
        limit(request, "staff", 90, 60)
        return actor

    def raw_lead(conn, lead_id):
        row = conn.execute("SELECT * FROM leads WHERE id=?", (lead_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Inquiry not found.")
        return dict(row)

    def load_lead(conn, lead_id, *, detail=True):
        lead = raw_lead(conn, lead_id)
        lead.update(json.loads(lead.pop("intake")))
        lead.pop("fingerprint")
        job = crm_snapshot(conn, lead_id)
        lead["crm"] = None if not job else {
            "mode": "local" if job["destination"] == "local" else "hubspot",
            "state": job["state"], "contact_id": job["contact_id"], "task_id": job["task_id"],
            "attempts": job["attempts"], "detail": job["detail"], "due_at": job["due_at"],
            "owner_id": job["owner_id"], "reference": job["marker"],
            "can_sync": job["destination"] == crm.destination and job["state"] in {"pending", "retry", "check"},
        }
        lead["can_approve_email"] = crm_mode == "local" and bool(re.fullmatch(EMAIL, lead["email"]))
        lead["contact_count"] = conn.execute(
            "SELECT count(*) FROM leads WHERE contact_id=?", (lead["contact_id"],)
        ).fetchone()[0]
        lead["follow_up"] = "unscheduled"
        if lead["status"] in {"won", "lost"}:
            lead["follow_up"] = "closed"
        elif lead["due_on"]:
            today = datetime.now(crm_timezone).date().isoformat()
            lead["follow_up"] = "overdue" if lead["due_on"] < today else "today" if lead["due_on"] == today else "upcoming"
        delivery = conn.execute("SELECT * FROM deliveries WHERE lead_id=?", (lead_id,)).fetchone()
        lead["delivery_state"] = "draft"
        if delivery:
            attempts = [dict(a) for a in conn.execute(
                "SELECT * FROM smtp_attempts WHERE delivery_id=? ORDER BY id", (delivery["id"],)
            )]
            if attempts and attempts[-1]["state"] == "sending" and time.time() - attempts[-1]["started_at"] > STALE_SEND_SECONDS:
                attempts[-1]["state"] = "unknown"
                attempts[-1]["detail"] = "The SMTP attempt was interrupted. Check Mailpit by Message-ID."
            lead["delivery_state"] = attempts[-1]["state"] if attempts else "unknown"
            if detail:
                lead["delivery"] = dict(delivery, attempts=attempts)
                lead["can_retry"] = lead["delivery_state"] == "failed" and len(attempts) < MAX_ATTEMPTS
        if detail:
            lead["related"] = [
                {"id": r["id"], "company": json.loads(r["intake"])["company"], "status": r["status"],
                 "service": json.loads(r["intake"])["service"]}
                for r in conn.execute(
                    "SELECT id,intake,status FROM leads WHERE contact_id=? AND id!=? ORDER BY id DESC",
                    (lead["contact_id"], lead_id),
                )
            ]
            lead["events"] = [dict(e) for e in conn.execute(
                "SELECT * FROM events WHERE lead_id=? ORDER BY id DESC", (lead_id,)
            )]
        else:
            for field in ("subject", "reply", "details"):
                lead.pop(field)
        return lead

    def editable(conn, lead_id, version):
        lead = load_lead(conn, lead_id, detail=False)
        if lead["version"] != version:
            raise HTTPException(409, "This inquiry changed in another tab. Refresh before editing.")
        if lead["status"] in {"won", "lost"}:
            raise HTTPException(409, "This inquiry is closed.")
        if lead["delivery_state"] == "sending":
            raise HTTPException(409, "An SMTP attempt is in progress.")
        return lead

    def attempt(conn, lead_id, delivery_id, actor, kind):
        target = "the demo outbox" if sandboxes else "the local SMTP inbox"
        cursor = conn.execute(
            "INSERT INTO smtp_attempts(delivery_id,state,detail,started_at) VALUES (?,'sending',?,?)",
            (delivery_id, f"Handing the message to {target}.", time.time()),
        )
        conn.execute("UPDATE leads SET version=version+1 WHERE id=?", (lead_id,))
        event(conn, lead_id, STAFF[actor], kind, f"Started delivery to {target}.")
        return cursor.lastrowid

    def deliver(lead_id, attempt_id, delivery):
        if sandboxes:
            # The public demo never sends real email: the approved message is kept in the visitor's sandbox.
            state, detail = "accepted", "Saved to this demo's outbox. The public demo never sends real email."
        else:
            state, detail = send_local(host, port, delivery)
        with db(write=True) as conn:
            conn.execute(
                "UPDATE smtp_attempts SET state=?,detail=?,finished_at=? WHERE id=?",
                (state, detail, now_iso(), attempt_id),
            )
            if state == "accepted":
                conn.execute("UPDATE leads SET status='contacted' WHERE id=? AND status IN ('new','qualified')", (lead_id,))
            conn.execute("UPDATE leads SET version=version+1 WHERE id=?", (lead_id,))
            if sandboxes:
                event(conn, lead_id, "Outbox", "Saved to outbox", detail)
            else:
                event(conn, lead_id, "SMTP", {"accepted": "SMTP accepted", "failed": "SMTP failed", "unknown": "SMTP outcome unknown"}[state], detail)
            return load_lead(conn, lead_id)

    @app.get("/health")
    def health():
        with db() as conn:
            conn.execute("SELECT 1 FROM leads LIMIT 1").fetchone()
        return {"status": "ok", "mode": "relay", "public_demo": bool(sandboxes)}

    @app.get("/")
    def index():
        return FileResponse(PUBLIC / "studio.html")

    @app.get("/workspace")
    def workspace():
        return FileResponse(PUBLIC / "index.html")

    @app.get("/inquiry")
    def inquiry():
        return FileResponse(PUBLIC / "intake.html")

    @app.get("/api/session")
    def session(actor=Depends(staff)):
        return {"staff": actor, "name": STAFF[actor], "roster": STAFF}

    @app.get("/api/intake/config")
    def intake_config():
        config = {"demo": crm_mode == "local"}
        if sandboxes:
            config.update(public_demo=True, sandbox_hours=round(sandboxes.lifetime / 3600, 1))
        return config

    @app.post("/api/login")
    def login(payload: Login, request: Request, response: Response):
        limit(request, "login", 12, 300)
        if not hmac.compare_digest(payload.password.encode(), passcode.encode()):
            raise HTTPException(401, "The staff passcode is incorrect.")
        message = f"{payload.staff}.{int(time.time()) + SESSION_SECONDS}.{secrets.token_urlsafe(20)}"
        response.set_cookie(COOKIE, message + "." + sign(message), httponly=True, samesite="strict",
                            secure=secure_cookies, max_age=SESSION_SECONDS)
        return {"staff": payload.staff, "name": STAFF[payload.staff], "roster": STAFF}

    @app.post("/api/logout")
    def logout(request: Request, response: Response):
        session = read_staff(request.cookies.get(COOKIE, ""))
        if session:
            # Revoke the token server-side so a copied cookie stops working after sign-out.
            with rate_lock:
                now = time.time()
                for nonce in [n for n, expiry in revoked.items() if expiry < now]:
                    del revoked[nonce]
                revoked[session[1]] = session[2]
        response.delete_cookie(COOKIE, samesite="strict", secure=secure_cookies)
        return {"signed_out": True}

    @app.post("/api/demo/reset")
    def reset_demo(response: Response):
        if not sandboxes:
            raise HTTPException(404, "Not found.")
        current = WORKSPACE.get()
        if current:
            sandboxes.discard(current)
        set_sandbox_cookie(response, secrets.token_hex(12))
        return {"reset": True}

    @app.post("/api/intake", status_code=201)
    def intake(payload: Intake, request: Request, response: Response, background: BackgroundTasks,
               key: Annotated[str, Header(alias="Idempotency-Key")]):
        limit(request, "intake", intake_limit, 60)
        if not re.fullmatch(r"[a-zA-Z0-9_-]{8,100}", key):
            raise HTTPException(400, "An inquiry needs a valid submission key.")
        values = payload.model_dump(exclude={"website"})
        # Empty optional context must keep the fingerprint of earlier submissions.
        if not values["current_tools"]:
            values.pop("current_tools")
        values["email"] = values["email"].lower()
        pattern = EMAIL if crm_mode == "local" else CRM_EMAIL
        if not re.fullmatch(pattern, values["email"]) or ".." in values["email"]:
            message = "Use a fictional address ending in .test, such as you@company.test." if crm_mode == "local" else "Enter a valid email address."
            raise HTTPException(422, message)
        values["details"] = values["details"].replace("\r\n", "\n").replace("\r", "\n")
        with db(write=True) as conn:
            lead_id, duplicate = persist_intake(conn, values, key)
            if not duplicate:
                due = relay_crm.schedule_job(conn, lead_id, crm, crm_timezone, time.time())
                event(conn, lead_id, "Routing", "CRM follow-up scheduled", f"{STAFF[relay_crm.DEFAULT_OWNER]} · {due}")
            job = crm_snapshot(conn, lead_id)
        if job and job["state"] == "pending":
            background.add_task(in_workspace, WORKSPACE.get(), sync_crm, lead_id, queued_only=True)
        if duplicate:
            response.status_code = 200
        return {"reference": f"RL-{lead_id:04}", "received": True}

    @app.get("/api/leads")
    def queue(actor=Depends(staff)):
        with db() as conn:
            conn.execute("BEGIN")
            ids = conn.execute("SELECT id FROM leads ORDER BY created_at DESC,id DESC").fetchall()
            return {"leads": [load_lead(conn, row["id"], detail=False) for row in ids]}

    @app.get("/api/leads/{lead_id}")
    def detail(lead_id: int, actor=Depends(staff)):
        with db() as conn:
            conn.execute("BEGIN")
            return load_lead(conn, lead_id)

    @app.post("/api/leads/{lead_id}/crm-sync")
    def retry_crm(lead_id: int, actor=Depends(staff_write)):
        with db() as conn:
            lead = load_lead(conn, lead_id)
            if not lead["crm"] or not lead["crm"]["can_sync"]:
                raise HTTPException(409, "No CRM recovery action is available for this enquiry.")
        sync_crm(lead_id)
        with db() as conn:
            return load_lead(conn, lead_id)

    @app.patch("/api/leads/{lead_id}/assignment")
    def assignment(lead_id: int, payload: Assignment, actor=Depends(staff_write)):
        with db(write=True) as conn:
            lead = editable(conn, lead_id, payload.version)
            due = payload.due_on.isoformat()
            if due != lead["due_on"] and payload.due_on < datetime.now(crm_timezone).date():
                raise HTTPException(422, "Choose a follow-up date on or after today.")
            next_action = lead["next_action"] if payload.next_action is None else payload.next_action
            if lead["owner"] != payload.owner or lead["due_on"] != due or lead["next_action"] != next_action:
                conn.execute("UPDATE leads SET owner=?,due_on=?,next_action=?,version=version+1 WHERE id=?", (payload.owner, due, next_action, lead_id))
                event(conn, lead_id, STAFF[actor], "Follow-up scheduled", f"{STAFF[payload.owner]} · {due}" + (f" · {next_action}" if next_action else ""))
            return load_lead(conn, lead_id)

    @app.patch("/api/leads/{lead_id}/draft")
    def draft(lead_id: int, payload: Draft, actor=Depends(staff_write)):
        with db(write=True) as conn:
            lead = editable(conn, lead_id, payload.version)
            if lead["delivery_state"] != "draft":
                raise HTTPException(409, "This reply has already been approved.")
            conn.execute("UPDATE leads SET subject=?,reply=?,version=version+1 WHERE id=?", (payload.subject, payload.body, lead_id))
            event(conn, lead_id, STAFF[actor], "Draft saved", "Edited the subject and message for staff approval.")
            return load_lead(conn, lead_id)

    @app.post("/api/leads/{lead_id}/approve")
    def approve(lead_id: int, payload: Versioned, actor=Depends(staff_write)):
        with db(write=True) as conn:
            lead = editable(conn, lead_id, payload.version)
            if not lead["can_approve_email"]:
                raise HTTPException(409, "Reply approval is available only for fictional contacts in the local demo.")
            if lead["delivery_state"] != "draft":
                raise HTTPException(409, "A reply has already been approved for this inquiry.")
            if not lead["owner"] or not lead["due_on"]:
                raise HTTPException(409, "Set an owner and follow-up date before approving the reply.")
            saved = raw_lead(conn, lead_id)
            delivery = {
                "recipient": lead["email"], "subject": saved["subject"], "body": saved["reply"],
                "message_id": f"<{secrets.token_hex(16)}@relay.test>", "approved_by": STAFF[actor],
                "approved_at": now_iso(),
            }
            cursor = conn.execute(
                """INSERT INTO deliveries(lead_id,recipient,subject,body,message_id,approved_by,approved_at)
                VALUES (?,?,?,?,?,?,?)""",
                (lead_id, *delivery.values()),
            )
            event(conn, lead_id, STAFF[actor], "Reply approved", f"Approved the saved reply to {lead['email']}.")
            attempt_id = attempt(conn, lead_id, cursor.lastrowid, actor, "Send requested")
        return deliver(lead_id, attempt_id, delivery)

    @app.post("/api/leads/{lead_id}/retry")
    def retry(lead_id: int, payload: Versioned, actor=Depends(staff_write)):
        with db(write=True) as conn:
            editable(conn, lead_id, payload.version)
            lead = load_lead(conn, lead_id)
            if not lead["can_approve_email"]:
                raise HTTPException(409, "Reply delivery is available only for fictional contacts in the local demo.")
            if not lead.get("can_retry"):
                raise HTTPException(409, "Only a definite SMTP failure can be retried. Check the local inbox if the outcome is unknown.")
            delivery = lead["delivery"]
            attempt_id = attempt(conn, lead_id, delivery["id"], actor, "Retry requested")
        return deliver(lead_id, attempt_id, delivery)

    @app.patch("/api/leads/{lead_id}/outcome")
    def outcome(lead_id: int, payload: Outcome, actor=Depends(staff_write)):
        with db(write=True) as conn:
            lead = editable(conn, lead_id, payload.version)
            if payload.status not in TRANSITIONS[lead["status"]]:
                raise HTTPException(409, "That outcome is unavailable for the current inquiry status.")
            conn.execute("UPDATE leads SET status=?,version=version+1 WHERE id=?", (payload.status, lead_id))
            event(conn, lead_id, STAFF[actor], f"Marked {payload.status}", payload.note)
            return load_lead(conn, lead_id)

    app.mount("/assets", StaticFiles(directory=PUBLIC), name="relay-assets")
    return app


app = create_app(seed=os.getenv("RELAY_SEED") == "1")
