// FaceTrack kiosk (plain JavaScript, no build step).
//
// Privacy: camera frames are drawn into an in-memory canvas, sent once to
// /api/kiosk/scan as 640x480 JPEGs (quality 0.9) and the canvas is cleared.
// Each scan sends a short window of frames (GET /api/kiosk/config, default 3,
// 100 ms apart); the server accepts the face only if every frame looks live.
// Nothing is written to localStorage, sessionStorage, IndexedDB or cookies.
//
// Preview mode (?preview=<screen>) shows any screen with sample data and makes
// no requests at all, so nothing can reach the database.
(function () {
  "use strict";

  const TZ = "Asia/Kuala_Lumpur";        // office time zone (same as the server)
  const ENTRANCES = { welcome: "Welcome Door", second: "Second Door" };
  const RESULT_TIMEOUT_S = 30;           // return to Start after inactivity on result screens
  const NO_FACE_GIVE_UP_MS = 12000;      // keep looking for a face this long, then show tips
  const SCAN_TARGET_MS = 3000;           // NFR1 target, drives the progress bar
  const FAILS_BEFORE_FRONT_DESK = 3;     // brief section 5
  const FRAME_W = 640, FRAME_H = 480, JPEG_QUALITY = 0.9;

  const params = new URLSearchParams(location.search);
  const entranceKey = (params.get("entrance") || "").toLowerCase();
  const previewName = params.get("preview");
  const PREVIEW = previewName !== null;
  const entranceName = ENTRANCES[entranceKey] || (PREVIEW ? ENTRANCES.welcome : null);

  const $ = (sel, root) => (root || document).querySelector(sel);
  const $$ = (sel, root) => Array.from((root || document).querySelectorAll(sel));
  const screens = Object.fromEntries($$("[data-screen]").map((s) => [s.dataset.screen, s]));

  let current = null;
  let view = {};            // data shown on the current screen
  let failCount = 0;        // failed tries in a row on this kiosk (memory only)
  let stream = null;        // camera stream, open only on Start and Scanning
  let scanAbort = null;     // AbortController for the scan in flight
  let tickTimer = null;     // live working-time timer
  let countdown = { timer: null, left: RESULT_TIMEOUT_S };
  let windowCfg = { frames: 3, interval_ms: 100 };  // liveness window, read from the server
  let lockTimer = null;     // countdown while the kiosk is locked
  let clockSkewMs = 0;      // server time minus browser time, for the timer
  let previewClock = null;  // preview only: a fixed sample time of day that still ticks

  // ── Formatting (always office time, whatever the kiosk's own time zone) ──
  const fmtTime = (iso) => new Intl.DateTimeFormat("en-US", { hour: "2-digit", minute: "2-digit", hour12: true, timeZone: TZ }).format(new Date(iso));
  const fmtDate = (iso) => new Intl.DateTimeFormat("en-GB", { weekday: "long", day: "numeric", month: "long", year: "numeric", timeZone: TZ }).format(new Date(iso));
  const hourInTz = (d) => Number(new Intl.DateTimeFormat("en-GB", { hour: "2-digit", hour12: false, timeZone: TZ }).format(d));
  const pad = (n) => String(n).padStart(2, "0");
  function hms(ms) {
    const s = Math.max(0, Math.floor(ms / 1000));
    return `${pad(Math.floor(s / 3600))}:${pad(Math.floor((s % 3600) / 60))}:${pad(s % 60)}`;
  }
  const now = () => previewClock ? previewClock.at + (Date.now() - previewClock.set) : Date.now() + clockSkewMs;
  // Greeting for the check-out screen, from the clock-out time (or now)
  function greeting(iso) {
    const h = hourInTz(iso ? new Date(iso) : new Date(now()));
    return h < 12 ? "Have a good day" : h < 17 ? "Have a good afternoon" : "Have a good evening";
  }

  // ── Screen switching ──
  function show(name, data) {
    if (!screens[name]) name = "start";
    if (data) view = data;
    if (name !== "locked") clearInterval(lockTimer);
    Object.values(screens).forEach((s) => (s.hidden = true));
    const el = screens[name];
    el.hidden = false;
    current = name;
    $("#cue").textContent = el.dataset.cue || "";
    bind(el);
    renderDoors(el);
    $$("[data-repeat-fail]", el).forEach((p) => (p.hidden = failCount < FAILS_BEFORE_FRONT_DESK));
    // the repeat-failure notice already says this, so hide the duplicate line
    $$("[data-trouble]", el).forEach((p) => (p.hidden = failCount >= FAILS_BEFORE_FRONT_DESK));
    emphasiseFrontDesk(el);
    if (name === "start" || name === "scanning") openCamera(); else closeCamera();
    startTicking(name);
    startCountdown(el);
    if (PREVIEW) $("#previewSelect").value = name;
    window.scrollTo(0, 0);
  }

  function bind(el) {
    const v = derived();
    $$("[data-bind]", el).forEach((node) => {
      const key = node.dataset.bind;
      if (v[key] !== undefined && v[key] !== null) node.textContent = v[key];
    });
    const offer = $("[data-guide-offer]", el);
    if (offer) offer.hidden = !view.offer_guide;
  }

  // Values for display, all derived from the API response (never typed in)
  function derived() {
    const v = Object.assign({}, view);
    v.not_identified_text = view.not_identified_text ||
      "We couldn’t match your face to a registered employee. Your attendance has not been recorded.";
    if (view.clock_in) {
      v.clock_in_time = fmtTime(view.clock_in);
      v.clock_in_date = fmtDate(view.clock_in);
    }
    if (view.expected_clock_out) v.expected_time = fmtTime(view.expected_clock_out);
    if (view.clock_out) v.clock_out_time = fmtTime(view.clock_out);
    Object.assign(v, timerValues());
    if (view.full_name) {
      const already = view.state === "already_checked_out";
      v.checkout_badge = already ? "Already checked out" : "Checked out";
      v.checkout_title = already ? `You have already checked out today, ${view.full_name}` : `${greeting(view.clock_out)}, ${view.full_name}!`;
      v.checkout_sub = already ? "No new record was made. Here is today’s summary." : "Your attendance record has been updated.";
    }
    return v;
  }

  // Live timer: calculated here in the browser from clock_in (NFR11: not exposed anywhere else)
  function timerValues() {
    if (!view.clock_in || !view.expected_clock_out) return {};
    const t = now();
    const elapsed = t - new Date(view.clock_in).getTime();
    const remaining = new Date(view.expected_clock_out).getTime() - t;
    return {
      elapsed: hms(elapsed),
      remaining: hms(remaining),
      remaining_label: remaining > 0 ? "time remaining" : "Required 9 hours reached",
    };
  }

  function startTicking(name) {
    clearInterval(tickTimer);
    if (name !== "checked-in" && name !== "already-checked-in") return;
    tickTimer = setInterval(() => {
      const v = timerValues();
      $$("[data-bind=elapsed], [data-bind=remaining], [data-bind=remaining_label]", screens[current])
        .forEach((n) => (n.textContent = v[n.dataset.bind]));
    }, 250);
  }

  // Simulated door unlock (FR7). Built with DOM calls; only fixed text is used as markup.
  const UNLOCK_SVG = '<svg viewBox="0 0 24 24" aria-hidden="true"><rect x="4" y="11" width="16" height="10" rx="2" fill="currentColor"/><path class="shackle" d="M8 11V7a4 4 0 0 1 8 0" fill="none" stroke="currentColor" stroke-width="2.4"/></svg>';
  const LOCK_SVG = '<svg viewBox="0 0 24 24" aria-hidden="true"><rect x="4" y="11" width="16" height="10" rx="2" fill="currentColor"/><path d="M8 11V7a4 4 0 0 1 8 0v4" fill="none" stroke="currentColor" stroke-width="2.4"/></svg>';
  function renderDoors(el) {
    $$("[data-door]", el).forEach((d) => {
      d.innerHTML = UNLOCK_SVG;
      d.append(`Door unlocked · ${entranceName || "Entrance"} `);
      const sim = document.createElement("span");
      sim.className = "sim";
      sim.textContent = "(simulated)";
      d.append(sim);
      d.hidden = !view.door_unlocked && !PREVIEW;
    });
    $$("[data-door-locked]", el).forEach((d) => {
      d.innerHTML = LOCK_SVG;
      d.append(`Door stays locked · ${entranceName || "Entrance"}`);
    });
  }

  // After repeated failures, the front desk becomes the main suggested action
  function emphasiseFrontDesk(el) {
    const many = failCount >= FAILS_BEFORE_FRONT_DESK;
    $$("[data-front]", el).forEach((b) => b.classList.toggle("btn-primary", many));
    $$("[data-retry]", el).forEach((b) => b.classList.toggle("btn-primary", !many));
  }

  // ── Inactivity countdown on result screens ──
  function startCountdown(el) {
    clearInterval(countdown.timer);
    const label = $("[data-countdown]", el);
    if (!el.hasAttribute("data-result") || !label) return;
    countdown.left = RESULT_TIMEOUT_S;
    const paint = () => {
      label.textContent = "";
      label.append("Back to start in ");
      const b = document.createElement("b");
      b.textContent = `${countdown.left} s`;
      label.append(b, PREVIEW ? " (paused in preview)" : ". Tap to stay.");
    };
    paint();
    if (PREVIEW) return;
    countdown.timer = setInterval(() => {
      countdown.left -= 1;
      if (countdown.left <= 0) { goHome(); return; }
      paint();
    }, 1000);
  }
  ["pointerdown", "keydown", "touchstart"].forEach((ev) =>
    document.addEventListener(ev, () => { countdown.left = RESULT_TIMEOUT_S; }, { passive: true }));

  function goHome() {
    clearInterval(countdown.timer);
    clearInterval(tickTimer);
    view = PREVIEW ? sample("start") : {};   // clear the employee's details from the screen
    $$("[data-bind]").forEach((n) => { if (!PREVIEW) n.textContent = ""; });
    show("start");
  }

  // ── Camera ──
  function setCameraBadge(text, ok) {
    const b = $("#cameraBadge");
    b.textContent = text;
    b.className = "badge" + (ok ? " badge-ok" : "");
  }

  async function openCamera() {
    if (PREVIEW) { setCameraBadge("Camera off in preview", false); return; }
    if (stream && stream.active) { attachStream(); return; }
    setCameraBadge("Starting camera", false);
    $("#cameraHint").textContent = "If the browser asks, choose Allow to use the camera.";
    $("#startScanBtn").disabled = true;
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      cameraProblem("This page cannot use the camera",
        "The kiosk must be opened as http://localhost or over HTTPS for the browser to allow the camera.");
      return;
    }
    try {
      stream = await navigator.mediaDevices.getUserMedia({
        audio: false,
        video: { width: { ideal: FRAME_W }, height: { ideal: FRAME_H }, aspectRatio: { ideal: 4 / 3 }, facingMode: "user" },
      });
      if (current !== "start" && current !== "scanning") { closeCamera(); return; }
      attachStream();
      setCameraBadge("Camera ready", true);
      $("#cameraHint").textContent = "Position your face inside the oval.";
      $("#startScanBtn").disabled = false;
    } catch (err) {
      const name = err && err.name;
      if (name === "NotAllowedError" || name === "SecurityError") {
        cameraProblem("Camera access is blocked", "The browser was not allowed to use the camera on this kiosk. A member of staff can allow camera access in the browser settings.");
      } else if (name === "NotFoundError" || name === "OverconstrainedError") {
        cameraProblem("No camera was found", "The kiosk camera seems to be unplugged or switched off.");
      } else if (name === "NotReadableError") {
        cameraProblem("The camera is busy", "Another program is using the camera. Close it, then try again.");
      } else {
        cameraProblem("FaceTrack cannot use the camera", "Something stopped the camera from starting.");
      }
    }
  }

  function attachStream() {
    $$("[data-video]").forEach((v) => { if (v.srcObject !== stream) v.srcObject = stream; });
    $$("[data-cam-placeholder]").forEach((p) => (p.hidden = true));
  }

  function closeCamera() {
    if (stream) stream.getTracks().forEach((t) => t.stop());
    stream = null;
    $$("[data-video]").forEach((v) => (v.srcObject = null));
    $$("[data-cam-placeholder]").forEach((p) => (p.hidden = false));
  }

  function cameraProblem(title, detail) {
    closeCamera();
    show("camera-denied", { camera_title: title, camera_detail: detail });
  }

  document.addEventListener("visibilitychange", () => {
    if (document.hidden) { cancelScan(); closeCamera(); }
    else if (current === "start") openCamera();
  });

  // Draw the current video frame into a 640x480 canvas, keeping its aspect ratio
  // (black bars if needed), and return it as a JPEG. The canvas is then cleared.
  function grabFrame() {
    const video = $("[data-video]", screens.scanning);
    const vw = video.videoWidth, vh = video.videoHeight;
    if (!vw || !vh) return Promise.resolve(null);
    const canvas = $("#grab");
    const ctx = canvas.getContext("2d");
    const scale = Math.min(FRAME_W / vw, FRAME_H / vh);
    const w = Math.round(vw * scale), h = Math.round(vh * scale);
    ctx.fillStyle = "#000";
    ctx.fillRect(0, 0, FRAME_W, FRAME_H);
    ctx.drawImage(video, (FRAME_W - w) / 2, (FRAME_H - h) / 2, w, h);
    return new Promise((resolve) => canvas.toBlob((blob) => {
      ctx.clearRect(0, 0, FRAME_W, FRAME_H);
      resolve(blob);
    }, "image/jpeg", JPEG_QUALITY));
  }

  // The frames of one scan (the liveness window), windowCfg.interval_ms apart.
  async function grabWindow(abort) {
    const blobs = [];
    for (let i = 0; i < windowCfg.frames; i++) {
      if (i) await sleep(windowCfg.interval_ms, abort);
      const blob = await grabFrame();
      if (!blob) return null;
      blobs.push(blob);
    }
    return blobs;
  }

  async function loadWindowConfig() {
    if (PREVIEW) return;
    try {
      const res = await fetch("/api/kiosk/config");
      if (res.ok) windowCfg = await res.json();
    } catch (e) { /* keep the defaults; the server reports a mismatch */ }
  }

  // ── Scan ──
  function setScanStatus(text, help) {
    $("#scanStatus").textContent = text;
    if (help) $("#scanHelp").textContent = help;
  }

  async function startScan() {
    show("scanning");
    setScanStatus("Identifying you...", "Please stay still. This takes a few seconds.");
    const bar = $("#scanBar");
    bar.style.width = "0";
    if (PREVIEW) { bar.style.width = "60%"; return; }

    cancelScan();
    const abort = new AbortController();
    scanAbort = abort;
    const started = performance.now();
    const progress = setInterval(() => {
      bar.style.width = Math.min(95, ((performance.now() - started) / SCAN_TARGET_MS) * 90) + "%";
    }, 100);

    try {
      // wait for the camera to deliver frames
      const video = $("[data-video]", screens.scanning);
      for (let i = 0; i < 50 && !(video.videoWidth > 0); i++) await sleep(100, abort);

      while (!abort.signal.aborted) {
        const blobs = await grabWindow(abort);
        if (!blobs) { await sleep(200, abort); continue; }
        const form = new FormData();
        form.append("entrance", entranceKey);
        blobs.forEach((b, i) => form.append("image", b, `frame${i + 1}.jpg`));
        blobs.length = 0;
        const res = await fetch("/api/kiosk/scan", { method: "POST", body: form, signal: abort.signal });
        const body = await res.json().catch(() => ({}));
        if (abort.signal.aborted) return;
        if (!res.ok) throw new Error(body.detail || "Scan failed");
        if (body.server_time) clockSkewMs = new Date(body.server_time).getTime() - Date.now();

        if (body.state === "no_face") {
          if (body.hint === "move_closer") setScanStatus("Please move closer", "Step closer so your face fills the oval.");
          else if (body.hint === "hold_still") setScanStatus("Please hold still", "Keep looking at the camera for a moment.");
          else setScanStatus("Looking for your face...", "Look at the camera and keep your face inside the oval.");
          if (performance.now() - started > NO_FACE_GIVE_UP_MS) {
            failCount += 1;
            show("not-identified", { not_identified_text: "We couldn’t see a face clearly enough to scan. Your attendance has not been recorded." });
            return;
          }
          await sleep(300, abort);
          continue;
        }
        bar.style.width = "100%";
        handleResult(body);
        return;
      }
    } catch (err) {
      if (abort.signal.aborted) return;
      failCount += 1;
      show("not-identified", { not_identified_text: "The kiosk could not complete the scan. Please try again, or use the front desk." });
    } finally {
      clearInterval(progress);
      if (scanAbort === abort) scanAbort = null;
    }
  }

  // The server locked this entrance's kiosk after repeated failed scans.
  function showLocked(seconds) {
    show("locked", {});
    let left = Math.max(1, Math.round(seconds || 30));
    const label = $("[data-lock-left]", screens.locked);
    label.textContent = String(left);
    if (PREVIEW) return;
    lockTimer = setInterval(() => {
      left -= 1;
      if (left <= 0) { clearInterval(lockTimer); goHome(); return; }
      label.textContent = String(left);
    }, 1000);
  }

  function handleResult(body) {
    if (body.state === "locked") { showLocked(body.lockout_seconds); return; }
    if (body.lockout_seconds) { failCount += 1; showLocked(body.lockout_seconds); return; }  // this failure locked it
    switch (body.state) {
      case "checked_in": failCount = 0; show("checked-in", body); break;
      case "already_checked_in": failCount = 0; show("already-checked-in", body); break;
      case "already_checked_out": failCount = 0; show("checked-out", body); break;
      case "spoof_detected":
        failCount += 1;
        show("spoof", body);
        $("[data-spoof-clear]", screens.spoof).hidden = !!body.borderline;
        $("[data-spoof-borderline]", screens.spoof).hidden = !body.borderline;
        break;
      default: failCount += 1; show("not-identified", body);
    }
  }

  function cancelScan() {
    if (scanAbort) scanAbort.abort();
    scanAbort = null;
  }

  function sleep(ms, abort) {
    return new Promise((resolve, reject) => {
      const t = setTimeout(resolve, ms);
      if (abort) abort.signal.addEventListener("abort", () => { clearTimeout(t); reject(new DOMException("aborted", "AbortError")); }, { once: true });
    });
  }

  // ── Check out (needs the fresh token from the "already checked in" scan) ──
  async function checkout() {
    const el = screens["already-checked-in"];
    const errorBox = $("[data-checkout-error]", el);
    errorBox.hidden = true;
    if (PREVIEW) { show("checked-out", sample("checked-out")); return; }
    const btn = $("#checkoutBtn");
    btn.disabled = true;
    try {
      const res = await fetch("/api/kiosk/checkout", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ employee_id: view.employee_id, scan_token: view.scan_token }),
      });
      const body = await res.json().catch(() => ({}));
      if (res.ok) { show("checked-out", Object.assign(body, { door_unlocked: true })); return; }
      errorBox.textContent = body.detail || "Check-out did not work. Please scan your face again.";
      errorBox.hidden = false;
      if (res.status === 403) {   // token used or expired: a fresh scan is needed
        setTimeout(() => { if (current === "already-checked-in") startScan(); }, 2500);
      }
    } catch (e) {
      errorBox.textContent = "The kiosk could not reach FaceTrack. Please try again or use the front desk.";
      errorBox.hidden = false;
    } finally {
      btn.disabled = false;
    }
  }

  // ── Buttons ──
  document.addEventListener("click", (e) => {
    const go = e.target.closest("[data-go]");
    if (go) { cancelScan(); show(go.dataset.go, keepEmployee(go.dataset.go)); return; }
    const act = e.target.closest("[data-action]");
    if (!act) return;
    switch (act.dataset.action) {
      case "start-scan": startScan(); break;
      case "cancel-scan": cancelScan(); show("start"); break;
      case "checkout": checkout(); break;
      case "home": cancelScan(); goHome(); break;
      case "guide-done": goHome(); break;
      case "retry-camera": closeCamera(); show("start"); break;
    }
  });

  // Info screens do not need the employee's details; drop them when leaving a result.
  function keepEmployee(target) {
    if (PREVIEW) return sample(target);
    return target.startsWith("guide") || target === "help" || target === "privacy" || target === "front-desk" || target === "flow-map" ? {} : view;
  }

  // ── Preview mode: sample data, no requests ──
  // Sample times match the low-fi: clock-in 09:00, expected clock-out 06:00 PM. The preview
  // clock is set to a fixed time after 09:00, so the timer starts at the low-fi values and ticks.
  function sample(name) {
    const day = new Date();
    const cin = Date.UTC(day.getUTCFullYear(), day.getUTCMonth(), day.getUTCDate(), 1, 0);  // 09:00 in Kuala Lumpur
    const iso = (ms) => new Date(ms).toISOString();
    const setClock = (sinceNine) => { previewClock = { at: cin + sinceNine * 1000, set: Date.now() }; };
    const person = { full_name: "Maya Calloway", employee_id: "EMP-1042", department: "Engineering", entrance: entranceName || "Welcome Door" };
    const nineH = 9 * 3600 * 1000;
    switch (name) {
      case "checked-in":
        setClock(12);                              // 00:00:12 elapsed
        return Object.assign({ state: "checked_in", clock_in: iso(cin), expected_clock_out: iso(cin + nineH), door_unlocked: true, offer_guide: true }, person);
      case "already-checked-in":
        setClock(2 * 3600 + 14 * 60 + 36);         // 02:14:36 elapsed
        return Object.assign({ state: "already_checked_in", clock_in: iso(cin), expected_clock_out: iso(cin + nineH), door_unlocked: true, scan_token: "preview" }, person);
      case "checked-out":
      case "already-checked-out": {
        setClock(9 * 3600);
        return Object.assign({ state: name === "checked-out" ? "checked_out" : "already_checked_out",
          clock_in: iso(cin), clock_out: iso(cin + nineH), expected_clock_out: iso(cin + nineH), duration: "9h 00m", door_unlocked: true }, person);
      }
      case "camera-denied":
        return { camera_title: "Camera access is blocked", camera_detail: "The browser was not allowed to use the camera on this kiosk. A member of staff can allow camera access in the browser settings." };
      default:
        return {};
    }
  }

  function setupPreview() {
    const names = Object.keys(screens).filter((n) => n !== "setup").concat(["already-checked-out", "repeat-fail", "spoof-borderline"]);
    const select = $("#previewSelect");
    names.forEach((n) => { const o = document.createElement("option"); o.value = n; o.textContent = n; select.append(o); });
    select.addEventListener("change", () => openPreview(select.value));
    $("#previewBar").hidden = false;
    openPreview(previewName);
  }

  function openPreview(name) {
    failCount = 0;
    if (name === "already-checked-out") { show("checked-out", sample(name)); $("#previewSelect").value = name; return; }
    if (name === "repeat-fail") { failCount = FAILS_BEFORE_FRONT_DESK; show("not-identified", {}); $("#previewSelect").value = name; return; }
    if (name === "scanning") { show("scanning", {}); $("#scanBar").style.width = "60%"; return; }
    if (name === "locked") { showLocked(30); return; }
    if (name === "spoof-borderline") { handleResult({ state: "spoof_detected", borderline: true }); $("#previewSelect").value = name; return; }
    if (name === "spoof") { handleResult({ state: "spoof_detected" }); return; }
    show(screens[name] ? name : "start", sample(name));
  }

  // ── Start ──
  $("#kioskLabel").textContent = `Kiosk · ${entranceName || "Not set up"}`;
  if (PREVIEW) setupPreview();
  else if (!entranceName) show("setup");
  else { loadWindowConfig(); show("start"); }
})();
