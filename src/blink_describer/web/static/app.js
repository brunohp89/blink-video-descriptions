// Service worker registration and push subscription toggle.
"use strict";

function toast(text) {
  const el = document.createElement("div");
  el.className = "toast";
  el.textContent = text;
  document.body.appendChild(el);
  setTimeout(() => el.remove(), 3500);
}

function keyToBytes(base64url) {
  const padded = (base64url + "=".repeat((4 - (base64url.length % 4)) % 4))
    .replace(/-/g, "+").replace(/_/g, "/");
  return Uint8Array.from(atob(padded), (c) => c.charCodeAt(0));
}

async function api(method, path, body) {
  const response = await fetch(path, {
    method,
    credentials: "same-origin",
    headers: { "Content-Type": "application/json", "X-Requested-With": "fetch" },
    body: body ? JSON.stringify(body) : undefined,
  });
  if (!response.ok) throw new Error(`${path}: HTTP ${response.status}`);
  return response.json();
}

async function currentSubscription(registration) {
  return registration.pushManager.getSubscription();
}

async function setupPush() {
  const toggle = document.getElementById("push-toggle");
  const testButton = document.getElementById("push-test");
  if (!toggle || !("serviceWorker" in navigator) || !("PushManager" in window)) return;
  const registration = await navigator.serviceWorker.ready;
  const { publicKey } = await api("GET", "/api/push/key");
  if (!publicKey) return;

  async function refresh() {
    const sub = await currentSubscription(registration);
    const on = Boolean(sub) && Notification.permission === "granted";
    toggle.classList.toggle("off", !on);
    toggle.setAttribute("aria-label", on ? "Notifiche attive" : "Attiva notifiche");
    toggle.title = on ? "Notifiche attive (tocca per disattivare)" : "Attiva notifiche";
    if (testButton) testButton.hidden = !on;
    return on;
  }

  toggle.hidden = false;
  await refresh();
  toggle.addEventListener("click", async () => {
    try {
      const sub = await currentSubscription(registration);
      if (sub && Notification.permission === "granted") {
        await api("DELETE", "/api/push/subscription", sub.toJSON());
        await sub.unsubscribe();
        toast("Notifiche disattivate su questo telefono");
      } else {
        const permission = await Notification.requestPermission();
        if (permission !== "granted") {
          toast("Permesso negato: attivalo dalle impostazioni del telefono");
          return;
        }
        const created = await registration.pushManager.subscribe({
          userVisibleOnly: true,
          applicationServerKey: keyToBytes(publicKey),
        });
        await api("POST", "/api/push/subscription", created.toJSON());
        toast("Notifiche attive su questo telefono");
      }
    } catch (error) {
      toast("Errore: " + error.message);
    }
    await refresh();
  });

  if (testButton) {
    testButton.addEventListener("click", async () => {
      try {
        await api("POST", "/api/push/test");
        toast("Notifica di prova inviata");
      } catch (error) {
        toast("Errore: " + error.message);
      }
    });
  }
}

function setupBalanceForm() {
  const form = document.getElementById("balance-form");
  if (!form) return;
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const amount = Number.parseFloat(form.elements.amount.value.replace(",", "."));
    if (!Number.isFinite(amount) || amount < 0) {
      toast("Importo non valido");
      return;
    }
    try {
      await api("POST", "/api/balance", { amount_usd: amount });
      window.location.reload();
    } catch (error) {
      toast("Errore: " + error.message);
    }
  });
}

setupBalanceForm();

function setupPauseToggles() {
  for (const button of document.querySelectorAll("[data-pause-camera]")) {
    button.addEventListener("click", async () => {
      const camera = button.dataset.pauseCamera || null;
      const paused = button.dataset.paused !== "true";
      const what = camera || "tutte le camere";
      if (paused && !window.confirm(`Mettere in pausa l'analisi AI per ${what}? Niente descrizioni né notifiche finché non riprendi.`)) return;
      try {
        await api("POST", "/api/pause", { camera, paused });
        window.location.reload();
      } catch (error) {
        toast("Errore: " + error.message);
      }
    });
  }
}

