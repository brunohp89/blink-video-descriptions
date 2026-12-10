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
  const digest = document.getElementById("pref-digest");
  if (!panel || !digest || !("serviceWorker" in navigator) || !("PushManager" in window)) return;
  const registration = await navigator.serviceWorker.ready;
  const sub = await registration.pushManager.getSubscription();
  if (!sub || Notification.permission !== "granted") return;  // no notifications here
  try {
    const prefs = await api("POST", "/api/push/prefs", { endpoint: sub.endpoint });
    digest.checked = prefs.digest;
    panel.hidden = false;
  } catch (error) {
    return;  // not registered on the server (e.g. turned off): nothing to choose
  }
  digest.addEventListener("change", async () => {
    try {
      await api("POST", "/api/push/prefs", { endpoint: sub.endpoint, digest: digest.checked });
      toast(digest.checked ? "Riepilogo serale attivo su questo telefono" : "Riepilogo serale disattivato su questo telefono");
    } catch (error) {
      digest.checked = !digest.checked;
      toast("Errore: " + error.message);
    }
  });
}

setupPauseToggles();
setupDescribeButton();
setupFeedback();
setupWho();
setupPhonePrefs();

if ("serviceWorker" in navigator) {
  navigator.serviceWorker.register("/sw.js", { scope: "/" }).then(setupPush).catch(() => {});
}
