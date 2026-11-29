"use strict";

const $ = (id) => document.getElementById(id);
const html = (input) => String(input ?? "").replace(/[&<>"']/g, (char) => ({
  "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
}[char]));

async function api(path, { method = "GET", data, key } = {}) {
  const headers = { "X-Relay-Request": "1" };
  if (data !== undefined) headers["Content-Type"] = "application/json";
  if (key) headers["Idempotency-Key"] = key;
  const response = await fetch(path, {
    method,
    headers,
    body: data === undefined ? undefined : JSON.stringify(data),
  });
  const result = await response.json().catch(() => ({}));
  if (!response.ok) {
    const detail = Array.isArray(result.detail)
      ? result.detail.map((entry) => entry.loc.at(-1) + " — " + entry.msg).join(". ")
      : result.detail;
    const error = new Error(detail || "Relay is unavailable. Try again shortly.");
    error.status = response.status;
    throw error;
  }
  return result;
}

function feedback(element, message, error = false) {
  element.textContent = message;
  element.classList.toggle("error", error);
}

const formData = (form) => Object.fromEntries(new FormData(form));
