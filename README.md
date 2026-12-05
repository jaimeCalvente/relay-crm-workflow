# Relay Studio

[![CI](https://github.com/jaimeCalvente/relay-crm-workflow/actions/workflows/ci.yml/badge.svg)](https://github.com/jaimeCalvente/relay-crm-workflow/actions/workflows/ci.yml)

![The Relay staff desk with a new enquiry, its owner, follow-up date and synced CRM task](docs/screenshots/enquiry-desk.png)

Small service businesses lose leads between the website form and the CRM. Someone copies each enquiry across by hand, a second submission creates a duplicate contact, nobody owns the follow-up, and replies go out without a second look.

Relay Studio is a working version of that pipeline for a made-up systems consultancy. All people, businesses and addresses in it are fictional. An enquiry is saved once, matched to an existing contact, given an owner and a dated follow-up, synced to the CRM without risk of duplicate records, and answered only after a member of staff approves the reply.

## What it does

The website form saves the brief, current tools and contact details along with a submission key. Sending the same thing twice returns the original `RL-0000` reference instead of a second record. Reusing a key with different details returns HTTP 409.

Contacts are matched by normalized email. When a known contact sends a new brief, it becomes a separate enquiry linked to the earlier ones, so staff can see the history.

Plain Python rules mark each enquiry Priority, Standard or Needs review from the service, the budget (at least €1,000) and the start date. Each new enquiry gets an owner and a follow-up at 10:00 on the next weekday. The desk's **Due** view lists overdue and due-today work.

The CRM job is queued in the same database transaction as the enquiry. It upserts the contact, then creates an owned, dated task. A definite failure can be retried and reuses the saved contact ID. An uncertain outcome, such as a timeout after the task may already exist, switches the job to a lookup so it never creates twice. The default destination is a local CRM simulator; an optional HubSpot adapter runs the same flow.

Every enquiry gets a reply draft for its service. Staff can edit it, and approval needs an owner and a follow-up date. Approving stores a fixed snapshot (recipient, subject, body, Message-ID, approver) and delivers it over SMTP to a local Mailpit inbox. If the SMTP server refuses the connection, the same snapshot can be retried. If the connection drops mid-message, the outcome is marked unknown and retry stays blocked until someone checks the inbox.

One setting turns on a public demo mode, which gives each visitor a private, disposable copy of the workspace so the app can be hosted from a portfolio link.

More screenshots: the [enquiry form](docs/screenshots/enquiry-form.png), the [activity log](docs/screenshots/activity-log.png) and an [approved reply](docs/screenshots/approved-reply.png), plus a [37-second walkthrough](docs/screenshots/walkthrough.mp4).

## Run it

With Docker:

```bash
docker compose up --build
```

| Page | Address |
| --- | --- |
| Studio website with enquiry form | <http://127.0.0.1:8000/> |
| Standalone enquiry form | <http://127.0.0.1:8000/inquiry> |
| Staff desk | <http://127.0.0.1:8000/workspace> |
| Mailpit test inbox | <http://127.0.0.1:8125/> |

Sign in to the staff desk as Claire Dunne, Tomasz Nowak or Paul Geraghty with the passcode **`relay-demo`**. The workspace starts with five sample enquiries. `docker compose down` stops the stack and keeps the data volumes.

Without Docker, install [uv](https://docs.astral.sh/uv/) and run from the repository root. It sets up Python 3.14 and the dependencies on first run:

```bash
RELAY_SEED=1 uv run uvicorn app.relay:app --host 127.0.0.1 --port 8000
```

On Windows PowerShell, set the variable first with `$env:RELAY_SEED = "1"`. Approved replies need an SMTP inbox on `127.0.0.1:1025`. Without one, approval records a failed attempt that you can retry later. To start the inbox, run `docker run -p 127.0.0.1:1025:1025 -p 127.0.0.1:8125:8025 axllent/mailpit:v1.27.8`. Every setting is listed in [`.env.example`](.env.example). The app reads them from the environment and does not load `.env` files itself.

A quick tour: submit the example enquiry from the website, then submit it again and you get the same reference. Change the brief and submit once more for a new enquiry on the same contact. In the desk, open the enquiry: the **CRM** group in the right-hand panel shows the sync status, contact ID, task ID, owner, follow-up time and attempts. Edit the reply in the composer under the conversation, select **Approve and send**, then open Mailpit.

### Host the public demo

With `RELAY_PUBLIC_DEMO=1`, anyone can try Relay from a link without seeing or changing anyone else's records.

- The first visit gets a signed cookie and its own copy of the seeded workspace. Copies idle for two hours are deleted, at most 200 are kept, and each address can start at most 30 new sandboxes per hour. **Start over** in the staff desk issues a fresh copy.
- Approving a reply saves it to an on-screen outbox in the sandbox. No SMTP connection is made.
- The HubSpot adapter is refused; only the local CRM runs.
- Only the configured domain is served, cookies are HTTPS-only, signing out revokes the staff session, and the container runs read-only with sandboxes in memory.

The passcode stays `relay-demo` and is shown on the sign-in screen, since every visitor works in a separate copy.

To host it on a small Linux server with Docker:

1. Point a DNS record (for example `relay-demo.example.com`) at the server and open ports 80 and 443.
2. Copy `deploy/.env.example` to `deploy/.env`. Set `RELAY_DOMAIN`, and set `RELAY_SECRET` to 32 or more random characters.
3. Run `docker compose -f compose.public.yml --env-file deploy/.env up -d --build`.

Caddy obtains and renews the HTTPS certificate. Check `https://<domain>/health`, submit an enquiry, sign in to the desk and approve a reply. Restarting the stack clears every sandbox. Run a single app process, because sandboxes and rate limits are kept per process.

## How it works

```mermaid
flowchart TD
    prospect([Prospect]) --> form[Website form]
    staff([Staff]) --> desk[Staff desk]

    subgraph relay [Relay: one FastAPI process]
        api[Intake and desk API]
        db[("SQLite<br/>enquiry + CRM job")]
        sync[CRM sync job]
        snap[("Approved reply<br/>snapshot")]
    end

    form -->|submission key| api
    desk -->|review, edit, approve| api
    api -->|one transaction| db
    db -->|after the response| sync
    api -->|on approval| snap
    sync --> mode{CRM mode}
    mode -->|local| sim[("CRM simulator")]
    mode -->|hubspot| hs[HubSpot API]
    snap -->|SMTP| mailpit([Mailpit inbox])

    classDef actor fill:#e3ecf7,stroke:#5a7bab,color:#1d2b3d
    classDef step fill:#f2f4ef,stroke:#7d8a74,color:#1f261c
    classDef store fill:#e9f2df,stroke:#628a3c,color:#1f2e14
    classDef ext fill:#f7ecdd,stroke:#b07d45,color:#3a2814
    classDef check fill:#f1e6f2,stroke:#8f6496,color:#2f1f33
    class prospect,staff,mailpit actor
    class form,desk,api,sync step
    class db,snap,sim store
    class hs ext
    class mode check
    style relay fill:none,stroke:#8a958a,stroke-dasharray:4 3,color:#7a857a
```

The whole app is one FastAPI process (`app/relay.py`), SQLite in WAL mode, and plain HTML, CSS and JavaScript in `public/`. The CRM adapters live in `app/relay_crm.py`. There is no build step and no external fonts, scripts or trackers.

I write the enquiry and its CRM job before any network call, and the CRM sync runs after the response has gone back to the browser. Each job records its destination, owner and due time, so a retry after a restart uses the same inputs. A job left mid-request for more than three minutes is flagged for retry or checking. There is no background scheduler; staff resume queued jobs from the desk.

Submissions are fingerprinted and submission keys are unique. Local CRM tasks carry a unique marker. HubSpot tasks carry it in the subject, which is what the reconciliation lookup searches for. Every edit sends the version it was based on, so a stale edit or a second simultaneous retry gets HTTP 409 and only one wins.

Reply delivery follows the same rule as the CRM: never repeat a step whose outcome is unknown.

```mermaid
stateDiagram-v2
    direction LR
    state "Sending" as sending
    state "Accepted" as accepted
    state "Failed" as failed
    state "Outcome unknown" as unknown

    [*] --> sending: staff approve
    sending --> accepted: SMTP 2xx
    sending --> failed: refused before DATA
    sending --> unknown: dropped during DATA
    failed --> sending: retry same snapshot
    accepted --> [*]
    unknown --> [*]: check Mailpit by Message-ID

    classDef ok fill:#e9f2df,stroke:#628a3c,color:#1f2e14
    classDef warn fill:#f7ecdd,stroke:#b07d45,color:#3a2814
    classDef busy fill:#e3ecf7,stroke:#5a7bab,color:#1d2b3d
    class accepted ok
    class failed,unknown warn
    class sending busy
```

Staff sign in with a shared passcode and get an HMAC-signed, HTTP-only cookie for eight hours, which is revoked on the server at sign-out. State-changing requests need a custom header and pass a same-origin check. Request bodies are capped at 16 KB, the form has a honeypot field, and intake, sign-in and staff writes are rate-limited. Unknown Host headers are rejected, and responses carry a self-only Content Security Policy. In local mode, replies can only go to `.test` addresses through a loopback or Mailpit SMTP host.

The HubSpot setup, the sync states and how to recover from each, and exactly what has been verified are in [docs/hubspot.md](docs/hubspot.md).

## Tests

```bash
uv run ruff check .
uv run pytest -q
```

The 23 tests cover:

- staff authorization, cross-site and missing-header rejection, Host filtering and sign-out revocation;
- validation, the 16 KB limit, the honeypot and intake rate limiting;
- exact duplicates, changed payloads, key conflicts and contact matching;
- follow-up dates, owner changes, closed enquiries and concurrent edits;
- SMTP delivery against an in-process SMTP server: failure, competing retries that deliver once, and a disconnect during DATA that blocks retry;
- schema upgrades that keep existing records;
- the HubSpot adapter against a simulated HubSpot API: contact upsert by email, task fields and association, retry of only the failed stage across an app restart, and reconciliation after a timeout without a second create;
- public demo mode: private sandboxes, the outbox, start over, forged cookies, the sandbox cap and rate limit, and refusal of a real CRM.

## Limits

- The HubSpot adapter is tested against a simulated HubSpot API, not a live portal. Acceptance in a real test portal is still to be done; [docs/hubspot.md](docs/hubspot.md) describes how.
- Email goes only to a local Mailpit inbox (or the on-screen outbox in public demo mode), and only to `.test` addresses. SMTP acceptance does not mean anyone read the message. Reply approval is switched off in HubSpot mode.
- Staff share one passcode. There are no individual accounts or roles.
- Qualification and reply drafts are fixed rules and templates, not AI.
- Rate limits, sign-out revocations and public sandboxes are held in memory, so run one app process. Restarting ends existing staff sessions unless `RELAY_SECRET` is set.
- Edits to the next step in the desk stay local. They are not pushed back to the CRM task.

## Licence

Proprietary, all rights reserved. Use requires a written licence agreement ([LICENSE](LICENSE)).

[Third-party licence audit](docs/third-party-licences.md)
