"use strict";

const login = document.querySelector("#login");
const loginForm = document.querySelector("#login-form");
const workspace = document.querySelector("#workspace");
const nav = document.querySelector("#review-nav");
const notice = document.querySelector("#notice");
const signOut = document.querySelector("#sign-out");
let token = "";
let busy = false;

function announce(message, error = false) {
  notice.textContent = message;
  notice.hidden = !message;
  notice.dataset.error = String(error);
}

function setBusy(next) {
  busy = next;
  workspace.setAttribute("aria-busy", String(next));
  for (const button of document.querySelectorAll("#login-form button, #workspace button")) {
    button.disabled = next;
  }
}

function closeWorkspace() {
  token = "";
  workspace.replaceChildren();
  workspace.hidden = true;
  nav.hidden = true;
  signOut.hidden = true;
  login.hidden = false;
  loginForm.reset();
}

async function request(path, options = {}) {
  const response = await fetch(path, {
    ...options,
    cache: "no-store",
    headers: { ...options.headers, Authorization: `Bearer ${token}` },
  });
  if (response.status === 401) {
    closeWorkspace();
    throw new Error("Enter a valid review token to open the workspace.");
  }
  if (!response.ok) {
    const message = await response.json().catch(() => ({}));
    throw new Error(typeof message.detail === "string" ? message.detail : "The review request failed.");
  }
  return response;
}

function reviewPath(path, { leave, reviewId, version, revision } = {}) {
  const query = new URLSearchParams();
  if (leave) query.set("leave", leave);
  if (reviewId) query.set("review_id", reviewId);
  if (version) query.set("version", version);
  if (revision) query.set("revision", "true");
  return query.size ? `${path}?${query}` : path;
}

async function run(action) {
  if (busy) return;
  setBusy(true);
  announce("");
  try {
    await action();
  } catch (error) {
    announce(error.message || "The review request failed.", true);
  } finally {
    setBusy(false);
  }
}

async function showWorkspace(options = {}, focus = "#workspace-title") {
  const response = await request(reviewPath("/review/workspace", options));
  // The authenticated fragment is rendered by Jinja with autoescaping enabled.
  workspace.innerHTML = await response.text();
  login.hidden = true;
  loginForm.reset();
  workspace.hidden = false;
  nav.hidden = false;
  signOut.hidden = false;
  const location = options.reviewId ? `/?review=${encodeURIComponent(options.reviewId)}` : "/";
  window.history.replaceState(null, "", location);
  workspace.querySelector(focus)?.focus({ preventScroll: true });
}

loginForm.addEventListener("submit", (event) => {
  event.preventDefault();
  run(async () => {
    token = document.querySelector("#review-token").value.trim();
    const reviewId = new URLSearchParams(window.location.search).get("review");
    await showWorkspace({ reviewId });
  });
});

signOut.addEventListener("click", () => {
  if (busy) return;
  closeWorkspace();
  announce("");
  document.querySelector("#review-token").focus();
});

workspace.addEventListener("submit", (event) => {
  if (event.target.id !== "scenario-form") return;
  event.preventDefault();
  const leave = new FormData(event.target).get("leave");
  const { reviewId, version } = event.target.dataset;
  run(() => showWorkspace({ leave, reviewId, version, revision: Boolean(reviewId) }, leave ? "#scenario-result" : "#leave"));
});

workspace.addEventListener("click", (event) => {
  const issueLink = event.target.closest('a[href^="#ticket-"]');
  if (issueLink) {
    document.querySelector("#backlog").open = true;
    return;
  }
  const button = event.target.closest("button[data-action]");
  if (!button) return;
  const { action, leave, reviewId, version, revision } = button.dataset;
  if (action === "reset") run(() => showWorkspace({}, "#leave"));
  if (action === "new") run(() => showWorkspace());
  if (action === "cancel-revision") run(() => showWorkspace({ reviewId }, "#review-status"));
  if (action === "export") run(async () => {
    const response = await request(reviewPath("/review/export", { leave, reviewId, version, revision: revision === "true" }));
    const report = await response.text();
    const exportUrl = URL.createObjectURL(new Blob([report], { type: "application/json" }));
    const link = Object.assign(document.createElement("a"), {
      href: exportUrl, download: "itera-dry-run.json",
    });
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(exportUrl), 1000);
  });
  if (["save", "revise", "reject", "approve", "simulate", "reconcile"].includes(action)) run(async () => {
    let path = "/api/reviews";
    let payload;
    const headers = { "Content-Type": "application/json" };
    if (action === "save") {
      payload = JSON.parse(button.dataset.request);
    } else {
      path += `/${encodeURIComponent(reviewId)}`;
      payload = { version: Number(version) };
      if (action === "revise") payload.request = JSON.parse(button.dataset.request);
      if (action === "simulate") {
        const approved = await request(`${path}/approve`, { method: "POST", headers, body: JSON.stringify(payload) });
        const { authorization } = await approved.json();
        payload = { ...payload, authorization, dry_run: false };
      }
      path += `/${action === "simulate" ? "apply" : action}`;
    }
    const response = await request(path, {
      method: "POST",
      headers,
      body: JSON.stringify(payload),
    });
    const review = await response.json();
    await showWorkspace({ reviewId: review.review_id }, "#review-status");
    const messages = {
      reject: `Rejected review version ${review.version}.`,
      approve: `Approved review version ${review.version}.`,
      simulate: `Fixture execution recorded for version ${review.version}.`,
      reconcile: review.status === "applied" ? "Jira confirms the reviewed assignee." : "The Jira outcome is still unverified.",
    };
    announce(messages[action] || `Saved review version ${review.version}.`);
  });
});

nav.addEventListener("click", (event) => {
  const link = event.target.closest("a");
  if (!link) return;
  nav.querySelector("[aria-current]")?.removeAttribute("aria-current");
  link.setAttribute("aria-current", "location");
  if (link.hash === "#backlog") document.querySelector("#backlog").open = true;
});
