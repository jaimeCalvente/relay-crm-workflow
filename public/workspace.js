"use strict";

const STATUS = { new: "New", qualified: "Qualified", contacted: "Contacted", won: "Won", lost: "Lost" };
const SERVICE = { workflow_review: "Workflow consulting", systems_integration: "Connected systems", custom_tools: "Purpose-built software", website: "Website project", automation: "Workflow automation", other: "Other or unsure" };
const BUDGET = { unknown: "Still planning", "under-1000": "Under €1,000", "1000-5000": "€1,000–€5,000", "over-5000": "Over €5,000" };
const START = { soon: "Within 30 days", later: "1–3 months", unknown: "Flexible or unsure" };
const SEND = { draft: "Draft", sending: "Sending", accepted: "SMTP accepted", failed: "SMTP failed", unknown: "Outcome unknown" };
const FOLLOW_UP = { overdue: "Overdue", today: "Due today", upcoming: "Scheduled", unscheduled: "Unscheduled" };
const CRM = { pending: "CRM queued", contact: "Saving contact", task: "Saving follow-up", retry: "CRM retry needed", check: "Check CRM task", complete: "Synced" };
const CRM_TONE = { pending: "wait", contact: "wait", task: "wait", retry: "bad", check: "warn", complete: "ok" };
const MAILPIT = "http://127.0.0.1:8125";
const NARROW = "(max-width: 860px)";

let session;
let leads = [];
let current;
let view = "open";
let busy = false;
let approval;
let conflicted = false;
let publicDemo = false;
let deliveryTarget = "the local inbox";
let toastTimer;

const isClosed = (lead) => ["won", "lost"].includes(lead.status);
const isDue = (lead) => ["today", "overdue"].includes(lead.follow_up);
const reference = (lead) => "RL-" + String(lead.id).padStart(4, "0");
const calendarDate = (date) => new Date(date + "T12:00:00").toLocaleDateString(undefined, { month: "short", day: "numeric", year: "numeric" });
const timestamp = (stamp) => new Date(stamp).toLocaleString(undefined, { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
const initials = (name) => name.split(/\s+/).slice(0, 2).map((part) => part[0]).join("").toUpperCase();
const ownerName = (lead) => lead.owner ? session.roster[lead.owner] : "Unassigned";

function listTime(stamp) {
  const date = new Date(stamp);
  return date.toDateString() === new Date().toDateString()
    ? date.toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" })
    : date.toLocaleDateString(undefined, { month: "short", day: "numeric" });
}

function notify(message, error = false) {
  clearTimeout(toastTimer);
  feedback($("workspace-status"), message, error);
  // Confirmations clear after a few seconds; errors and in-progress messages stay until replaced.
  if (message && !error && !message.endsWith("…")) toastTimer = setTimeout(() => feedback($("workspace-status"), ""), 5000);
}

function showPane(pane) {
  $("workspace").dataset.pane = pane;
}

function startOver() {
  const button = document.createElement("button");
  button.type = "button";
  button.className = "link-button";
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
      `Public demo: this is your own private copy, cleared after ${hours} hours. The CRM is simulated and replies stay in an on-screen outbox. `,
      startOver(),
    );
    if (current) renderDetail();
    return;
  }
  if (demo) return;
  for (const element of document.querySelectorAll("[data-demo-only]")) element.hidden = true;
  $("crm-mode").hidden = true;
}).catch(() => {});

