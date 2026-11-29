"use strict";

const STATUS = { new: "New", qualified: "Qualified", contacted: "Contacted", won: "Won", lost: "Lost" };
const SERVICE = { workflow_review: "Workflow consulting", systems_integration: "Connected systems", custom_tools: "Purpose-built software", website: "Website project", automation: "Workflow automation", other: "Other or unsure" };
const BUDGET = { unknown: "Still planning", "under-1000": "Under €1,000", "1000-5000": "€1,000–€5,000", "over-5000": "Over €5,000" };
const START = { soon: "Within 30 days", later: "1–3 months", unknown: "Flexible or unsure" };
const SEND = { draft: "Draft", sending: "Sending", accepted: "SMTP accepted", failed: "SMTP failed", unknown: "Outcome unknown" };
const FOLLOW_UP = { overdue: "Overdue", today: "Due today", upcoming: "Scheduled", unscheduled: "Unscheduled" };
const CRM = { pending: "CRM queued", contact: "Saving contact", task: "Saving follow-up", retry: "CRM retry needed", check: "Check CRM task", complete: "Synced" };
const MAILPIT = "http://127.0.0.1:8125";

let session;
let leads = [];
let current;
let view = "open";
let busy = false;
let approval;
let conflicted = false;
let publicDemo = false;
let deliveryTarget = "the local inbox";

