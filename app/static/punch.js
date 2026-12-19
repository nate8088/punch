// Punch — client JS
// Handles: live timer display, billing mode toggle, line item management,
// timezone conversion for datetime-local inputs

// ── Timezone helpers ────────────────────────────────────────────────────────

// Convert a UTC ISO string (e.g. "2026-05-07T11:42:00Z") to a value
// suitable for <input type="datetime-local"> (local time, no TZ).
function utcISOToLocalInput(utcISO) {
  if (!utcISO) return "";
  const d = new Date(utcISO);
  if (isNaN(d.getTime())) return "";
  // Build "YYYY-MM-DDTHH:MM" in LOCAL time
  const pad = n => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

// Convert a datetime-local input value (local time) to a UTC string
// the server can parse as naive UTC: "YYYY-MM-DDTHH:MM"
function localInputToUTCString(localVal) {
  if (!localVal) return "";
  const d = new Date(localVal); // interpreted as local
  if (isNaN(d.getTime())) return "";
  const pad = n => String(n).padStart(2, "0");
  return `${d.getUTCFullYear()}-${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())}T${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())}`;
}

// Initialize a time entry form (new or edit).
// - On load: any input with [data-utc-source] gets its value set from a
//   UTC ISO string in that data attribute, converted to local.
// - On submit: any [data-utc-target] input gets the UTC version of its
//   sibling input's value.
function initTimeEntryForm() {
  // Populate inputs from UTC sources on load
  document.querySelectorAll("input[data-utc-source]").forEach(input => {
    const utcISO = input.dataset.utcSource;
    if (utcISO) {
      input.value = utcISOToLocalInput(utcISO);
    }
  });

  // On submit, write UTC values into hidden _utc fields
  document.querySelectorAll("form[data-time-form]").forEach(form => {
    form.addEventListener("submit", () => {
      form.querySelectorAll("input[data-utc-target]").forEach(hidden => {
        const sourceName = hidden.dataset.utcTarget;
        const visible = form.querySelector(`input[name="${sourceName}"]`);
        if (visible) {
          hidden.value = localInputToUTCString(visible.value);
        }
      });
    });
  });
}

// ── Local-time display conversion (read-only text, not form inputs) ────────

// Convert a local Date object to a display string.
// format: "datetime" (default) -> "YYYY-MM-DD HH:MM" (24-hour)
//         "time12"              -> "HH:MM AM/PM" (12-hour, zero-padded)
function formatLocalDisplay(d, format) {
  const pad = n => String(n).padStart(2, "0");
  if (format === "time12") {
    let hours = d.getHours() % 12;
    if (hours === 0) hours = 12;
    const ampm = d.getHours() >= 12 ? "PM" : "AM";
    return `${pad(hours)}:${pad(d.getMinutes())} ${ampm}`;
  }
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

// Any element with [data-utc-source] and [data-display="local"] gets its
// text content replaced with the local-time equivalent on load. For
// read-only timestamp display only — see initTimeEntryForm() above for
// form inputs. data-format selects the output shape (see
// formatLocalDisplay). If the source is missing or unparseable, the
// server-rendered fallback text is left in place untouched.
function initLocalDisplays() {
  document.querySelectorAll('[data-utc-source][data-display="local"]').forEach(el => {
    const utcISO = el.dataset.utcSource;
    if (!utcISO) return;
    const d = new Date(utcISO);
    if (isNaN(d.getTime())) return;
    el.textContent = formatLocalDisplay(d, el.dataset.format);
  });
}

// ── Live timer ──────────────────────────────────────────────────────────────

let timerInterval = null;

function formatElapsed(seconds) {
  const h = Math.floor(seconds / 3600);
  const m = Math.floor((seconds % 3600) / 60);
  const s = seconds % 60;
  return [
    h.toString().padStart(2, "0"),
    m.toString().padStart(2, "0"),
    s.toString().padStart(2, "0"),
  ].join(":");
}

function startLiveTimer(startedAtISO) {
  const clock = document.getElementById("punch-clock");
  if (!clock) return;

  const started = new Date(startedAtISO);

  function tick() {
    const elapsed = Math.floor((Date.now() - started.getTime()) / 1000);
    clock.textContent = formatElapsed(Math.max(0, elapsed));
  }

  tick();
  timerInterval = setInterval(tick, 1000);
}

// ── Punch screen initialization ─────────────────────────────────────────────

async function initPunchScreen() {
  if (window.PUNCH_RUNNING) return;
  const clock = document.getElementById("punch-clock");
  if (!clock) return;

  try {
    const resp = await fetch("/time/status");
    const data = await resp.json();

    if (data.running) {
      clock.classList.remove("idle");
      document.getElementById("punch-running-client")?.textContent && (
        document.getElementById("punch-running-client").textContent = data.client_name
      );
      startLiveTimer(data.started_at);
    } else {
      clock.textContent = "00:00:00";
      clock.classList.add("idle");
    }
  } catch (e) {
    clock.textContent = "--:--:--";
  }
}

// ── Billing mode toggle (client form) ───────────────────────────────────────

function initBillingModeToggle() {
  const radios = document.querySelectorAll('input[name="billing_mode"]');
  if (!radios.length) return;

  function update(val) {
    document.querySelectorAll(".billing-mode-section").forEach(el => {
      el.classList.toggle("active", el.dataset.mode === val);
    });
  }

  radios.forEach(r => r.addEventListener("change", () => update(r.value)));

  const checked = document.querySelector('input[name="billing_mode"]:checked');
  if (checked) update(checked.value);
}

// ── Line item management (manual invoice) ───────────────────────────────────

function initLineItems() {
  const container = document.getElementById("line-items-container");
  const addBtn = document.getElementById("add-line-item");
  if (!container || !addBtn) return;

  function calcRowTotal(row) {
    const qty = parseFloat(row.querySelector(".item-qty")?.value) || 0;
    const price = parseFloat(row.querySelector(".item-price")?.value) || 0;
    const totalEl = row.querySelector(".item-total");
    if (totalEl) totalEl.textContent = "$" + (qty * price).toFixed(2);
    calcInvoiceTotal();
  }

  function calcInvoiceTotal() {
    let total = 0;
    document.querySelectorAll(".line-item-row").forEach(row => {
      const qty = parseFloat(row.querySelector(".item-qty")?.value) || 0;
      const price = parseFloat(row.querySelector(".item-price")?.value) || 0;
      total += qty * price;
    });
    const totalEl = document.getElementById("invoice-total-display");
    if (totalEl) totalEl.textContent = "$" + total.toFixed(2);
  }

  function bindRow(row) {
    row.querySelector(".item-qty")?.addEventListener("input", () => calcRowTotal(row));
    row.querySelector(".item-price")?.addEventListener("input", () => calcRowTotal(row));
    row.querySelector(".remove-line-item")?.addEventListener("click", () => {
      if (container.querySelectorAll(".line-item-row").length > 1) {
        row.remove();
        calcInvoiceTotal();
      }
    });
  }

  container.querySelectorAll(".line-item-row").forEach(bindRow);

  addBtn.addEventListener("click", () => {
    const template = container.querySelector(".line-item-row");
    const clone = template.cloneNode(true);
    clone.querySelectorAll("input").forEach(i => i.value = "");
    clone.querySelector(".item-total").textContent = "$0.00";
    container.appendChild(clone);
    bindRow(clone);
  });
}

// ── Confirm dangerous actions ────────────────────────────────────────────────

function initConfirmForms() {
  document.querySelectorAll("[data-confirm]").forEach(el => {
    el.addEventListener("submit", e => {
      if (!confirm(el.dataset.confirm)) e.preventDefault();
    });
    el.addEventListener("click", e => {
      if (el.tagName === "BUTTON" && el.dataset.confirm) {
        if (!confirm(el.dataset.confirm)) e.preventDefault();
      }
    });
  });
}

// ── CSV import preview ───────────────────────────────────────────────────────
// Keeps the "N entries, X hours" summary and the select-all box in step with
// the per-row checkboxes. Without JS the form still submits whatever is ticked.

function initImportPreview() {
  const form = document.querySelector("form[data-import-preview]");
  if (!form) return;
  const boxes = Array.from(form.querySelectorAll("input[name=include]"));
  const all = form.querySelector("[data-import-all]");
  const summary = form.querySelector("[data-import-summary]");
  const submit = form.querySelector("button[type=submit]");

  function update() {
    const picked = boxes.filter(b => b.checked);
    const minutes = picked.reduce((n, b) => n + parseInt(b.dataset.minutes, 10), 0);
    const hours = Math.round(minutes / 15) / 4;
    if (summary) summary.textContent =
      `${picked.length} ${picked.length === 1 ? "entry" : "entries"}, ${hours}h`;
    if (submit) submit.disabled = picked.length === 0;
    if (all) {
      all.checked = picked.length === boxes.length;
      all.indeterminate = picked.length > 0 && picked.length < boxes.length;
    }
  }

  boxes.forEach(b => b.addEventListener("change", update));
  if (all) all.addEventListener("change", () => {
    boxes.forEach(b => { b.checked = all.checked; });
    update();
  });
  update();
}

// ── Init ─────────────────────────────────────────────────────────────────────

document.addEventListener("DOMContentLoaded", () => {
  initPunchScreen();
  initBillingModeToggle();
  initLineItems();
  initConfirmForms();
  initTimeEntryForm();
  initLocalDisplays();
  initImportPreview();
});