function setupDescribeButton() {
  const button = document.querySelector("[data-describe-clip]");
  if (!button) return;
  button.addEventListener("click", async () => {
    if (button.dataset.reanalyse === "true" &&
        !window.confirm("Rianalizzare questa clip? Costa al massimo circa 1 centesimo e sostituisce la descrizione attuale.")) return;
    button.disabled = true;
    try {
      await api("POST", `/api/clip/${button.dataset.describeClip}/describe`);
      toast("Analisi richiesta: ricarica tra poco");
      button.textContent = "⏳ Analisi richiesta…";
    } catch (error) {
      button.disabled = false;
      toast("Errore: " + error.message);
    }
  });
}

function setupWho() {
  for (const el of document.querySelectorAll("[data-who]")) {
    el.addEventListener("click", async (event) => {
      event.preventDefault();
      try {
        await api("POST", "/api/me", { name: el.dataset.who });
        window.location.reload();
      } catch (error) {
        toast("Errore: " + error.message);
      }
    });
  }
  for (const el of document.querySelectorAll("[data-copy-from]")) {
    el.addEventListener("click", async () => {
      const clip = document.getElementById("feedback-form").dataset.clip;
      try {
        await api("POST", `/api/clip/${clip}/feedback`, { correct: true, copy_from: el.dataset.copyFrom });
        window.location.reload();
      } catch (error) {
        toast("Errore: " + error.message);
      }
    });
  }
}

function setupFeedback() {
  const ok = document.querySelector("[data-feedback-ok]");
  const open = document.querySelector("[data-feedback-open]");
  const form = document.getElementById("feedback-form");
  if (!ok || !open || !form) return;
  const clip = form.dataset.clip;

  async function send(body) {
    try {
      await api("POST", `/api/clip/${clip}/feedback`, body);
      window.location.reload();
    } catch (error) {
      toast("Errore: " + error.message);
    }
  }

  ok.addEventListener("click", () => send({ correct: true }));
  open.addEventListener("click", () => {
    form.hidden = !form.hidden;
    if (!form.hidden) form.scrollIntoView({ behavior: "smooth", block: "start" });
  });
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    const data = new FormData(form);
    send({
      correct: false,
      people_outside: Number(data.get("people_outside") || 0),
      people_inside: Number(data.get("people_inside") || 0),
      animals: data.getAll("animals"),
      vehicles: data.has("vehicles"),
      package: data.has("package"),
      unusual: data.has("unusual"),
      note: String(data.get("note") || ""),
    });
  });
}

async function setupPhonePrefs() {
  const panel = document.getElementById("phone-prefs");
  const switches = panel ? [...panel.querySelectorAll("input[data-pref]")] : [];
  if (!switches.length || !("serviceWorker" in navigator) || !("PushManager" in window)) return;
  const registration = await navigator.serviceWorker.ready;
  const sub = await registration.pushManager.getSubscription();
  if (!sub || Notification.permission !== "granted") return;  // no notifications here
  try {
    const prefs = await api("POST", "/api/push/prefs", { endpoint: sub.endpoint });
    for (const input of switches) input.checked = Boolean(prefs[input.dataset.pref]);
    panel.hidden = false;
  } catch (error) {
    return;  // not registered on the server (e.g. turned off): nothing to choose
  }
  const said = {
    digest: ["Riepilogo serale attivo", "Riepilogo serale disattivato"],
    system: ["Avvisi di sistema attivi", "Avvisi di sistema disattivati"],
  };
  for (const input of switches) {
    input.addEventListener("change", async () => {
      const name = input.dataset.pref;
      try {
        await api("POST", "/api/push/prefs", { endpoint: sub.endpoint, [name]: input.checked });
        toast(`${said[name][input.checked ? 0 : 1]} su questo telefono`);
      } catch (error) {
        input.checked = !input.checked;
        toast("Errore: " + error.message);
      }
    });
  }
}