function gate() {
  session = undefined;
  current = undefined;
  leads = [];
  $("staff-nav").hidden = true;
  $("workspace").hidden = true;
  $("startup").hidden = true;
  $("gate").hidden = false;
  $("detail").innerHTML = '<p class="empty">Select an enquiry to read it.</p>';
  $("queue-list").replaceChildren();
  showPane("list");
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

function rowFlags(lead) {
  const flags = [];
  if (isDue(lead)) flags.push([lead.follow_up === "overdue" ? "bad" : "warn", FOLLOW_UP[lead.follow_up]]);
  if (["failed", "unknown"].includes(lead.delivery_state)) flags.push(["bad", "Reply: " + SEND[lead.delivery_state]]);
  if (["pending", "retry", "check"].includes(lead.crm?.state)) flags.push([CRM_TONE[lead.crm.state], CRM[lead.crm.state]]);
  return flags.map(([tone, label]) => `<span class="flag ${tone}">${html(label)}</span>`).join("");
}

function renderQueue() {
  const matches = visibleQueue();
  $("count").textContent = matches.length === 1 ? "1 enquiry" : matches.length + " enquiries";
  $("due-count").textContent = leads.filter(isDue).length || "";
  for (const button of document.querySelectorAll("[data-view]")) button.setAttribute("aria-pressed", button.dataset.view === view);
  $("queue-list").innerHTML = matches.length ? matches.map((lead) => {
    const snippet = lead.next_action || `${SERVICE[lead.service] || lead.service}, ${(BUDGET[lead.budget] || "").toLowerCase()}`;
    const flags = rowFlags(lead);
    const owner = lead.owner ? session.roster[lead.owner] : "";
    const fresh = lead.status === "new" ? '<span class="new-dot" title="New"><span class="sr-only">New: </span></span>' : "";
    return `
    <button class="queue-row" type="button" data-lead="${lead.id}" ${lead.id === current?.id ? 'aria-current="true"' : ""}>
      <span class="row-line"><span class="row-name">${fresh}${html(lead.name)}</span><time class="row-time" datetime="${html(lead.created_at)}">${html(listTime(lead.created_at))}</time></span>
      <span class="row-line"><span class="row-company">${html(lead.company)}</span>${owner ? `<span class="row-owner" title="Owner: ${html(owner)}"><span class="sr-only">Owner </span>${html(initials(owner))}</span>` : '<span class="row-owner none">Unassigned</span>'}</span>
      <span class="row-snippet">${html(snippet)}</span>
      ${flags ? `<span class="row-flags">${flags}</span>` : ""}
    </button>`;
  }).join("") : '<p class="empty">No enquiries match these filters.</p>';
}

function fields(rows) {
  return `<dl class="fields">${rows.filter(Boolean).map(([label, value, cls = ""]) => `<dt>${html(label)}</dt><dd class="${cls}">${value}</dd>`).join("")}</dl>`;
}

function nextStepMarkup(lead, locked) {
  const options = Object.entries(session.roster).map(([id, name]) => `<option value="${html(id)}" ${id === lead.owner ? "selected" : ""}>${html(name)}</option>`).join("");
  const dueNote = !isClosed(lead) && isDue(lead) ? `<span class="due ${lead.follow_up}">${html(FOLLOW_UP[lead.follow_up])}</span>` : "";
  return `<section class="side-group" aria-labelledby="follow-up">
    <h3 id="follow-up">Next step</h3>
    <p class="next-action">${html(lead.next_action || (isClosed(lead) ? "Conversation closed" : "Agree on the next action"))}</p>
    ${fields([
      ["Owner", html(ownerName(lead)), lead.owner ? "" : "quiet"],
      ["Follow-up", (lead.due_on ? `<span class="num">${html(calendarDate(lead.due_on))}</span>` : "Not scheduled") + dueNote, lead.due_on ? "" : "quiet"],
    ])}
    <details class="editor" ${!lead.owner && !locked ? "open" : ""}><summary>${locked ? "View assignment" : "Edit next step"}</summary>
    <form id="assignment-form"><fieldset ${locked ? "disabled" : ""}>
    <label>Next action<input name="next_action" value="${html(lead.next_action || "")}" maxlength="300" placeholder="Confirm the enquiry workflow"></label>
    <label>Owner<select name="owner" required><option value="">Select owner</option>${options}</select></label>
    <label>Follow-up date<input name="due_on" type="date" value="${html(lead.due_on || "")}" required></label>
    ${lead.crm ? '<p class="hint">Changes here stay in Relay. Update the CRM task in the CRM.</p>' : ""}
    ${!locked ? '<button class="button" type="submit">Save next step</button>' : ""}</fieldset></form></details>
  </section>`;
}

function crmMarkup(job) {
  if (!job) {
    return `<section class="side-group" aria-labelledby="crm-title"><h3 id="crm-title">CRM</h3>
      <p class="sync-line none"><span class="dot" aria-hidden="true"></span>No CRM sync for this enquiry</p></section>`;
  }
  const checking = job.state === "check";
  const tone = CRM_TONE[job.state];
  return `<section class="side-group" aria-labelledby="crm-title">
    <h3 id="crm-title">CRM <span class="group-note">${job.mode === "local" ? "HubSpot workflow, local simulator" : "HubSpot"}</span></h3>
    <p class="sync-line ${tone}"><span class="dot" aria-hidden="true"></span>${html(CRM[job.state])}</p>
    ${fields([
      ["Contact", job.contact_id ? html(job.contact_id) : "Not created yet", job.contact_id ? "num" : "quiet"],
      ["Task", job.task_id ? html(job.task_id) : "Not created yet", job.task_id ? "num" : "quiet"],
      job.owner_id && ["Owner", html(job.mode === "local" ? "Claire Dunne" : job.owner_id)],
      ["Follow-up", html(timestamp(job.due_at)), "num"],
      ["Attempts", html(job.attempts), "num"],
      ["Last result", html(job.detail)],
    ])}
    ${checking ? `<p class="hint">Look up the existing task using <span class="num">${html(job.reference)}</span>.</p>` : ""}
    ${job.can_sync ? `<button class="button" id="crm-sync" type="button">${checking ? "Check for existing task" : "Retry CRM sync"}</button>` : ""}
  </section>`;
}

function briefMarkup(lead) {
  const related = lead.related.length
    ? `<div class="related"><h4>Other enquiries from this contact</h4>${lead.related.map((item) => `<button type="button" class="link-button" data-related="${item.id}"><span class="num">${html(reference(item))}</span> ${html(SERVICE[item.service] || item.service)}</button>`).join("")}</div>`
    : "";
  return `<section class="side-group" aria-labelledby="brief-title">
    <h3 id="brief-title">Enquiry</h3>
    ${fields([
      ["Reference", html(reference(lead)), "num"],
      ["Received", html(timestamp(lead.created_at)), "num"],
      ["Service", html(SERVICE[lead.service] || lead.service)],
      ["Budget", html(BUDGET[lead.budget])],
      ["Ideal start", html(START[lead.timeline])],
      ["Current tools", html(lead.current_tools || "Not specified"), lead.current_tools ? "" : "quiet"],
      ["Priority", `${html(lead.priority)}<span class="rule">${html(lead.rule)}</span>`],
    ])}
    ${related}
  </section>`;
}

function messageHead(avatar, who, note, stamp, avatarClass = "") {
  return `<div class="message-head"><span class="avatar ${avatarClass}" aria-hidden="true">${html(avatar)}</span>
    <div class="message-who">${who}<span class="message-note">${note}</span></div>
    ${stamp ? `<time class="num" datetime="${html(stamp)}">${html(timestamp(stamp))}</time>` : ""}</div>`;
}

function deliveredMarkup(lead, locked) {
  const delivery = lead.delivery;
  const last = delivery.attempts.at(-1);
  const state = lead.delivery_state;
  const tone = state === "accepted" ? "ok" : state === "sending" ? "wait" : "bad";
  const canRetry = lead.can_retry && !locked;
  return `<article class="message outbound" aria-labelledby="reply-title">
    ${messageHead("RS", '<h3 id="reply-title">Approved reply</h3>', `To ${html(delivery.recipient)}, approved by ${html(delivery.approved_by)}`, delivery.approved_at, "studio")}
    <p class="message-subject">${html(delivery.subject)}</p>
    <p class="message-body">${html(delivery.body)}</p>
    <div class="delivery">
      <p class="sync-line ${tone}"><span class="dot" aria-hidden="true"></span>${html(SEND[state])}</p>
      <p class="delivery-detail">${html(last?.detail || "No SMTP result was recorded.")}</p>
      ${state === "accepted" && !publicDemo ? '<p class="hint">SMTP acceptance means the local server took the email. Read status is not available.</p>' : ""}
      ${state === "unknown" ? '<p class="hint">Sending again could create a duplicate, so retry is off for this attempt.</p>' : ""}
      ${state === "failed" && !lead.can_retry ? '<p class="hint">The retry limit has been reached.</p>' : ""}
      ${!publicDemo || canRetry ? `<div class="actions">
        ${publicDemo ? "" : `<a class="button" href="${MAILPIT}" target="_blank" rel="noopener">Open Mailpit</a>`}
        ${canRetry ? '<button class="button primary" id="retry" type="button">Retry approved reply</button>' : ""}
      </div>` : ""}
      <details class="attempts" ${state !== "accepted" ? "open" : ""}>
        <summary>Delivery attempts (${delivery.attempts.length})</summary>
        <p class="hint">Message-ID <span class="num break">${html(delivery.message_id)}</span></p>
        <ol>${delivery.attempts.map((attempt) => `
          <li><span class="attempt-state">${html(SEND[attempt.state])}</span>
            <time class="num">${html(timestamp(attempt.finished_at || attempt.started_at * 1000))}</time>
            <p>${html(attempt.detail)}</p></li>`).join("")}</ol>
      </details>
    </div>
  </article>`;
}

function composerMarkup(lead, locked) {
  const approvalReady = lead.owner && lead.due_on;
  return `<section class="composer" aria-labelledby="reply-title">
    <form id="draft-form"><fieldset ${locked ? "disabled" : ""}>
      <div class="composer-head"><h3 id="reply-title">Reply</h3><span class="composer-state">Draft, not sent</span></div>
      <div class="composer-row"><span class="composer-label">To</span><span class="composer-value">${html(lead.email)}</span></div>
      <label class="composer-row"><span class="composer-label">Subject</span><input name="subject" value="${html(lead.subject)}" minlength="3" maxlength="120" required></label>
      <label class="sr-only" for="reply-body">Message</label>
      <textarea id="reply-body" name="body" rows="8" minlength="8" maxlength="4000" required>${html(lead.reply)}</textarea>
      ${!locked ? `<div class="composer-foot"><p class="hint" id="approval-hint">${approvalReady ? `Approval sends the saved reply to ${deliveryTarget}.` : "Save an owner and follow-up date to enable approval."}</p>
        <div class="actions"><button class="button" type="submit">Save draft</button>
        <button type="button" class="button primary" id="approve" ${approvalReady ? "" : "disabled"}>Approve and send</button></div></div>` : ""}
    </fieldset></form>
  </section>`;
}

function outcomeMarkup(lead, locked, closed) {
  if (locked) {
    return `<section class="side-group"><h3>${closed ? "Outcome" : "Delivery"}</h3><p>${html(closed ? STATUS[lead.status] : SEND[lead.delivery_state])}</p></section>`;
  }
  return `<details class="side-group outcome"><summary>Record an outcome</summary><form id="outcome-form">
    <label>Outcome<select name="status" required><option value="">Select outcome</option>${lead.status === "contacted" ? '<option value="won">Won</option>' : ""}<option value="lost">Lost</option></select></label>
    <label>Reason<textarea name="note" rows="3" minlength="3" maxlength="500" required></textarea></label>
    <button class="button" type="submit">Close enquiry</button></form></details>`;
}

function renderDetail() {
  const lead = current;
  conflicted = false;
  if (!lead) { $("detail").innerHTML = '<p class="empty">Select an enquiry to read it.</p>'; return; }
  const closed = isClosed(lead);
  const locked = closed || lead.delivery_state === "sending";
  const reply = lead.delivery ? deliveredMarkup(lead, locked) : "";
  const composer = !lead.delivery && lead.can_approve_email ? composerMarkup(lead, locked) : "";
  $("detail").innerHTML = `<article class="conversation" aria-labelledby="lead-heading">
      <header class="conv-head">
        <button type="button" class="back-button" data-back>All enquiries</button>
        <div class="conv-title"><h2 id="lead-heading" tabindex="-1">${html(lead.company)}</h2>
          <p class="conv-contact">${html(lead.name)} <span class="conv-email">&lt;${html(lead.email)}&gt;</span></p></div>
        <p class="conv-status"><span class="num">${html(reference(lead))}</span><span class="status ${html(lead.status)}">${html(STATUS[lead.status])}</span></p>
      </header>
      <div class="thread">
        <article class="message inbound" aria-label="Enquiry from ${html(lead.name)}">
          ${messageHead(initials(lead.name), `<strong>${html(lead.name)}</strong>`, "Website enquiry form", lead.created_at)}
          <p class="message-body">${html(lead.details)}</p>
        </article>
        ${reply}
      </div>
      ${composer}
    </article>
    <aside class="side" aria-label="Enquiry details">
      ${nextStepMarkup(lead, locked)}
      ${crmMarkup(lead.crm)}
      ${briefMarkup(lead)}
      <details class="side-group activity"><summary>Activity (${lead.events.length})</summary><ol class="timeline">${lead.events.map((event) => `<li><span class="event-kind">${html(event.kind)}</span><time class="num" datetime="${html(event.created_at)}">${html(timestamp(event.created_at))}</time><p>${html(event.detail)}</p><span class="event-actor">${html(event.actor)}</span></li>`).join("")}</ol></details>
      ${outcomeMarkup(lead, locked, closed)}
    </aside>`;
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
    showPane("detail");
    if (window.matchMedia(NARROW).matches) window.scrollTo(0, 0);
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
    showPane("detail");
    if (window.matchMedia(NARROW).matches) window.scrollTo(0, 0);
    $("lead-heading").focus({ preventScroll: true });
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
  if (!button) return;
  if (button.hasAttribute("data-back")) {
    showPane("list");
    document.querySelector(`.queue-row[data-lead="${current?.id}"]`)?.focus();
    return;
  }
  if (busy) return;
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
    $("approve-copy").textContent = `“${current.subject}” to ${current.email}`;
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
    notify("");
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
