# HubSpot handover

This guide covers how Relay syncs enquiries to a CRM, how to point it at an approved HubSpot test portal, and how staff recover an enquiry whose sync did not finish.

## What the sync does

The enquiry form saves the original submission and queues the CRM work in the same SQLite transaction. If the CRM is down, the enquiry is still there.

Relay matches contacts by normalized (lower-cased) email. An exact repeat submission returns the saved enquiry reference. Changed content from the same email creates a new enquiry and a new task on the same contact. Reusing a submission key with different content returns HTTP 409.

Every new enquiry routes to one owner and gets a task due at 10:00 on the next weekday in `RELAY_CRM_TIME_ZONE` (default UTC). In the local setup the owner is Claire Dunne. The task body holds the enquiry brief and its `RL-0000` reference. The task subject is `Relay follow-up [<marker>]`, where the marker is a unique ID stored with the job. In HubSpot mode, Relay writes name, email, company and the configured owner on the contact.

Relay saves the destination, owner and due time with each job, so a retry uses exactly the same inputs as the first attempt. The sequence below is one sync, including the two ways it can stop short.

```mermaid
sequenceDiagram
    autonumber
    participant F as Website form
    participant R as Relay
    participant D as SQLite
    participant C as CRM
    F->>R: POST /api/intake with submission key
    R->>D: Save enquiry and queue CRM job
    R-->>F: 201 with RL reference
    R->>C: Upsert contact by email
    C-->>R: Contact ID
    R->>D: Save contact ID
    R->>C: Create task with unique marker
    alt Task created
        C-->>R: Task ID
        R->>D: Mark Synced
    else Definite failure, such as HTTP 429
        C-->>R: Error
        R->>D: Mark CRM retry needed
        Note over R,C: Retry reuses the saved contact ID
    else Timeout or unclear response
        R->>D: Mark Check CRM task
        Note over R,C: Next attempt searches for the marker<br/>and never sends a second create
    end
```

## Try it locally

