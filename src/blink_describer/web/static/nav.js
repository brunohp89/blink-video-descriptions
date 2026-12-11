// Slide between the Video, Cerca and Diagnostica tabs. Loaded in <head>, not deferred:
// the pagereveal listener has to exist before the new page is first drawn.
// app.js records the direction ("next" or "prev") when a tab is tapped or swiped to;
// any other navigation (a clip, a filter, the back button) gets no animation.
"use strict";

(function () {
  const KEY = "tab-nav";
  const root = document.documentElement;

  function direction() {
    try {
      const saved = JSON.parse(sessionStorage.getItem(KEY) || "null");
      if (saved && Date.now() - saved.at < 8000) return saved.dir;
    } catch (error) {
      // storage blocked or garbled: no animation
    }
    return null;
  }

  window.addEventListener("pageswap", (event) => {
    if (!event.viewTransition) return;
    const dir = direction();
    if (dir) root.dataset.tabNav = dir;
    else event.viewTransition.skipTransition();
  });

  window.addEventListener("pagereveal", (event) => {
    const dir = direction();
    try {
      sessionStorage.removeItem(KEY);
    } catch (error) {
      // nothing to clear
    }
    if (!event.viewTransition) return;
    if (!dir) {
      event.viewTransition.skipTransition();
      return;
    }
    root.dataset.tabNav = dir;
    event.viewTransition.finished.finally(() => delete root.dataset.tabNav);
  });

  // Back to a page kept in memory: drop the state it had while leaving.
  window.addEventListener("pageshow", (event) => {
    if (event.persisted) delete root.dataset.tabNav;
  });
})();