// Swipe left or right to move between the Video, Cerca and Diagnostica tabs. The page
// follows the finger; past a third of the screen, or after a quick flick, it moves on.
// Tapping a tab works as before; both record the direction for the slide in nav.js.
function setupTabSwipe() {
  const tabs = [...document.querySelectorAll(".tabs .tab")];
  const current = tabs.findIndex((tab) => tab.classList.contains("active"));
  if (current < 0) return;
  const body = document.body;
  const EDGE = 24;  // leave the screen edges to the phone's own back gesture

  function remember(dir) {
    try {
      sessionStorage.setItem("tab-nav", JSON.stringify({ dir, at: Date.now() }));
    } catch (error) {
      // no storage: the page still changes, only without the slide
    }
  }

  tabs.forEach((tab, index) => {
    tab.addEventListener("click", () => {
      if (index !== current) remember(index > current ? "next" : "prev");
    });
  });

  function ignored(target, x) {
    if (x < EDGE || x > window.innerWidth - EDGE) return true;
    for (let el = target; el && el !== body; el = el.parentElement) {
      if (el.matches("input, textarea, select, video, .tabs")) return true;
      if (el.scrollWidth > el.clientWidth + 1) {
        const overflow = getComputedStyle(el).overflowX;
        if (overflow === "auto" || overflow === "scroll") return true;  // e.g. a row of filters
      }
    }
    return false;
  }

  const indicator = document.querySelector(".tab-indicator");
  const still = window.matchMedia("(prefers-reduced-motion: reduce)");
  let moving = [];  // the blocks below the tabs, collected when a swipe starts

  // Transforms set on the few blocks directly: cheaper than a CSS variable on <body>,
  // which would restyle the whole page on every finger move.
  function show(dx, opacity) {
    if (still.matches) return;
    for (const el of moving) {
      el.style.transform = dx ? `translateX(${dx}px)` : "";
      el.style.opacity = opacity === undefined ? "" : String(opacity);
    }
    if (indicator) {
      const progress = -dx / window.innerWidth;
      indicator.style.transform = progress ? `translateX(calc(${progress} * (100% + 4px)))` : "";
    }
  }

  function reset() {
    body.classList.remove("swiping", "swipe-settle");
    for (const el of moving) {
      el.style.transform = "";
      el.style.opacity = "";
    }
    if (indicator) indicator.style.transform = "";
  }

  function settleBack() {
    body.classList.add("swipe-settle");
    show(0);
    setTimeout(reset, 220);
  }

  // Released towards a tab: finish the movement at once instead of waiting, frozen,
  // for the new page to arrive; the bar lands on the new tab meanwhile.
  function leave(sign) {
    body.classList.add("swipe-settle");
    show(sign * window.innerWidth * 0.35, 0);
    if (indicator && !still.matches) indicator.style.transform = `translateX(calc(${-sign} * (100% + 4px)))`;
  }

  const prefetched = new Set();
  function prefetch(href) {
    if (prefetched.has(href)) return;
    prefetched.add(href);
    const link = document.createElement("link");
    link.rel = "prefetch";
    link.href = href;
    document.head.appendChild(link);
  }

  let start = null;  // {x, y, t} of the touch, null when not tracking
  let axis = null;   // "x" once the gesture is horizontal
  let dx = 0;
  let target = -1;

  document.addEventListener("touchstart", (event) => {
    start = null;
    axis = null;
    if (event.touches.length !== 1 || body.classList.contains("swipe-settle")) return;
    const touch = event.touches[0];
    if (ignored(event.target, touch.clientX)) return;
    start = { x: touch.clientX, y: touch.clientY, t: event.timeStamp };
  }, { passive: true });

  document.addEventListener("touchmove", (event) => {
    if (!start) return;
    if (event.touches.length !== 1) {
      start = null;
      if (axis === "x") settleBack();
      return;
    }
    const touch = event.touches[0];
    const moveX = touch.clientX - start.x;
    const moveY = touch.clientY - start.y;
    if (!axis) {
      if (Math.abs(moveX) < 10 && Math.abs(moveY) < 10) return;
      if (Math.abs(moveX) < Math.abs(moveY) * 1.2 || !event.cancelable) {
        start = null;  // a vertical scroll: leave it to the browser
        return;
      }
      axis = "x";
      moving = [...body.children].filter((el) => !el.matches(".topbar, .tabs, .toast, script"));
      body.classList.add("swiping");
    }
    event.preventDefault();
    target = current + (moveX < 0 ? 1 : -1);
    const exists = target >= 0 && target < tabs.length;
    if (exists) prefetch(tabs[target].href);
    // No tab on that side: the page gives a little and springs back.
    dx = exists ? moveX : Math.sign(moveX) * Math.min(Math.abs(moveX) * 0.25, 60);
    show(dx);
  }, { passive: false });

  function end(event) {
    if (!start || axis !== "x") {
      start = null;
      return;
    }
    const elapsed = Math.max(event.timeStamp - start.t, 1);
    start = null;
    const exists = target >= 0 && target < tabs.length;
    const far = Math.abs(dx) > window.innerWidth / 3;
    const flick = Math.abs(dx) > 50 && Math.abs(dx) / elapsed > 0.4;
    if (event.type === "touchend" && exists && (far || flick)) {
      remember(target > current ? "next" : "prev");
      leave(target > current ? -1 : 1);
      window.location.href = tabs[target].href;
    } else {
      settleBack();
    }
  }
  document.addEventListener("touchend", end);
  document.addEventListener("touchcancel", end);

  // Back to this page from memory: put it straight again.
  window.addEventListener("pageshow", (event) => {
    if (event.persisted) reset();
  });
}

