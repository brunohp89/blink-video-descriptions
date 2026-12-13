// Service worker: shows push notifications and opens the clip when tapped.
"use strict";

self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (event) => event.waitUntil(self.clients.claim()));

self.addEventListener("push", (event) => {
  let data = {};
  try {
    data = event.data ? event.data.json() : {};
  } catch (error) {
    data = { title: "Blink", body: event.data ? event.data.text() : "" };
  }
  const options = {
    body: data.body || "",
    icon: "/static/icon-192.png",
    // Android draws the badge (status bar, notification header) as a silhouette of its
    // opaque pixels: a white ring and dot on transparent, not the full-colour icon.
    badge: "/static/badge-96.png",
    tag: data.tag || undefined,
    // Same tag: the new notification replaces the old one, silently when renotify is false.
    renotify: Boolean(data.tag) && data.renotify !== false,
    requireInteraction: Boolean(data.urgent),
    data: { url: data.url || "/" },
  };
  if (data.image) options.image = data.image;
  event.waitUntil(self.registration.showNotification(data.title || "Blink", options));
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const url = (event.notification.data && event.notification.data.url) || "/";
  event.waitUntil(
    self.clients.matchAll({ type: "window", includeUncontrolled: true }).then((windows) => {
      for (const client of windows) {
        if ("focus" in client) {
          client.navigate(url);
          return client.focus();
        }
      }
      return self.clients.openWindow(url);
    }),
  );
});
