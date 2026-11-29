// Admin UI behaviour. A plain file (the CSP forbids inline scripts); every page
// works without it, this only makes it nicer.

const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

// ---- toasts ----------------------------------------------------------------
const toasts = document.querySelector(".toasts");
function dismiss(el) {
  el.classList.add("leaving");
  el.addEventListener("animationend", () => el.remove(), { once: true });
}
function toast(message, kind = "ok") {
  const el = document.createElement("div");
  el.className = `toast ${kind}`;
  el.textContent = message;
  toasts.append(el);
  setTimeout(() => dismiss(el), 4200);
}
for (const el of $$(".toast[data-autohide]")) setTimeout(() => dismiss(el), 4200);
for (const el of $$(".toast")) el.addEventListener("click", () => dismiss(el));

// ---- times -----------------------------------------------------------------
const rtf = new Intl.RelativeTimeFormat(undefined, { numeric: "auto" });
function relative(date) {
  const s = (date - Date.now()) / 1000;
  const a = Math.abs(s);
  if (a < 45) return "just now";
  if (a < 3600) return rtf.format(Math.round(s / 60), "minute");
  if (a < 86400) return rtf.format(Math.round(s / 3600), "hour");
  if (a < 7 * 86400) return rtf.format(Math.round(s / 86400), "day");
  return date.toLocaleDateString(undefined, { day: "numeric", month: "short", year: "numeric" });
}
function paintTimes() {
  for (const el of $$("time[data-ts]")) {
    const d = new Date(Number(el.dataset.ts) * 1000);
    el.dateTime = d.toISOString();
    el.title = d.toLocaleString();
    el.textContent = "relative" in el.dataset ? relative(d) : d.toLocaleString();
  }
}
paintTimes();
setInterval(paintTimes, 30000);

// ---- copy ------------------------------------------------------------------
for (const btn of $$("[data-copy]")) {
  btn.addEventListener("click", async (e) => {
    e.preventDefault();
    const code = btn.closest(".copyline")?.querySelector("code");
    if (!code) return;
    try {
      await navigator.clipboard.writeText(code.textContent.trim());
      toast("Copied to the clipboard.");
    } catch {
      getSelection().selectAllChildren(code); // http on another host: copy by hand
      toast("Selected: press Ctrl+C to copy.", "warn");
    }
  });
}

// ---- forms -----------------------------------------------------------------
for (const form of $$("form[data-confirm]")) {
  form.addEventListener("submit", (e) => {
    if (!confirm(form.dataset.confirm)) e.preventDefault();
  });
}
// Buttons that start slow work (sending through the browser) show a spinner.
for (const btn of $$("button[data-busy]")) {
  const form = btn.form;
  form?.addEventListener("submit", () => {
    for (const b of $$("button[data-busy]", btn.closest(".decision") || form)) b.disabled = true;
    btn.setAttribute("aria-busy", "true");
  });
}

async function post(form, extra) {
  const body = new FormData(form);
  for (const [k, v] of Object.entries(extra || {})) body.set(k, v);
  const resp = await fetch(form.action, { method: "POST", body, redirect: "follow" });
  return [resp.ok, resp.ok ? form.dataset.done || "Saved." : (await resp.text()).slice(0, 200)];
}
// Switches save on their own, without reloading the page.
for (const form of $$("form[data-autosubmit]")) {
  form.addEventListener("change", async () => {
    const [ok, message] = await post(form);
    toast(ok ? "Saved." : message, ok ? "ok" : "error");
  });
}
// Forms that must not reload the page (the live view would disconnect).
for (const form of $$("form[data-async]")) {
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    const [ok, message] = await post(form);
    toast(message, ok ? "ok" : "error");
    if (ok) form.querySelector("input:not([type=hidden])").value = "";
  });
}

// ---- live view: Ctrl+V types this computer's clipboard at the cursor -------
// VNC can't carry a paste, and the session's address bar isn't a web page, so the
// server types it at the session's keyboard.
const vnc = document.querySelector("iframe.vnc");
const typeForm = document.querySelector("form[data-type]");
if (vnc && typeForm) {
  const hook = () => {
    const win = vnc.contentWindow;
    const isPaste = (e) => (e.ctrlKey || e.metaKey) && !e.altKey && e.key.toLowerCase() === "v";
    // Capture phase on the frame's window runs before noVNC's own handlers.
    win.addEventListener("keyup", (e) => isPaste(e) && (e.preventDefault(), e.stopImmediatePropagation()), true);
    win.addEventListener("keydown", async (e) => {
      if (!isPaste(e)) return;
      e.preventDefault();
      e.stopImmediatePropagation();
      let text = "";
      try {
        text = await win.navigator.clipboard.readText();
      } catch {
        toast("This browser blocked clipboard access: use the box above.", "warn");
        return;
      }
      if (!text) return;
      const [ok, message] = await post(typeForm, { text });
      toast(message, ok ? "ok" : "error");
      win.focus();
    }, true);
  };
  if (vnc.contentDocument?.readyState === "complete" && vnc.contentWindow.location.href !== "about:blank") hook();
  else vnc.addEventListener("load", hook);
}

// ---- live numbers: pending approvals and memory --------------------------
const badges = $$("[data-pending]");
const sessionBlock = document.querySelector("[data-pending-session]");
let pending = Number(badges[0]?.textContent || 0);
async function poll() {
  if (document.hidden || !badges.length) return;
  let stats;
  try {
    const resp = await fetch("/admin/api/stats", { cache: "no-store" });
    if (!resp.ok) return;
    stats = await resp.json();
  } catch {
    return; // offline for a moment; try again next round
  }
  for (const [name, s] of Object.entries(stats.sessions)) {
    for (const el of $$(`[data-mem="${name}"]`)) if (s.memory) el.textContent = s.memory;
    for (const el of $$(`[data-peak="${name}"]`)) if (s.peak) el.textContent = s.peak;
    for (const el of $$(`[data-procs="${name}"]`)) if (s.processes) el.textContent = s.processes;
  }
  for (const el of $$("[data-service-mem]")) if (stats.service_memory) el.textContent = stats.service_memory;

  if (stats.pending !== pending) {
    for (const b of badges) {
      b.textContent = stats.pending;
      b.hidden = !stats.pending;
      b.classList.remove("bump");
      void b.offsetWidth;
      b.classList.add("bump");
    }
    if (stats.pending > pending) {
      const n = stats.pending - pending;
      toast(n === 1 ? "A request is waiting for your approval." : `${n} requests are waiting for your approval.`, "warn");
    }
    pending = stats.pending;
  }
  // On a session's page or the overview, show new requests, unless you're typing a note.
  const typing = $$(".approval textarea").some((t) => t.value || t === document.activeElement);
  if (typing) return;
  if (sessionBlock) {
    const s = stats.sessions[sessionBlock.dataset.pendingSession];
    if (s && s.pending !== Number(sessionBlock.dataset.count)) location.reload();
  } else if (location.pathname === "/admin" && Number(document.body.dataset.pending || pending) !== stats.pending) {
    location.reload();
  }
}
if (badges.length) {
  document.body.dataset.pending = pending;
  setInterval(poll, 15000);
  document.addEventListener("visibilitychange", poll);
}