// Back from a clip to the list it was opened from, at the same place: the clip tapped
// stays where it was on the screen (by clip, not by pixels, so clips that arrived at the
// top meanwhile do not shift it). Works with the "‹" link and the phone's back gesture.
const LIST_RETURN = "list-return";

function savedReturn() {
  try {
    const saved = JSON.parse(sessionStorage.getItem(LIST_RETURN) || "null");
    if (saved && Date.now() - saved.at < 6 * 3600 * 1000) return saved;
  } catch (error) {
    // storage blocked or garbled
  }
  return null;
}

function setupListReturn() {
  const cards = document.querySelectorAll("a.card[href^='/clip/']");
  const here = location.pathname + location.search;
  for (const card of cards) {
    card.addEventListener("click", () => {
      try {
        sessionStorage.setItem(LIST_RETURN, JSON.stringify({
          url: here,
          clip: card.getAttribute("href"),
          offset: card.getBoundingClientRect().top,
          scroll: window.scrollY,
          at: Date.now(),
        }));
      } catch (error) {
        // no storage: the list opens at the top, as before
      }
    });
  }
  if (!cards.length) return;
  // We place the page ourselves; restored from memory (bfcache) it keeps its scroll anyway.
  if ("scrollRestoration" in history) history.scrollRestoration = "manual";
  const entry = performance.getEntriesByType("navigation")[0];
  const kind = entry ? entry.type : "navigate";

  // A reload (e.g. after pausing the AI) stays where it was.
  window.addEventListener("pagehide", () => {
    try {
      sessionStorage.setItem("list-scroll", JSON.stringify({ url: here, scroll: window.scrollY }));
    } catch (error) {
      // nothing to keep
    }
  });
  if (kind === "reload") {
    try {
      const last = JSON.parse(sessionStorage.getItem("list-scroll") || "null");
      if (last && last.url === here) window.scrollTo(0, last.scroll);
    } catch (error) {
      // start at the top
    }
    return;
  }

  const saved = savedReturn();
  if (!saved || saved.url !== here) return;
  if (referrerPath() !== saved.clip && kind !== "back_forward") return;  // e.g. a tab tap
  const card = document.querySelector(`a.card[href="${CSS.escape(saved.clip)}"]`);
  const top = card ? window.scrollY + card.getBoundingClientRect().top - saved.offset : saved.scroll;
  window.scrollTo(0, Math.max(0, top));
}

function referrerPath(withQuery = false) {
  try {
    const url = new URL(document.referrer);
    if (url.origin !== location.origin) return "";
    return withQuery ? url.pathname + url.search : url.pathname;
  } catch (error) {
    return "";  // no referrer
  }
}

function setupBackLink() {
  const link = document.querySelector("[data-back-clip]");
  if (!link) return;
  const saved = savedReturn();
  if (!saved || saved.clip !== `/clip/${link.dataset.backClip}`) return;  // e.g. from a push
  link.href = saved.url;  // the list it came from, with its filters or search
  if (saved.url.startsWith("/cerca")) link.textContent = "‹ Cerca";
  link.addEventListener("click", (event) => {
    if (referrerPath(true) === saved.url && history.length > 1) {
      event.preventDefault();
      history.back();  // the very same page, kept in memory by the browser when it can
    }
  });
}

setupListReturn();
setupBackLink();
setupTabSwipe();
setupPauseToggles();
setupDescribeButton();
setupFeedback();
setupWho();
setupPhonePrefs();

if ("serviceWorker" in navigator) {
  navigator.serviceWorker.register("/sw.js", { scope: "/" }).then(setupPush).catch(() => {});
}
