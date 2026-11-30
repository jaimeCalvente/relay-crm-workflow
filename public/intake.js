"use strict";

const form = $("intake-form");
let lastSubmission;
const example = {
  name: "Priya Nair",
  company: "Nair Interiors",
  email: "priya@nairinteriors.test",
  service: "systems_integration",
  budget: "1000-5000",
  timeline: "soon",
  current_tools: "Gmail, Google Sheets, Notion",
  details: "We’re a small interiors studio. Every website enquiry gets copied into a spreadsheet, then someone sets a follow-up reminder. When things get busy, leads slip through. We’d like to keep our current tools but stop moving the same information around.",
};

const requestedService = new URLSearchParams(location.search).get("service");
const applyService = () => {
  if (["workflow_review", "systems_integration", "custom_tools", "other"].includes(requestedService)) form.elements.service.value = requestedService;
};
applyService();

api("/api/intake/config").then(({ demo }) => {
  if (demo) {
    $("fill-example").disabled = false;
    return;
  }
  for (const element of document.querySelectorAll("[data-demo-only]")) element.hidden = true;
  $("email-label").textContent = "Work email";
  $("email-help").textContent = "We’ll use this address to follow up about your enquiry.";
  form.elements.email.placeholder = "";
  form.elements.email.autocomplete = "email";
}).catch(() => {});

$("fill-example").addEventListener("click", () => {
  Object.entries(example).forEach(([field, value]) => { form.elements[field].value = value; });
  applyService();
  feedback($("intake-status"), "");
  form.elements.name.focus();
});

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  const data = formData(form);
  const content = JSON.stringify(data);
  if (!lastSubmission || lastSubmission.content !== content) {
    lastSubmission = { content, key: crypto.randomUUID() };
  }
  const submit = event.submitter;
  submit.disabled = true;
  feedback($("intake-status"), "Submitting inquiry…");
  try {
    const receipt = await api("/api/intake", { method: "POST", data, key: lastSubmission.key });
    $("reference").textContent = receipt.reference;
    form.hidden = true;
    $("receipt").hidden = false;
    $("receipt-heading").focus();
  } catch (error) {
    feedback($("intake-status"), error.message, true);
  } finally {
    submit.disabled = false;
  }
});

$("new-inquiry").addEventListener("click", () => {
  form.reset();
  applyService();
  lastSubmission = undefined;
  feedback($("intake-status"), "");
  $("receipt").hidden = true;
  form.hidden = false;
  form.elements.name.focus();
});