const isClosed = (lead) => ["won", "lost"].includes(lead.status);
const isDue = (lead) => ["today", "overdue"].includes(lead.follow_up);
const reference = (lead) => "RL-" + String(lead.id).padStart(4, "0");
const calendarDate = (date) => new Date(date + "T12:00:00").toLocaleDateString(undefined, { month: "short", day: "numeric", year: "numeric" });
const timestamp = (stamp) => new Date(stamp).toLocaleString(undefined, { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
const stateLabel = (state, label) => `<span class="badge ${html(state)}">${html(label)}</span>`;
const initials = (name) => name.split(/\s+/).slice(0, 2).map((part) => part[0]).join("").toUpperCase();
const notify = (message, error = false) => feedback($("workspace-status"), message, error);

function startOver() {
  const button = document.createElement("button");
  button.type = "button";
  button.className = "text-button";
  button.textContent = "Start over";
  button.addEventListener("click", async () => {
    button.disabled = true;
    try {
      await api("/api/demo/reset", { method: "POST" });
      location.reload();
    } catch (error) {
      button.disabled = false;
      notify(error.message, true);
    }
  });
  return button;
}

api("/api/intake/config").then(({ demo, public_demo: isPublic, sandbox_hours: hours }) => {
  if (isPublic) {
    publicDemo = true;
    deliveryTarget = "the demo outbox";
    SEND.accepted = "Saved to outbox";
    for (const link of document.querySelectorAll("[data-mailpit]")) link.hidden = true;
    $("approve-target").textContent = "The saved reply goes to this demo's outbox. No real email is sent.";
    $("crm-mode").replaceChildren(
      `Public demo · Your own private copy, cleared after ${hours} hours · CRM simulated · Replies stay in an on-screen outbox · `,
      startOver(),
    );
    if (current) renderDetail();
    return;
  }
  if (demo) return;
  for (const element of document.querySelectorAll("[data-demo-only]")) element.hidden = true;
  $("crm-mode").textContent = "HubSpot contact and follow-up sync";
}).catch(() => {});

function gate() {
  session = undefined;
  current = undefined;
  leads = [];
  $("staff-nav").hidden = true;
  $("workspace").hidden = true;
  $("startup").hidden = true;
  $("gate").hidden = false;
  $("detail").innerHTML = '<div class="panel empty">Select an enquiry to review it.</div>';
  $("queue-list").replaceChildren();
}

function openWorkspace(user) {
  session = user;
  $("gate").hidden = true;
  $("startup").hidden = true;
  $("workspace").hidden = false;
  $("staff-nav").hidden = false;
  $("staff-name").textContent = session.name;
  $("owner-filter").querySelectorAll("option[data-owner]").forEach((option) => option.remove());
  for (const [id, name] of Object.entries(session.roster)) {
    const option = new Option(name, id);
    option.dataset.owner = "true";
    $("owner-filter").add(option);
  }
}

function visibleQueue() {
  const needle = $("search").value.trim().toLowerCase();
  const owner = $("owner-filter").value;
  const matches = leads.filter((lead) =>
    (view === "closed" ? isClosed(lead) : !isClosed(lead)) &&
    (view !== "due" || isDue(lead)) &&
    (!owner || owner === (lead.owner || "unassigned")) &&
    (!needle || [lead.name, lead.company, lead.email, reference(lead)].join(" ").toLowerCase().includes(needle))
  );
  if ($("sort").value === "follow-up") {
    matches.sort((a, b) => (a.due_on || "9999").localeCompare(b.due_on || "9999"));
  }
  return matches;
}

function renderQueue() {
  const matches = visibleQueue();
  $("count").textContent = matches.length;
  $("due-count").textContent = leads.filter(isDue).length;
  for (const button of document.querySelectorAll("[data-view]")) button.setAttribute("aria-pressed", button.dataset.view === view);
  $("queue-list").innerHTML = matches.length ? matches.map((lead) => {
    const badges = [];
    if (isDue(lead)) badges.push(stateLabel(lead.follow_up, FOLLOW_UP[lead.follow_up]));
    if (["failed", "unknown"].includes(lead.delivery_state)) badges.push(stateLabel(lead.delivery_state, SEND[lead.delivery_state]));
    if (["pending", "retry", "check"].includes(lead.crm?.state)) badges.push(stateLabel("failed", CRM[lead.crm.state]));
    return `
    <button class="queue-row" type="button" data-lead="${lead.id}" ${lead.id === current?.id ? 'aria-current="true"' : ""}>
      <span class="row-top"><strong>${html(lead.company)}</strong><span class="record-ref">${html(reference(lead))}</span></span>
      <span class="queue-contact">${html(lead.name)}</span><span class="queue-service">${html(SERVICE[lead.service] || lead.service)}</span>
      <span class="row-bottom"><span>${html(STATUS[lead.status])}</span><span>${html(lead.owner ? session.roster[lead.owner] : "Unassigned")}</span></span>
      ${badges.length ? `<span class="queue-states">${badges.join("")}</span>` : ""}
    </button>`;
  }).join("") : '<p class="empty">No enquiries match these filters.</p>';
}

function assignmentMarkup(lead, locked) {
  const options = Object.entries(session.roster).map(([id, name]) => `<option value="${html(id)}" ${id === lead.owner ? "selected" : ""}>${html(name)}</option>`).join("");
  return `<section class="context-section next-step" aria-labelledby="follow-up">
    <p class="eyebrow" id="follow-up">Next step</p><h3>${html(lead.next_action || (isClosed(lead) ? "Conversation closed" : "Agree on the next action"))}</h3>
    <dl class="assignment-summary"><dt>Owner</dt><dd>${html(lead.owner ? session.roster[lead.owner] : "Unassigned")}</dd><dt>Follow up</dt><dd>${lead.due_on ? html(calendarDate(lead.due_on)) : "Not scheduled"}</dd></dl>
    ${!isClosed(lead) ? stateLabel(lead.follow_up, FOLLOW_UP[lead.follow_up]) : ""}
    <details class="assignment-editor" ${!lead.owner && !locked ? "open" : ""}><summary>${locked ? "View assignment" : "Edit next step"}</summary>
    ${lead.crm ? '<p class="muted">These edits apply to the staff desk. Update the CRM follow-up in the CRM.</p>' : ""}
    <form id="assignment-form"><fieldset ${locked ? "disabled" : ""}>
    <label>Next action<input name="next_action" value="${html(lead.next_action || "")}" maxlength="300" placeholder="Confirm the enquiry workflow"></label>
    <label>Owner<select name="owner" required><option value="">Select owner</option>${options}</select></label>
    <label>Follow-up date<input name="due_on" type="date" value="${html(lead.due_on || "")}" required></label>
    ${!locked ? '<button class="secondary" type="submit">Save next step</button>' : ""}</fieldset></form></details></section>`;
}

function crmMarkup(job) {
  if (!job) return "";
  const checking = job.state === "check";
  return `<section class="detail-section crm-panel" aria-labelledby="crm-title">
    <div class="lineup"><h3 id="crm-title">${job.mode === "local" ? "HubSpot workflow · Local demo" : "HubSpot workflow"}</h3>
    ${stateLabel(job.state === "complete" ? "accepted" : "draft", CRM[job.state])}</div>
    <p>${html(job.detail)}</p>
    <dl><dt>Due</dt><dd>${html(timestamp(job.due_at))}</dd>
    ${job.owner_id ? `<dt>Routing owner</dt><dd>${html(job.mode === "local" ? "Claire Dunne" : job.owner_id)}</dd>` : ""}
    ${job.contact_id ? `<dt>Contact ID</dt><dd>${html(job.contact_id)}</dd>` : ""}
    ${job.task_id ? `<dt>Task ID</dt><dd>${html(job.task_id)}</dd>` : ""}
    <dt>Attempts</dt><dd>${html(job.attempts)}</dd></dl>
    ${checking ? `<p class="muted">Look up the existing task using <code>${html(job.reference)}</code>.</p>` : ""}
    ${job.can_sync ? `<button class="secondary" id="crm-sync" type="button">${checking ? "Check for existing task" : "Retry CRM sync"}</button>` : ""}
    </section>`;
}

function replyMarkup(lead, locked) {
  if (!lead.can_approve_email && !lead.delivery) return "";
  if (lead.delivery) {
    const delivery = lead.delivery;
    const last = delivery.attempts.at(-1);
    return `
      <section class="detail-section" aria-labelledby="reply-title">
        <div class="lineup"><h3 id="reply-title">Approved reply</h3>${stateLabel(lead.delivery_state, SEND[lead.delivery_state])}</div>
        <div class="reply-meta">To ${html(delivery.recipient)} · Approved by ${html(delivery.approved_by)}</div>
        <div class="reply-preview"><strong>${html(delivery.subject)}</strong><p>${html(delivery.body)}</p></div>
        <div class="delivery-notice ${html(lead.delivery_state)}"><strong>${html(last?.detail || "No SMTP result was recorded.")}</strong>
          ${lead.delivery_state === "accepted" ? (publicDemo ? "<p>Nothing was emailed. This copy stays in your demo sandbox.</p>" : "<p>Acceptance confirms the local server took the email. Read status is unavailable.</p>") : ""}
          ${lead.delivery_state === "unknown" ? "<p>Sending again could create a duplicate. Retry is disabled for this attempt.</p>" : ""}
          ${lead.delivery_state === "failed" && !lead.can_retry ? "<p>The retry limit has been reached.</p>" : ""}
        </div>
        <div class="actions">
          ${publicDemo ? "" : `<a class="secondary button" href="${MAILPIT}" target="_blank" rel="noopener">Open Mailpit</a>`}
          ${lead.can_retry && !locked ? '<button class="primary" id="retry" type="button">Retry approved reply</button>' : ""}
        </div>
        <details class="attempts" ${lead.delivery_state !== "accepted" ? "open" : ""}>
          <summary>Delivery attempts (${delivery.attempts.length})</summary>
          <p class="muted message-id">Message-ID <code>${html(delivery.message_id)}</code></p>
          <ol>
            ${delivery.attempts.map((attempt) => `
              <li><div class="lineup"><strong>${html(SEND[attempt.state])}</strong>
                <time>${html(timestamp(attempt.finished_at || attempt.started_at * 1000))}</time></div>
                <p>${html(attempt.detail)}</p></li>`).join("")}
          </ol>
        </details>
      </section>`;
  }
  const approvalReady = lead.owner && lead.due_on;
  return `
    <section class="detail-section" aria-labelledby="reply-title">
      <div class="lineup"><h3 id="reply-title">Your reply</h3>${stateLabel("draft", "Draft · Not sent")}</div>
      <p class="reply-meta">To ${html(lead.email)} · Prepared from a service template</p>
      <form id="draft-form">
        <fieldset ${locked ? "disabled" : ""}>
          <label>Subject<input name="subject" value="${html(lead.subject)}" minlength="3" maxlength="120" required></label>
          <label>Message<textarea name="body" rows="7" minlength="8" maxlength="4000" required>${html(lead.reply)}</textarea></label>
          ${!locked ? `<div class="actions"><button class="secondary" type="submit">Save draft</button>
            <button type="button" class="primary" id="approve" ${approvalReady ? "" : "disabled"}>Approve and send</button></div>
            <p class="muted" id="approval-hint">${approvalReady ? `Approval sends the saved reply to ${deliveryTarget}.` : "Save an owner and follow-up date to enable approval."}</p>` : ""}
        </fieldset>
      </form>
    </section>`;
}

function renderDetail() {
  const lead = current;
  conflicted = false;
  if (!lead) { $("detail").innerHTML = '<p class="empty">Select an enquiry to review it.</p>'; return; }
  const closed = isClosed(lead);
  const locked = closed || lead.delivery_state === "sending";
  const related = lead.related.length ? `<details class="related"><summary>Related enquiries (${lead.related.length})</summary>${lead.related.map(item => `<button type="button" class="text-button" data-related="${item.id}">${html(SERVICE[item.service])} · ${html(reference(item))}</button>`).join("")}</details>` : "";
  $("detail").innerHTML = `<article class="record" aria-labelledby="lead-heading">
    <header class="record-head"><div><p class="eyebrow">Enquiry ${html(reference(lead))}</p><h2 id="lead-heading" tabindex="-1">${html(lead.company)}</h2><p class="contact-line">${html(lead.name)} <span>·</span> ${html(lead.email)}</p></div>${stateLabel(lead.status, STATUS[lead.status])}</header>
    <div class="record-grid"><div class="conversation"><section class="brief-message" aria-labelledby="brief-title"><div class="message-label"><span class="mini-avatar" aria-hidden="true">${html(initials(lead.name))}</span><strong>${html(lead.name)}</strong><time datetime="${html(lead.created_at)}">${html(timestamp(lead.created_at))}</time></div><h3 id="brief-title">Where work gets stuck</h3><p class="brief-details">${html(lead.details)}</p><p class="submitted-via">Submitted via the website enquiry form</p></section>${crmMarkup(lead.crm)}${replyMarkup(lead, locked)}</div>
    <aside class="context-panel" aria-label="Enquiry context">${assignmentMarkup(lead, locked)}
    <section class="context-section"><h3 class="eyebrow">The brief</h3><dl class="brief-fields"><dt>Service</dt><dd>${html(SERVICE[lead.service] || lead.service)}</dd><dt>Working budget</dt><dd>${html(BUDGET[lead.budget])}</dd><dt>Ideal start</dt><dd>${html(START[lead.timeline])}</dd><dt>Current tools</dt><dd>${html(lead.current_tools || "Not specified")}</dd></dl>${related}</section>
    <details class="context-section qualification"><summary>Qualification · ${html(lead.priority)}</summary><p>${html(lead.rule)}</p><p class="muted">Rule-based routing, reviewed by staff.</p></details>
    <details class="context-section activity"><summary>Activity (${lead.events.length})</summary><ol class="timeline">${lead.events.map(event => `<li><strong>${html(event.kind)}</strong><time datetime="${html(event.created_at)}">${html(timestamp(event.created_at))}</time><p>${html(event.detail)}</p><span class="muted">${html(event.actor)}</span></li>`).join("")}</ol></details>
    ${!locked ? `<details class="context-section outcome"><summary>Record an outcome</summary><form id="outcome-form"><label>Outcome<select name="status" required><option value="">Select outcome</option>${lead.status === "contacted" ? '<option value="won">Won</option>' : ""}<option value="lost">Lost</option></select></label><label>Reason<textarea name="note" rows="3" minlength="3" maxlength="500" required></textarea></label><button class="secondary" type="submit">Close enquiry</button></form></details>` : `<section class="context-section"><p class="eyebrow">${closed ? "Outcome" : "Delivery"}</p><p>${html(closed ? STATUS[lead.status] : SEND[lead.delivery_state])}</p></section>`}
    </aside></div></article>`;
  $("draft-form")?.addEventListener("input", updateApproval);
  $("assignment-form")?.addEventListener("input", updateApproval);
}

function updateApproval() {
  const button = $("approve");
  if (!button) return;
  const unsaved = dirtyDraft() || dirtyAssignment();
  button.disabled = unsaved || !current.owner || !current.due_on;
  $("approval-hint").textContent = unsaved ? "Save your draft and next-step changes before approving." : current.owner && current.due_on ? `Approval sends the saved reply to ${deliveryTarget}.` : "Save an owner and follow-up date to enable approval.";
}

function dirtyDraft() {
  const form = $("draft-form");
  if (!form || !current || form.elements.subject.disabled) return false;
  return form.elements.subject.value !== current.subject || form.elements.body.value.replace(/\r\n/g, "\n") !== current.reply;
}

function dirtyAssignment() {
  const form = $("assignment-form");
  if (!form || !current || form.elements.owner.disabled) return false;
  return form.elements.owner.value !== (current.owner || "") || form.elements.due_on.value !== (current.due_on || "") || form.elements.next_action.value !== (current.next_action || "");
}

async function refresh(selectId = current?.id) {
  ({ leads } = await api("/api/leads"));
  const id = selectId || visibleQueue()[0]?.id;
  current = id ? await api("/api/leads/" + id) : undefined;
  renderQueue();
  renderDetail();
}

async function selectLead(id) {
  if (busy) return;
  if (current?.id === id) {
    if (window.matchMedia("(max-width: 820px)").matches) $("detail").scrollIntoView({ block: "start" });
    return;
  }
  if ((dirtyDraft() || dirtyAssignment()) && !window.confirm("Discard unsaved changes to this inquiry?")) return;
  busy = true;
  try {
    const lead = await api("/api/leads/" + id);
    current = lead;
    renderQueue();
    renderDetail();
    notify("");
    $("lead-heading").focus({ preventScroll: true });
    if (window.matchMedia("(max-width: 820px)").matches) $("detail").scrollIntoView({ block: "start" });
  } catch (error) {
    handleError(error);
  } finally {
    busy = false;
  }
}

function handleError(error) {
  if (error.status === 401) {
    gate();
    feedback($("login-status"), error.message, true);
  } else {
    if (error.status === 409 && error.message.includes("another tab")) conflicted = true;
    notify(error.message, true);
  }
}

function syncQueue(lead) {
  const index = leads.findIndex((item) => item.id === lead.id);
  if (index >= 0) leads[index] = lead;
}

async function change(target, action, method, values, pendingMessage, doneMessage) {
  if (busy || !current) return;
  if (conflicted) {
    notify("Refresh the inbox to load the latest inquiry before saving.", true);
    return;
  }
  const id = current.id;
  const version = current.version;
  const keepDraft = ["assignment", "crm-sync"].includes(action) && dirtyDraft() ? formData($("draft-form")) : undefined;
  const keepAssignment = ["draft", "crm-sync"].includes(action) && dirtyAssignment() ? formData($("assignment-form")) : undefined;
  busy = true;
  target.disabled = true;
  notify(pendingMessage);
  try {
    current = await api(`/api/leads/${id}/${action}`, { method, data: { ...values, version } });
    syncQueue(current);
    renderQueue();
    renderDetail();
    if (keepDraft) {
      const form = $("draft-form");
      form.elements.subject.value = keepDraft.subject;
      form.elements.body.value = keepDraft.body;
      form.dispatchEvent(new Event("input"));
    }
    if (keepAssignment) {
      const form = $("assignment-form");
      form.elements.owner.value = keepAssignment.owner;
      form.elements.due_on.value = keepAssignment.due_on;
      form.elements.next_action.value = keepAssignment.next_action;
      form.closest("details").open = true;
      updateApproval();
    }
    const delivery = action === "approve" || action === "retry";
    if (delivery) {
      notify(current.delivery.attempts.at(-1).detail, current.delivery_state !== "accepted");
    } else if (action === "crm-sync") {
      notify(current.crm.detail, current.crm.state !== "complete");
    } else {
      notify(doneMessage);
    }
  } catch (error) {
    handleError(error);
  } finally {
    target.disabled = false;
    busy = false;
  }
}

$("queue-list").addEventListener("click", (event) => {
  const button = event.target.closest("button[data-lead]");
  if (button) selectLead(Number(button.dataset.lead));
});

for (const button of document.querySelectorAll("[data-view]")) {
  button.addEventListener("click", () => {
    view = button.dataset.view;
    renderQueue();
    button.focus();
  });
}

$("search").addEventListener("input", renderQueue);
$("owner-filter").addEventListener("change", renderQueue);
$("sort").addEventListener("change", renderQueue);

$("refresh").addEventListener("click", async () => {
  if (busy) return;
  if ((dirtyDraft() || dirtyAssignment()) && !window.confirm("Refresh and discard unsaved changes?")) return;
  busy = true;
  try {
    await refresh();
    notify("Inbox refreshed.");
  } catch (error) {
    handleError(error);
  } finally {
    busy = false;
  }
});

$("detail").addEventListener("submit", (event) => {
  event.preventDefault();
  const form = event.target;
  if (form.id === "assignment-form") {
    change(event.submitter, "assignment", "PATCH", formData(form), "Saving next step…", "Next step saved.");
  } else if (form.id === "draft-form") {
    change(event.submitter, "draft", "PATCH", formData(form), "Saving draft…", "Draft saved for approval.");
  } else if (form.id === "outcome-form") {
    if ((dirtyDraft() || dirtyAssignment()) && !window.confirm("Close the inquiry and discard unsaved changes?")) return;
    change(event.submitter, "outcome", "PATCH", formData(form), "Closing inquiry…", "Inquiry closed.");
  }
});

$("detail").addEventListener("click", (event) => {
  const button = event.target.closest("button");
  if (!button || busy) return;
  if (button.dataset.related) selectLead(Number(button.dataset.related));
  if (button.id === "crm-sync") change(button, "crm-sync", "POST", {}, "Checking CRM sync…");
  if (button.id === "approve" || button.id === "retry") {
    if (dirtyAssignment()) {
      notify("Save the updated follow-up before sending.", true);
      return;
    }
    approval = { button, id: current.id, action: button.id };
    const retry = button.id === "retry";
    $("approval-title").textContent = retry ? "Retry the approved reply?" : "Approve this reply?";
    $("approval-confirm").textContent = retry ? "Retry send" : "Approve and send";
    $("approve-copy").textContent = "To " + current.email + " · " + current.subject;
    $("approval").returnValue = "cancel";
    $("approval").showModal();
  }
});

$("approval").addEventListener("close", () => {
  if ($("approval").returnValue === "confirm" && approval?.id === current?.id) {
    change(approval.button, approval.action, "POST", {}, publicDemo ? "Saving to the demo outbox…" : "Sending to the local SMTP inbox…");
  }
  approval = undefined;
});

$("sign-out").addEventListener("click", async () => {
  if (busy) return;
  if ((dirtyDraft() || dirtyAssignment()) && !window.confirm("Sign out and discard unsaved changes?")) return;
  try {
    await api("/api/logout", { method: "POST" });
    feedback($("login-status"), "");
    gate();
  } catch (error) {
    handleError(error);
  }
});

$("login-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const button = event.submitter;
  button.disabled = true;
  feedback($("login-status"), "Signing in…");
  try {
    const user = await api("/api/login", { method: "POST", data: formData(event.target) });
    event.target.reset();
    openWorkspace(user);
    await refresh();
    notify("");
  } catch (error) {
    if (session) handleError(error);
    else feedback($("login-status"), error.message, true);
  } finally {
    button.disabled = false;
  }
});

(async () => {
  try {
    openWorkspace(await api("/api/session"));
    await refresh();
  } catch (error) {
    if (!session) {
      gate();
      if (error.status !== 401) feedback($("login-status"), error.message, true);
    } else handleError(error);
  }
})();

window.addEventListener("beforeunload", (event) => {
  if (dirtyDraft() || dirtyAssignment()) { event.preventDefault(); event.returnValue = ""; }
});
