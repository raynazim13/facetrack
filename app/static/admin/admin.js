// FaceTrack admin portal (plain JavaScript, no build step).
//
// - Every request goes through api(). A 401 sends the admin back to Login.
// - All data from the server is inserted with textContent (never as HTML).
// - Face photos are only held in memory for preview and upload. Their object URLs
//   are revoked after use and nothing is written to browser storage.
// - No live timer anywhere (NFR11): durations are shown only for finished records.
(function () {
  "use strict";

  const TZ = "Asia/Kuala_Lumpur";
  const $ = (sel, root) => (root || document).querySelector(sel);
  const $$ = (sel, root) => Array.from((root || document).querySelectorAll(sel));
  const views = Object.fromEntries($$("[data-view]").map((v) => [v.dataset.view, v]));

  let me = null;               // {username, role}
  let employees = [];          // cached employee list for selects and names
  let departments = [];
  let statuses = [];
  let afterLogin = "#/history";

  // ── Helpers ────────────────────────────────────────────────────────────
  function el(tag, attrs, ...children) {
    const node = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs || {})) {
      if (k === "class") node.className = v;
      else if (k === "text") node.textContent = v;
      else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
      else if (v !== undefined && v !== null && v !== false) node.setAttribute(k, v === true ? "" : v);
    }
    for (const c of children) if (c !== null && c !== undefined) node.append(c);  // strings become text nodes
    return node;
  }
  const fmtDate = (d) => new Intl.DateTimeFormat("en-GB", { day: "2-digit", month: "short", year: "numeric", timeZone: "UTC" }).format(new Date(d + "T00:00:00Z"));
  const fmtTime = (iso) => iso ? new Intl.DateTimeFormat("en-US", { hour: "2-digit", minute: "2-digit", hour12: true, timeZone: TZ }).format(new Date(iso)) : null;
  const hhmm = (iso) => iso ? new Intl.DateTimeFormat("en-GB", { hour: "2-digit", minute: "2-digit", hour12: false, timeZone: TZ }).format(new Date(iso)) : "";
  const todayKL = () => new Intl.DateTimeFormat("en-CA", { timeZone: TZ }).format(new Date());
  function addDays(isoDate, n) {
    const d = new Date(isoDate + "T00:00:00Z");
    d.setUTCDate(d.getUTCDate() + n);
    return d.toISOString().slice(0, 10);
  }
  const statusClass = { "Complete": "st-complete", "Missing out": "st-missing", "Manually entered": "st-manual", "Checked in": "st-open" };

  function toast(text, kind) {
    const t = $("#toast");
    t.textContent = text;
    t.className = "notice toast " + (kind || "ok");
    t.hidden = false;
    clearTimeout(toast.timer);
    toast.timer = setTimeout(() => (t.hidden = true), 7000);
  }

  function setFieldErrors(form, fields) {
    $$("[data-field]", form).forEach((f) => {
      const msg = (fields || {})[f.dataset.field];
      f.classList.toggle("invalid", !!msg);
      $(".err", f).textContent = msg || "";
    });
  }

  function errorText(body, fallback) {
    if (!body) return fallback;
    if (typeof body.detail === "string") return body.detail;
    if (Array.isArray(body.detail)) return "Please check the form and try again.";
    return fallback;
  }

  // ── API (401 -> Login) ─────────────────────────────────────────────────
  // Hybrid split: face photos go straight to office-api (FACETRACK_OFFICE_URL, set by
  // /admin/zone.js; empty in the single-process app), never through the cloud.
  const OFFICE_URL = window.FACETRACK_OFFICE_URL || "";

  async function api(path, opts) {
    const cross = /^https?:/.test(path);
    let res;
    try {
      res = await fetch(path, Object.assign({ credentials: cross ? "include" : "same-origin" }, opts || {}));
    } catch (e) {
      if (!cross) throw e;
      return { ok: false, status: 0, body: { detail: "The office face service cannot be reached. Nothing was saved. Please try again." } };
    }
    let body = null;
    try { body = await res.json(); } catch (e) { body = null; }
    if (res.status === 401 && !path.startsWith("/api/auth/")) {
      sessionEnded();
      throw new Error("unauthorised");
    }
    return { ok: res.ok, status: res.status, body };
  }

  function sessionEnded() {
    afterLogin = location.hash && location.hash !== "#/login" ? location.hash : "#/history";
    me = null;
    showLogin("Your session has ended. Please log in again.");
  }

  // ── Views ──────────────────────────────────────────────────────────────
  function showView(name) {
    // a toast belongs to the screen it was shown on, except right after a save (keepToast)
    if (!toast.keep) $("#toast").hidden = true;
    toast.keep = false;
    Object.values(views).forEach((v) => (v.hidden = true));
    views[name].hidden = false;
    const inShell = !["login", "no-access"].includes(name);
    $("#shell").hidden = !inShell;
    if (inShell) views[name].hidden = false;
    $("#whoBox").hidden = !me;
    $("#whoName").textContent = me ? me.username : "";
    $("#whoLabel").textContent = me && me.role === "admin" ? "Admin workspace" : "Signed in";
    $$("[data-me]").forEach((n) => (n.textContent = me ? me.username : ""));
    $$("[data-nav]").forEach((a) => a.classList.toggle("active", a.dataset.nav === name || (name === "manual" && a.dataset.nav === "history")));
    $("#cue").textContent = views[name].dataset.cue || "";
    window.scrollTo(0, 0);
  }

  function showLogin(notice) {
    showView("login");
    $("#loginNotice").textContent = notice || "";
    $("#loginNotice").hidden = !notice;
    $("#loginError").hidden = true;
    $("#loginPass").value = "";
    $("#loginUser").focus();
  }

  function parseHash() {
    const [path, query] = (location.hash || "#/history").slice(2).split("?");
    return { page: path || "history", params: new URLSearchParams(query || "") };
  }

  async function route() {
    if (!me) return;
    if (me.role !== "admin") { showView("no-access"); return; }
    const { page, params } = parseHash();
    try {
      if (page === "employees") await openEmployees();
      else if (page === "register") await openRegister(params);
      else if (page === "manual") await openManual(params);
      else if (page === "dashboard") await openDashboard();
      else await openHistory();
    } catch (e) {
      if (e.message !== "unauthorised") toast("Something went wrong loading this page. Please try again.", "bad");
    }
  }
  window.addEventListener("hashchange", route);

  // ── Login / logout ─────────────────────────────────────────────────────
  $("#loginForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    const res = await api("/api/auth/login", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ username: $("#loginUser").value, password: $("#loginPass").value }),
    });
    $("#loginPass").value = "";
    if (!res.ok) {
      $("#loginError").textContent = errorText(res.body, "Incorrect username or password.");
      $("#loginError").hidden = false;
      return;
    }
    me = res.body;
    await loadLookups();
    if (location.hash !== afterLogin) location.hash = afterLogin; else route();
  });

  async function logout() {
    await fetch("/api/auth/logout", { method: "POST", credentials: "same-origin" });
    me = null;
    employees = [];
    afterLogin = "#/history";
    showLogin("You have logged out.");
  }
  $("#logoutBtn").addEventListener("click", logout);
  $$("[data-logout]").forEach((b) => b.addEventListener("click", logout));

  async function loadLookups() {
    if (me.role !== "admin") return;
    const res = await api("/api/employees");
    employees = res.body.employees;
    departments = res.body.departments;
    fillSelect($("#fEmployee"), employees.map((e) => [e.employee_id, `${e.full_name} (${e.employee_id})`]), "All employees");
    fillSelect($("#mEmployee"), employees.map((e) => [e.employee_id, `${e.full_name} (${e.employee_id}, ${e.department})`]), "Select employee");
    for (const sel of ["#fDepartment", "#eDept", "#dbDept"]) fillSelect($(sel), departments.map((d) => [d, d]), "All departments");
    fillSelect($("#dDept"), departments.map((d) => [d, d]), "Select department");
  }

  function fillSelect(select, pairs, firstLabel) {
    const keep = select.value;
    select.textContent = "";
    select.append(el("option", { value: "", text: firstLabel }));
    pairs.forEach(([v, label]) => select.append(el("option", { value: v, text: label })));
    if (pairs.some(([v]) => v === keep)) select.value = keep;
  }

  // ── Attendance history ─────────────────────────────────────────────────
  function filterQuery() {
    const q = new URLSearchParams();
    const add = (k, v) => { if (v) q.set(k, v); };
    add("employee_id", $("#fEmployee").value);
    add("department", $("#fDepartment").value);
    add("date_from", $("#fFrom").value);
    add("date_to", $("#fTo").value);
    add("status", $("#fStatus").value);
    add("entrance", $("#fEntrance").value);
    return q;
  }

  function defaultFilters() {
    ["#fEmployee", "#fDepartment", "#fStatus", "#fEntrance"].forEach((s) => ($(s).value = ""));
    $("#fTo").value = todayKL();
    $("#fFrom").value = addDays(todayKL(), -6);
  }

  async function openHistory() {
    showView("history");
    if (!$("#fTo").value) defaultFilters();
    await loadHistory();
  }

  async function loadHistory() {
    const q = filterQuery();
    $("#historyCount").textContent = "Loading records...";
    const res = await api(`/api/attendance?${q}&limit=500`);
    const body = $("#historyBody");
    body.textContent = "";
    if (!res.ok) {
      body.append(el("tr", {}, el("td", { colspan: 10, class: "empty", text: errorText(res.body, "Could not load records.") })));
      $("#historyCount").textContent = "";
      return;
    }
    const { rows, total } = res.body;
    statuses = res.body.statuses;
    fillSelect($("#fStatus"), statuses.map((s) => [s, s]), "All statuses");
    if (!rows.length) body.append(el("tr", {}, el("td", { colspan: 10, class: "empty", text: "No records match these filters. Try a wider date range." })));
    rows.forEach((r) => body.append(historyRow(r)));
    $("#historyCount").textContent = total > rows.length
      ? `Showing the newest ${rows.length} of ${total} records. Narrow the filters to see the rest (the Excel file includes all ${total}).`
      : `Showing ${rows.length} of ${total} record${total === 1 ? "" : "s"}.`;
    // summary strip (from the filtered rows)
    const counts = { total, "Complete": 0, "Missing out": 0, "Manually entered": 0, "Checked in": 0 };
    rows.forEach((r) => { counts[r.status] = (counts[r.status] || 0) + 1; });
    $$("[data-count]").forEach((n) => (n.textContent = counts[n.dataset.count] || 0));
    $("#exportBtn").href = `/api/attendance/export.xlsx?${q}`;
    // Nothing to export: show the link as disabled and say why
    const none = total === 0;
    $("#exportBtn").classList.toggle("is-disabled", none);
    $("#exportBtn").setAttribute("aria-disabled", none ? "true" : "false");
    if (none) $("#exportBtn").setAttribute("tabindex", "-1"); else $("#exportBtn").removeAttribute("tabindex");
    $("#exportHint").textContent = none ? "Nothing to export: no records match these filters." : "The Excel file uses the same filters.";
  }

  function historyRow(r) {
    const open = !r.clock_out;
    const name = el("td", { class: "nowrap" }, r.full_name, r.is_demo ? el("span", { class: "tag-sample", text: "Sample" }) : null);
    const action = el("button", {
      class: "linkbtn", type: "button", text: "Edit",
      "aria-label": `Add or edit the entry for ${r.full_name} on ${fmtDate(r.date)}`,
      onclick: () => { location.hash = `#/manual?employee=${encodeURIComponent(r.employee_id)}&date=${r.date}`; },
    });
    return el("tr", {},
      el("td", { class: "num", text: fmtDate(r.date) }),
      name,
      el("td", { class: "nowrap", text: r.employee_id }),
      el("td", { class: "nowrap", text: r.department }),
      el("td", { class: "nowrap", text: r.entrance }),
      el("td", { class: "num", text: fmtTime(r.clock_in) }),
      el("td", { class: "num", text: !open ? fmtTime(r.clock_out) : r.status === "Missing out" ? "Missing" : r.status === "Checked in" ? "Not yet" : "None" }),
      el("td", { class: "num", text: r.duration || "-" }),
      el("td", {}, el("span", { class: "status " + (statusClass[r.status] || ""), text: r.status })),
      el("td", {}, action),
    );
  }

  $("#filterForm").addEventListener("submit", (e) => { e.preventDefault(); loadHistory(); });
  $("#resetFilters").addEventListener("click", () => { defaultFilters(); loadHistory(); });

  // ── Manual entry ───────────────────────────────────────────────────────
  let existing = null;

  async function openManual(params) {
    showView("manual");
    const form = $("#manualForm");
    form.reset();
    setFieldErrors(form, {});
    $("#manualError").hidden = true;
    existing = null;
    renderExisting();
    $("#mEmployee").value = params.get("employee") || "";
    $("#mDate").value = params.get("date") || todayKL();
    $("#mDate").max = todayKL();
    $("#manualTitle").textContent = params.get("employee") ? "Edit entry" : "Add or edit entry";
    await lookupExisting(true);
  }

  async function lookupExisting(prefill) {
    existing = null;
    const emp = $("#mEmployee").value, day = $("#mDate").value;
    if (emp && day) {
      const res = await api(`/api/attendance?employee_id=${encodeURIComponent(emp)}&date_from=${day}&date_to=${day}`);
      if (res.ok && res.body.rows.length) existing = res.body.rows[0];
    }
    renderExisting();
    if (existing && prefill) {
      $("#mEntrance").value = existing.entrance;
      $("#mIn").value = hhmm(existing.clock_in);
      $("#mOut").value = hhmm(existing.clock_out);
    }
  }
  $("#mEmployee").addEventListener("change", () => lookupExisting(!$("#mIn").value));
  $("#mDate").addEventListener("change", () => lookupExisting(!$("#mIn").value));

  function kvRows(target, pairs) {
    target.textContent = "";
    pairs.forEach(([k, v]) => target.append(el("dt", { text: k }), el("dd", { text: v })));
  }

  function renderExisting() {
    $("#existingBox").hidden = !existing;
    $("#existingNote").hidden = !existing;
    $("#existingNone").textContent = $("#mEmployee").value && $("#mDate").value
      ? "No record yet for this employee on this day. Saving will create one."
      : "Choose an employee and a date to see whether a record already exists.";
    $("#existingNone").hidden = !!existing;
    if (existing) {
      kvRows($("#existingKv"), [
        ["Employee", `${existing.full_name} (${existing.employee_id})`],
        ["Department", existing.department],
        ["Entrance", existing.entrance],
        ["Clock in", fmtTime(existing.clock_in)],
        ["Clock out", existing.clock_out ? fmtTime(existing.clock_out) : "None"],
        ["Status", existing.status],
        ["Source", existing.source === "face" ? "Face scan" : "Manual entry"],
        ...(existing.manual_reason ? [["Last reason", existing.manual_reason]] : []),
      ]);
    }
    const orig = existing && existing.original_value;
    $("#originalCard").hidden = !orig;
    if (orig) {
      kvRows($("#originalKv"), [
        ["Entrance", orig.entrance_id],
        ["Clock in", fmtTime(orig.clock_in)],
        ["Clock out", orig.clock_out ? fmtTime(orig.clock_out) : "None"],
        ["Status", orig.status || "Checked in (open)"],
        ["Source", orig.source === "face" ? "Face scan" : "Manual entry"],
      ]);
    }
  }

  function manualValues() {
    return {
      employee_id: $("#mEmployee").value, date: $("#mDate").value, entrance: $("#mEntrance").value,
      clock_in: $("#mIn").value, clock_out: $("#mOut").value || null, reason: $("#mReason").value.trim(),
    };
  }

  $("#manualForm").addEventListener("submit", (e) => {
    e.preventDefault();
    const v = manualValues();
    const errs = {};
    if (!v.employee_id) errs.employee_id = "Choose an employee.";
    if (!v.date) errs.date = "Choose a date.";
    else if (v.date > todayKL()) errs.date = "The date cannot be in the future.";
    if (!v.entrance) errs.entrance = "Choose an entrance.";
    if (!v.clock_in) errs.clock_in = "Enter the clock-in time.";
    if (v.clock_in && v.clock_out && v.clock_out <= v.clock_in) errs.clock_out = "Clock-out must be later than clock-in.";
    if (v.reason.length < 3) errs.reason = "A reason is required (for example: forgot to check out, confirmed by manager).";
    setFieldErrors($("#manualForm"), errs);
    $("#manualError").hidden = true;
    if (Object.keys(errs).length) return;

    const emp = employees.find((x) => x.employee_id === v.employee_id);
    kvRows($("#manualConfirmKv"), [
      ["Employee", emp ? `${emp.full_name} (${emp.employee_id}, ${emp.department})` : v.employee_id],
      ["Date", fmtDate(v.date)],
      ["Entrance", v.entrance],
      ["Clock in", v.clock_in],
      ["Clock out", v.clock_out || "None"],
      ["Reason", v.reason],
    ]);
    $("#manualConfirmNote").textContent = existing
      ? "This changes the existing record and marks it Manually entered. The original value is kept, and the change is logged with your name and the time."
      : "This creates a new record marked Manually entered. It is logged with your name and the time.";
    $("#manualDialog").showModal();
  });

  $("#manualDialog").addEventListener("close", async () => {
    if ($("#manualDialog").returnValue !== "confirm") return;
    const v = manualValues();
    const res = await api("/api/attendance/manual", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(v),
    });
    if (!res.ok) {
      setFieldErrors($("#manualForm"), res.body && res.body.fields);
      $("#manualError").textContent = errorText(res.body, "The entry could not be saved.");
      $("#manualError").hidden = false;
      return;
    }
    toast(`Entry saved for ${res.body.full_name} on ${fmtDate(res.body.date)}. The change is in the audit log.`);
    toast.keep = true;   // keep it visible on the history screen we go to next
    defaultFilters();
    $("#fEmployee").value = v.employee_id;
    $("#fFrom").value = v.date < $("#fFrom").value ? v.date : $("#fFrom").value;
    location.hash = "#/history";
  });

  // ── Register employee and face photos ──────────────────────────────────
  let target = null;          // employee whose face is being registered
  let replaceMode = false;
  const objectUrls = {};

  function clearPhotos() {
    $$("[data-photo]").forEach((row) => {
      const slot = row.dataset.photo;
      if (objectUrls[slot]) { URL.revokeObjectURL(objectUrls[slot]); delete objectUrls[slot]; }
      $("[data-input]", row).value = "";
      const thumb = $("[data-thumb]", row);
      thumb.textContent = "PHOTO";
      const res = $("[data-result]", row);
      res.textContent = "";
      res.className = "photo-result";
    });
  }

  function updateFaceLock() {
    const ready = !!target && $("#cConsent").checked && $("#cIdentity").checked;
    $("#cConsent").disabled = !target;
    $("#cIdentity").disabled = !target;
    $$("[data-input]").forEach((i) => (i.disabled = !ready));
    $("#faceLocked").hidden = ready;
    $("#faceLocked").textContent = !target
      ? "Save the employee details first. Photos stay locked until consent and the identity check are confirmed."
      : "Tick both boxes to unlock the photo upload.";
    const front = $('[data-photo="front"] [data-input]').files.length > 0;
    $("#registerFaceBtn").disabled = !(ready && front);
  }

  async function openRegister(params) {
    showView("register");
    const empId = params.get("employee");
    $("#detailsForm").reset();
    setFieldErrors($("#detailsForm"), {});
    $("#faceForm").reset();
    clearPhotos();
    ["#detailsError", "#detailsOk", "#faceResult"].forEach((s) => ($(s).hidden = true));
    $$("#detailsForm input, #detailsForm select, #saveDetailsBtn").forEach((i) => (i.disabled = false));
    target = null;
    replaceMode = false;
    if (empId) {
      if (!employees.some((e) => e.employee_id === empId)) await loadLookups();
      target = employees.find((e) => e.employee_id === empId) || null;
      replaceMode = !!target && target.face_status === "registered";
      if (target) {
        $("#dName").value = target.full_name; $("#dId").value = target.employee_id;
        $("#dDept").value = target.department; $("#dEmail").value = target.work_email || ""; $("#dRole").value = target.role;
        $$("#detailsForm input, #detailsForm select, #saveDetailsBtn").forEach((i) => (i.disabled = true));
        $("#detailsOk").textContent = "Details already saved. To change them, contact the system owner.";
        $("#detailsOk").hidden = false;
      }
    }
    $("#registerTitle").textContent = replaceMode ? "Replace face photos" : target ? "Register face" : "Register employee";
    $("#registerSub").textContent = replaceMode
      ? "Upload new photos. The current face template is replaced only if the new photos are accepted."
      : "Create an employee profile and register face photos.";
    $("#registerFaceBtn").textContent = replaceMode ? "Replace face data" : "Check photo and register face";
    showTarget();
    updateFaceLock();
  }

  function showTarget() {
    $("#faceFor").hidden = !target;
    if (target) $("#faceFor").textContent = `${replaceMode ? "Replacing" : "Registering"} face for ${target.full_name} (${target.employee_id}, ${target.department})`;
  }

  $("#detailsForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    const v = { full_name: $("#dName").value.trim(), employee_id: $("#dId").value.trim(), department: $("#dDept").value,
      work_email: $("#dEmail").value.trim() || null, role: $("#dRole").value };
    const errs = {};
    if (!v.full_name) errs.full_name = "Full name is required.";
    if (!v.employee_id) errs.employee_id = "Employee ID is required.";
    if (!v.department) errs.department = "Choose a department from the list.";
    setFieldErrors($("#detailsForm"), errs);
    $("#detailsError").hidden = true;
    if (Object.keys(errs).length) return;
    const res = await api("/api/employees", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(v) });
    if (!res.ok) {
      setFieldErrors($("#detailsForm"), res.body && res.body.fields);
      $("#detailsError").textContent = errorText(res.body, "The details could not be saved.");
      $("#detailsError").hidden = false;
      return;
    }
    target = res.body;
    await loadLookups();
    $$("#detailsForm input, #detailsForm select, #saveDetailsBtn").forEach((i) => (i.disabled = true));
    $("#detailsOk").textContent = `Saved ${target.full_name} (${target.employee_id}). Now confirm consent and the identity check, then upload photos.`;
    $("#detailsOk").hidden = false;
    $("#registerTitle").textContent = "Register face";
    showTarget();
    updateFaceLock();
  });

  ["#cConsent", "#cIdentity"].forEach((s) => $(s).addEventListener("change", updateFaceLock));

  $$("[data-photo]").forEach((row) => {
    $("[data-input]", row).addEventListener("change", (e) => {
      const slot = row.dataset.photo;
      const file = e.target.files[0];
      if (objectUrls[slot]) { URL.revokeObjectURL(objectUrls[slot]); delete objectUrls[slot]; }
      const thumb = $("[data-thumb]", row);
      thumb.textContent = "";
      const res = $("[data-result]", row);
      res.textContent = "";
      res.className = "photo-result";
      if (file) {
        objectUrls[slot] = URL.createObjectURL(file);          // in memory only
        thumb.append(el("img", { src: objectUrls[slot], alt: `${slot} photo preview` }));
      } else {
        thumb.textContent = "PHOTO";
      }
      updateFaceLock();
    });
  });

  $("#faceForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    if (!target) return;
    const form = new FormData();
    $$("[data-photo]").forEach((row) => {
      const f = $("[data-input]", row).files[0];
      if (f) form.append(row.dataset.photo, f, f.name);
    });
    form.append("consent_confirmed", $("#cConsent").checked ? "true" : "false");
    form.append("identity_checked", $("#cIdentity").checked ? "true" : "false");
    const btn = $("#registerFaceBtn");
    btn.disabled = true;
    btn.textContent = "Checking photos...";
    const res = await api(`${OFFICE_URL}/api/employees/${encodeURIComponent(target.employee_id)}/face`, { method: replaceMode ? "PUT" : "POST", body: form });
    btn.textContent = replaceMode ? "Replace face data" : "Check photo and register face";
    const photos = (res.body && res.body.photos) || [];
    photos.forEach((p) => {
      const out = $(`[data-photo="${p.slot}"] [data-result]`);
      out.textContent = (p.accepted ? "Accepted: " : "Rejected: ") + p.reason;
      out.className = "photo-result " + (p.accepted ? "ok" : "bad");
    });
    const box = $("#faceResult");
    box.hidden = false;
    if (res.ok) {
      box.className = "notice ok";
      box.textContent = `Face ${replaceMode ? "replaced" : "registered"} for ${target.full_name}. The photos were deleted after the face template was created.`;
      $$("[data-photo]").forEach((row) => {        // drop the files and previews from memory
        const slot = row.dataset.photo;
        if (objectUrls[slot]) { URL.revokeObjectURL(objectUrls[slot]); delete objectUrls[slot]; }
        $("[data-input]", row).value = "";
        $("[data-thumb]", row).textContent = "PHOTO";
      });
      await loadLookups();
      target = employees.find((x) => x.employee_id === target.employee_id) || target;
      replaceMode = true;
      $("#registerFaceBtn").textContent = "Replace face data";
      showTarget();
    } else {
      box.className = "notice bad";
      box.textContent = photos.some((p) => !p.accepted)
        ? "Some photos were rejected, so nothing was saved. Replace the photos marked Rejected and try again."
        : errorText(res.body, "The photos could not be registered.");
    }
    updateFaceLock();
  });

  // ── Employees ──────────────────────────────────────────────────────────
  async function openEmployees() {
    showView("employees");
    await loadEmployees();
  }

  let deptEmployees = [];      // employees in the chosen department; the search filters these in the browser

  async function loadEmployees() {
    const dept = $("#eDept").value;
    const res = await api(`/api/employees${dept ? `?department=${encodeURIComponent(dept)}` : ""}`);
    deptEmployees = res.body.employees;
    if (!dept) employees = deptEmployees;
    renderEmployees();
  }

  // Search by name or employee ID (case-insensitive, any part of the text)
  function renderEmployees() {
    const q = $("#eSearch").value.trim().toLowerCase();
    const list = q ? deptEmployees.filter((e) => e.full_name.toLowerCase().includes(q) || e.employee_id.toLowerCase().includes(q))
                   : deptEmployees;
    const body = $("#employeeBody");
    body.textContent = "";
    if (!deptEmployees.length) body.append(el("tr", {}, el("td", { colspan: 6, class: "empty", text: "No employees yet. Use Register employee to add one." })));
    else if (!list.length) body.append(el("tr", {}, el("td", { colspan: 6, class: "empty",
      text: `No employees match "${$("#eSearch").value.trim()}". Check the spelling, search by employee ID, or clear the search.` })));
    list.forEach((e) => {
      const registered = e.face_status === "registered";
      const actions = el("td", { class: "nowrap" });
      if (registered) {
        actions.append(
          el("button", { class: "linkbtn", type: "button", text: "Replace photos", onclick: () => { location.hash = `#/register?employee=${encodeURIComponent(e.employee_id)}`; } }),
          el("button", { class: "linkbtn danger", type: "button", text: "Delete face data", onclick: () => openDelete(e) }));
      } else {
        actions.append(el("button", { class: "linkbtn", type: "button", text: "Register face", onclick: () => { location.hash = `#/register?employee=${encodeURIComponent(e.employee_id)}`; } }));
      }
      body.append(el("tr", {},
        el("td", {}, e.full_name, e.is_demo ? el("span", { class: "tag-sample", text: "Sample" }) : null),
        el("td", { class: "nowrap", text: e.employee_id }),
        el("td", { text: e.department }),
        el("td", { text: e.role === "admin" ? "Admin" : "Employee" }),
        el("td", {}, el("span", { class: "status " + (registered ? "st-registered" : "st-none"), text: registered ? "Registered" : "Not registered" })),
        actions));
    });
    const reg = list.filter((e) => e.face_status === "registered").length;
    const shown = q ? `Showing ${list.length} of ${deptEmployees.length} employees` : `${list.length} employee${list.length === 1 ? "" : "s"}`;
    $("#employeeCount").textContent = `${shown}, ${reg} with face data registered.`;
  }
  $("#eDept").addEventListener("change", loadEmployees);
  $("#eSearch").addEventListener("input", renderEmployees);

  // ── Delete face data (confirmation dialog) ─────────────────────────────
  let deleting = null;
  function openDelete(e) {
    deleting = e;
    $("#deleteTitle").textContent = `Delete face data for ${e.full_name}?`;
    $('[data-del="who"]').textContent = `${e.full_name} (${e.employee_id}, ${e.department})`;
    $("#delReason").value = "";
    $("#delWithdrawn").checked = false;
    $("#deleteError").hidden = true;
    $("#deleteDialog").showModal();
  }
  $("#deleteConfirm").addEventListener("click", async (ev) => {
    ev.preventDefault();
    if (!deleting) return;
    const res = await api(`/api/employees/${encodeURIComponent(deleting.employee_id)}/face`, {
      method: "DELETE", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ reason: $("#delReason").value.trim() || null, consent_withdrawn: $("#delWithdrawn").checked }),
    });
    if (!res.ok) {
      $("#deleteError").textContent = errorText(res.body, "The face data could not be deleted.");
      $("#deleteError").hidden = false;
      return;
    }
    $("#deleteDialog").close("done");
    toast(`Face data deleted for ${deleting.full_name}. This was recorded in the audit log.`);
    deleting = null;
    await loadEmployees();
  });

  // ── Dashboard (aggregates only; no live updates, NFR10 and NFR11) ──────
  const SVG_NS = "http://www.w3.org/2000/svg";
  let dash = null;   // last summary, kept for redraws on resize

  function svg(tag, attrs, text) {
    const n = document.createElementNS(SVG_NS, tag);
    for (const [k, v] of Object.entries(attrs || {})) n.setAttribute(k, v);
    if (text !== undefined) n.textContent = text;   // labels are always text, never markup
    return n;
  }
  const minutesToHHMM = (m) => `${String(Math.floor(Math.round(m) / 60)).padStart(2, "0")}:${String(Math.round(m) % 60).padStart(2, "0")}`;

  // Tooltip: shown on hover and keyboard focus; every value is also in a table.
  function bindTip(node, strong, rest) {
    node.setAttribute("data-tip", "");
    node.setAttribute("tabindex", "0");
    node.setAttribute("role", "img");
    node.setAttribute("aria-label", `${rest}: ${strong}`);
    const tip = $("#chartTip");
    const show = (x, y) => {
      tip.textContent = "";
      tip.append(el("b", { text: strong }), rest);
      tip.hidden = false;
      const w = tip.offsetWidth;
      tip.style.left = Math.min(window.innerWidth - w - 8, x + 12) + "px";
      tip.style.top = Math.max(8, y - tip.offsetHeight - 10) + "px";
    };
    node.addEventListener("pointermove", (e) => show(e.clientX, e.clientY));
    node.addEventListener("focus", () => { const r = node.getBoundingClientRect(); show(r.left + r.width / 2, r.top); });
    node.addEventListener("pointerleave", () => (tip.hidden = true));
    node.addEventListener("blur", () => (tip.hidden = true));
  }

  function niceStep(max, target) {
    const raw = Math.max(1, max) / target;
    const pow = Math.pow(10, Math.floor(Math.log10(raw)));
    return [1, 2, 5, 10].map((m) => m * pow).find((s) => s >= raw);
  }

  // Column with a 4px rounded top, square at the baseline
  function columnPath(x, y, w, h) {
    const r = Math.min(4, w / 2, h);
    return `M${x},${y + h} L${x},${y + r} Q${x},${y} ${x + r},${y} L${x + w - r},${y} Q${x + w},${y} ${x + w},${y + r} L${x + w},${y + h} Z`;
  }

  function drawHistogram(box, hist) {
    box.textContent = "";
    const total = hist.reduce((s, h) => s + h.count, 0);
    if (!total) { box.append(el("p", { class: "empty-chart", text: "No clock-ins in this period." })); return; }
    const W = Math.max(320, box.clientWidth), H = 250, m = { l: 52, r: 12, t: 22, b: 52 };
    const iw = W - m.l - m.r, ih = H - m.t - m.b;
    const maxC = Math.max(...hist.map((h) => h.count));
    const step = niceStep(maxC, 4), top = Math.ceil(maxC / step) * step;
    const peak = hist.reduce((a, b) => (b.count > a.count ? b : a));
    const s = svg("svg", { width: W, height: H, viewBox: `0 0 ${W} ${H}`, role: "img",
      "aria-label": `Column chart of clock-ins by hour. ${hist.map((h) => `${h.label}: ${h.count}`).join(", ")}. Busiest hour ${peak.label} with ${peak.count} clock-ins.` });
    for (let v = 0; v <= top; v += step) {                      // hairline grid and y ticks
      const y = m.t + ih - (v / top) * ih;
      s.append(svg("line", { x1: m.l, x2: W - m.r, y1: y, y2: y, stroke: "var(--grid)", "stroke-width": 1 }));
      s.append(svg("text", { x: m.l - 8, y: y + 4, "text-anchor": "end", class: "axis-text" }, v.toLocaleString("en-GB")));
    }
    const slot = iw / hist.length, bw = Math.min(24, slot * 0.6);
    hist.forEach((h, i) => {
      const cx = m.l + slot * i + slot / 2;
      const bh = (h.count / top) * ih;
      const g = svg("g", {});
      g.append(svg("rect", { class: "hit", x: m.l + slot * i + 1, y: m.t, width: slot - 2, height: ih, fill: "transparent" }));
      if (h.count) g.append(svg("path", { class: "mark", d: columnPath(cx - bw / 2, m.t + ih - bh, bw, bh),
        fill: h === peak ? "var(--orange)" : "var(--ink)" }));
      bindTip(g, `${h.count.toLocaleString("en-GB")} clock-ins`, `${h.label} to ${h.label.slice(0, 2)}:59`);
      s.append(g);
      s.append(svg("text", { x: cx, y: m.t + ih + 18, "text-anchor": "middle", class: "axis-text" }, h.label));
      if (h === peak) s.append(svg("text", { x: cx, y: m.t + ih - bh - 6, "text-anchor": "middle", "font-size": 13, "font-weight": 700 }, peak.count.toLocaleString("en-GB")));
    });
    s.append(svg("line", { x1: m.l, x2: W - m.r, y1: m.t + ih, y2: m.t + ih, stroke: "var(--axis)", "stroke-width": 1 }));
    s.append(svg("text", { x: m.l + iw / 2, y: H - 8, "text-anchor": "middle", class: "axis-title" }, "Hour of clock-in (Kuala Lumpur time)"));
    s.append(svg("text", { x: 14, y: m.t + ih / 2, "text-anchor": "middle", class: "axis-title", transform: `rotate(-90 14 ${m.t + ih / 2})` }, "Clock-ins (count)"));
    box.append(s);
  }

  function drawLateBar(box, o, cutoff) {
    box.textContent = "";
    if (!o.records) { box.append(el("p", { class: "empty-chart", text: "No clock-ins in this period." })); return; }
    const W = Math.max(260, box.clientWidth), H = 28, gap = 2;
    const parts = [
      { name: `On time (at or before ${cutoff})`, value: o.on_time, color: "var(--ink)", text: "#FFFFFF" },
      { name: `Late (after ${cutoff})`, value: o.late, color: "var(--orange)", text: "#FFFFFF" },   // 5.6:1 on #B7410E (near-black is only 3.4:1)
    ].filter((p) => p.value > 0);
    const s = svg("svg", { width: W, height: H, viewBox: `0 0 ${W} ${H}`, role: "img",
      "aria-label": `Segmented bar: ${o.on_time} on time and ${o.late} late out of ${o.records} clock-ins (${o.late_share}% late).` });
    const usable = W - gap * (parts.length - 1);
    let x = 0;
    parts.forEach((p) => {
      const w = (p.value / o.records) * usable;
      const share = Math.round((100 * p.value) / o.records);
      const g = svg("g", {});
      g.append(svg("rect", { class: "mark hit", x, y: 0, width: Math.max(w, 1), height: H, rx: 4, fill: p.color }));
      if (w > 52) g.append(svg("text", { x: x + 10, y: 19, fill: p.text, "font-size": 14, "font-weight": 800, style: `fill:${p.text}` }, `${share}%`));
      bindTip(g, `${p.value.toLocaleString("en-GB")} (${share}%)`, p.name);
      s.append(g);
      x += w + gap;
    });
    box.append(s);
    const legend = el("div", { class: "legend" });
    [{ name: `On time (at or before ${cutoff})`, value: o.on_time, color: "var(--ink)" },
     { name: `Late (after ${cutoff})`, value: o.late, color: "var(--orange)" }].forEach((p) => {
      const key = el("span", { class: "key" });
      key.style.background = p.color;
      legend.append(el("span", {}, key, `${p.name}: `, el("b", { text: p.value.toLocaleString("en-GB") })));
    });
    box.append(legend);
  }

  function drawDeptDots(box, rows, overallMin, cutoffMin) {
    box.textContent = "";
    const pts = rows.filter((r) => r.avg_clock_in_minutes !== null);
    if (!pts.length) { box.append(el("p", { class: "empty-chart", text: "No clock-ins in this period." })); return; }
    const values = pts.map((r) => r.avg_clock_in_minutes).concat([overallMin, cutoffMin]);
    const lo = Math.floor((Math.min(...values) - 10) / 15) * 15, hi = Math.ceil((Math.max(...values) + 10) / 15) * 15;
    const W = Math.max(420, box.clientWidth), rowH = 34, m = { l: 150, r: 70, t: 26, b: 44 };
    const H = m.t + rowH * pts.length + m.b, iw = W - m.l - m.r;
    const X = (v) => m.l + ((v - lo) / (hi - lo)) * iw;
    const s = svg("svg", { width: W, height: H, viewBox: `0 0 ${W} ${H}`, role: "img",
      "aria-label": `Dot plot of average clock-in by department. ${pts.map((r) => `${r.department} ${r.avg_clock_in}`).join(", ")}. All selected records ${minutesToHHMM(overallMin)}. Late after ${minutesToHHMM(cutoffMin)}.` });
    const tickStep = hi - lo > 120 ? 30 : 15;
    for (let v = lo; v <= hi; v += tickStep) {
      s.append(svg("line", { x1: X(v), x2: X(v), y1: m.t - 6, y2: H - m.b, stroke: "var(--grid)", "stroke-width": 1 }));
      s.append(svg("text", { x: X(v), y: H - m.b + 18, "text-anchor": "middle", class: "axis-text" }, minutesToHHMM(v)));
    }
    // reference lines: late cutoff (grey hairline) and overall average (orange, the highlighted value)
    s.append(svg("line", { x1: X(cutoffMin), x2: X(cutoffMin), y1: m.t - 10, y2: H - m.b, stroke: "var(--axis)", "stroke-width": 1.5 }));
    s.append(svg("text", { x: X(cutoffMin) + 4, y: m.t - 12, class: "axis-text" }, `Late after ${minutesToHHMM(cutoffMin)}`));
    s.append(svg("line", { x1: X(overallMin), x2: X(overallMin), y1: m.t - 10, y2: H - m.b, stroke: "var(--orange)", "stroke-width": 2 }));
    const anchorLeft = X(overallMin) < X(cutoffMin);
    s.append(svg("text", { x: X(overallMin) + (anchorLeft ? -4 : 4), y: m.t - 12, "text-anchor": anchorLeft ? "end" : "start", "font-size": 13, "font-weight": 700 }, `All: ${minutesToHHMM(overallMin)}`));
    pts.forEach((r, i) => {
      const y = m.t + rowH * i + rowH / 2;
      s.append(svg("text", { x: m.l - 12, y: y + 5, "text-anchor": "end", "font-size": 14 }, r.department));
      s.append(svg("line", { x1: m.l, x2: W - m.r, y1: y, y2: y, stroke: "var(--grid)", "stroke-width": 1 }));
      const g = svg("g", {});
      g.append(svg("rect", { class: "hit", x: X(r.avg_clock_in_minutes) - 14, y: y - 14, width: 28, height: 28, fill: "transparent", rx: 6 }));
      g.append(svg("circle", { class: "mark", cx: X(r.avg_clock_in_minutes), cy: y, r: 6, fill: "var(--ink)", stroke: "var(--card)", "stroke-width": 2 }));
      bindTip(g, r.avg_clock_in, `${r.department}, ${r.records} clock-ins`);
      s.append(g);
      s.append(svg("text", { x: W - m.r + 10, y: y + 5, "font-size": 14, "font-weight": 700 }, r.avg_clock_in));
    });
    s.append(svg("text", { x: m.l + iw / 2, y: H - 8, "text-anchor": "middle", class: "axis-title" }, "Average clock-in time (Kuala Lumpur time)"));
    box.append(s);
  }

  function dashQuery() {
    const q = new URLSearchParams();
    if ($("#dbDept").value) q.set("department", $("#dbDept").value);
    if ($("#dbFrom").value) q.set("date_from", $("#dbFrom").value);
    if ($("#dbTo").value) q.set("date_to", $("#dbTo").value);
    return q;
  }

  function setPreset(days) {
    $("#dbTo").value = todayKL();
    $("#dbFrom").value = addDays(todayKL(), -(days - 1));
    $$("[data-preset]").forEach((b) => b.classList.toggle("on", Number(b.dataset.preset) === days));
  }

  async function openDashboard() {
    showView("dashboard");
    if (!$("#dbTo").value) setPreset(30);
    await loadDashboard();
  }

  async function loadDashboard() {
    const q = dashQuery();
    const view = views.dashboard;
    view.classList.add("loading-dim");        // keep the previous render while loading
    const res = await api(`/api/dashboard/summary?${q}`);
    view.classList.remove("loading-dim");
    if (!res.ok) { toast(errorText(res.body, "The dashboard could not be loaded."), "bad"); return; }
    dash = res.body;
    $("#powerBiBtn").href = `/api/dashboard/export-powerbi.xlsx?${q}`;
    renderDashboard();
  }

  function renderDashboard() {
    if (!dash) return;
    const d = dash, o = d.overall, f = d.filters;
    $("#sampleBadge").hidden = !d.includes_sample_data;
    $("#dashPeriod").textContent = `${fmtDate(f.date_from)} to ${fmtDate(f.date_to)} (${d.days} days), ${f.department || "all departments"}: ${o.records.toLocaleString("en-GB")} attendance records.` +
      (d.includes_sample_data ? " Includes sample data." : "");
    const set = (k, v) => $$(`[data-k="${k}"]`, views.dashboard).forEach((n) => (n.textContent = v));
    set("avg_clock_in", o.avg_clock_in || "-");
    set("avg_note", o.records ? `across ${o.records.toLocaleString("en-GB")} clock-ins` : "no clock-ins in this period");
    set("on_time_share", o.records ? `${(100 - o.late_share).toFixed(1)}%` : "-");
    set("on_time_note", o.records ? `${o.on_time.toLocaleString("en-GB")} of ${o.records.toLocaleString("en-GB")} at or before ${d.late_after}` : "");
    set("avg_duration", o.avg_duration || "-");
    set("duration_note", o.finished_records ? `over ${o.finished_records.toLocaleString("en-GB")} records with a clock-out` : "no finished records");
    set("missing_out", o.missing_out.toLocaleString("en-GB"));
    set("today_label", `Today, ${fmtDate(d.today.date)}`);
    set("checked_in_now", d.today.checked_in_now);
    set("checked_out", d.today.checked_out);
    set("not_checked_in", d.today.not_checked_in);
    set("today_note", `of ${d.today.employees} employees. Counts only; reload the page to update.`);
    set("late_sub", `Share of clock-ins in the period. Late means after ${d.late_after}.`);
    $("#cutoffInput").value = d.late_after;

    drawHistogram($("#histChart"), d.clock_ins_by_hour);
    const ht = $("#histTable");
    ht.textContent = "";
    d.clock_ins_by_hour.forEach((h) => ht.append(el("tr", {}, el("td", { text: `${h.label} to ${h.label.slice(0, 2)}:59` }), el("td", { class: "num", text: h.count }))));
    drawLateBar($("#lateChart"), o, d.late_after);
    drawDeptDots($("#deptChart"), d.by_department, o.avg_clock_in_minutes || 0, d.late_after_minutes);
    const dt = $("#deptTable");
    dt.textContent = "";
    if (!d.by_department.length) dt.append(el("tr", {}, el("td", { colspan: 6, class: "empty", text: "No records in this period." })));
    d.by_department.forEach((r) => dt.append(el("tr", {},
      el("td", { text: r.department }), el("td", { class: "num", text: r.records.toLocaleString("en-GB") }),
      el("td", { class: "num", text: r.avg_clock_in }), el("td", { class: "num", text: `${r.late_share.toFixed(1)}% (${r.late})` }),
      el("td", { class: "num", text: r.avg_duration || "-" }), el("td", { class: "num", text: r.missing_out }))));
  }

  $("#dashFilters").addEventListener("submit", (e) => {
    e.preventDefault();
    $$("[data-preset]").forEach((b) => b.classList.remove("on"));
    loadDashboard();
  });
  $$("[data-preset]").forEach((b) => b.addEventListener("click", () => { setPreset(Number(b.dataset.preset)); loadDashboard(); }));
  $("#cutoffForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    const [h, m] = $("#cutoffInput").value.split(":").map(Number);
    const res = await api("/api/settings/late_after_minutes", {
      method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ value: h * 60 + m }),
    });
    if (!res.ok) { toast(errorText(res.body, "The cutoff could not be saved."), "bad"); return; }
    toast(`Late cutoff saved: a clock-in after ${$("#cutoffInput").value} now counts as late.`);
    await loadDashboard();
  });
  let resizeTimer = null;
  window.addEventListener("resize", () => {
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(() => { if (!views.dashboard.hidden) renderDashboard(); }, 150);
  });

  // ── Start ──────────────────────────────────────────────────────────────
  (async function boot() {
    const res = await api("/api/auth/me");
    if (!res.ok) { afterLogin = location.hash && location.hash !== "#/login" ? location.hash : "#/history"; showLogin(); return; }
    me = res.body;
    await loadLookups();
    route();
  })();
})();