Run `docker compose up --build` from the repository root. Fill in the example on the [Relay Studio website](http://127.0.0.1:8000/), then sign in to the [staff desk](http://127.0.0.1:8000/workspace) as Claire Dunne with passcode `relay-demo`.

The **CRM** group in the desk's right-hand panel shows the sync status, contact ID, task ID, routing owner, follow-up time and attempt count. Submit the same details again, then change the brief and submit once more: the first repeat returns the original reference, and the changed brief creates a separate task on the same contact. The five preloaded sample enquiries are inserted directly and have no CRM job.

## Connect an approved HubSpot test portal

The Compose file runs the local simulator. For an approved HubSpot test portal, run a separate process on loopback with a dedicated database and these settings in its environment:

| Setting | Value |
| --- | --- |
| `RELAY_CRM_MODE` | `hubspot` |
| `RELAY_DB_PATH` | A new file for this portal, such as `data/relay-hubspot-test.db` |
| `RELAY_SEED` | `0` |
| `RELAY_STAFF_PASSCODE` | Private passcode of at least 16 characters |
| `RELAY_HUBSPOT_TOKEN` | Server-side private app token for the test portal, with CRM contact read/write access |
| `RELAY_HUBSPOT_PORTAL_ID` | Numeric ID of the portal that issued the token |
| `RELAY_HUBSPOT_OWNER_ID` | Active HubSpot owner ID in that portal (the owner record's `id`) |
| `RELAY_CRM_TIME_ZONE` | Optional IANA time zone, such as `Europe/Berlin` |

Relay refuses to start in HubSpot mode with a short passcode, with demo seeding on, or in public demo mode. Keep the token in a secret store or the process environment. Relay sends HTTPS requests to `api.hubapi.com`. Staff-approved email replies through the local SMTP inbox are disabled in this mode.

Use your organization's approved test addresses, and review any portal automation that fires on contact or task creation before a write test. Keep the service on loopback: the desk uses one shared staff passcode, and the database contains enquiry details.

From the repository root, with [uv](https://docs.astral.sh/uv/) installed:

```bash
uv run uvicorn app.relay:app --host 127.0.0.1 --port 8000 --no-proxy-headers --no-access-log
```

For acceptance in the portal, submit a new enquiry, repeat it, then change the brief with the same email. Confirm one contact, two associated tasks, the configured owner and due date on each task, and the expected Relay references in the task bodies. Check any existing contact fields your portal needs to preserve before enabling the integration, since Relay overwrites name, company and owner on a matched contact.

## Recover a saved enquiry

Each CRM job moves through the states below. The desk shows the current one on the enquiry. A job stuck in **Saving contact** or **Saving follow-up** for more than three minutes, for example because the app restarted mid-request, is shown as **CRM retry needed** or **Check CRM task** respectively. A retry with a saved contact ID goes straight to the follow-up.

```mermaid
stateDiagram-v2
    state "CRM queued" as pending
    state "Saving contact" as contact
    state "Saving follow-up" as task
    state "CRM retry needed" as retry
    state "Check CRM task" as check
    state "Synced" as complete

    [*] --> pending: enquiry saved
    pending --> contact: sync starts
    contact --> task: contact saved
    contact --> retry: request failed
    task --> complete: task created
    task --> retry: definite failure
    task --> check: timeout or unclear
    retry --> contact: Retry CRM sync
    check --> complete: task found
    check --> check: not visible yet
    complete --> [*]

    classDef ok fill:#e9f2df,stroke:#628a3c,color:#1f2e14
    classDef warn fill:#f7ecdd,stroke:#b07d45,color:#3a2814
    classDef busy fill:#e3ecf7,stroke:#5a7bab,color:#1d2b3d
    class complete ok
    class retry,check warn
    class pending,contact,task busy
```

| Desk status | Staff action |
| --- | --- |
| **CRM queued** | Select **Retry CRM sync** if processing did not start, for example after an app restart. |
| **CRM retry needed** | Resolve the reported error and select **Retry CRM sync**. A contact ID from an earlier attempt is reused. For HTTP 429, wait for the portal's rate limit to reset. |
| **Check CRM task** | Select **Check for existing task**. Relay searches for the exact task subject on the recorded contact. This state appears after a timeout or ambiguous response, when HubSpot may already have saved the task. |
| **Synced** | Compare the IDs in the desk with the associated CRM records. Edits to the desk's next step stay local; maintain the CRM follow-up in the CRM. |

When a task is temporarily missing from search results, try again after HubSpot has indexed it. If it stays unresolved, check the contact's tasks for the marker shown in the desk. If the portal administrator establishes that the original task was never created, they can create a task on that contact with the exact subject `Relay follow-up [<marker>]`, the job's owner and due date, and then use **Check for existing task** to record its ID.

Relay keeps the enquiry and attempt history throughout recovery. It never issues a second create when the outcome of the first one is unknown, so a retry cannot produce a duplicate task.

## Verification scope

The local adapter stores a simulated contact and task in SQLite. The test suite also runs the real HubSpot HTTP adapter against a simulated HubSpot API (an `httpx.MockTransport` contract double). It checks:

- contact create and update by email, with the owner field;
- task association, owner, due date, status and type;
- suppression of repeat submissions;
- a second enquiry for the same contact getting its own task;
- recovery from a definite task rejection (HTTP 429) across an app restart, without touching the contact again;
- reconciliation after a simulated timeout that followed a committed task create, with no second create.

Acceptance against a live HubSpot portal has not been performed. HubSpot API references: [contacts](https://developers.hubspot.com/docs/api-reference/legacy/crm/objects/contacts/guide), [tasks](https://developers.hubspot.com/docs/api-reference/legacy/crm/activities/tasks/guide), [CRM search](https://developers.hubspot.com/docs/api-reference/legacy/crm/search-the-crm).
