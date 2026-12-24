/*
 * Turnstile MouseEvent screenX/screenY offset fix.
 *
 * Root cause: CDP Input.dispatchMouseEvent sets screenX == clientX and
 * screenY == clientY (Chromium issue https://issues.chromium.org/issues/40280325),
 * which Cloudflare Turnstile treats as a bot signal.
 *
 * Inspired by Sophomoresty/turnstile-bypass (MIT License, Copyright (c) 2026
 * Sophomoresty), with two hardening changes:
 *  1. Base offset uses window.screenX/screenY (the frame's real screen position)
 *     so screenX - clientX matches the iframe's actual on-screen geometry.
 *  2. Offsets are cached per event in a WeakMap so repeated reads of the same
 *     MouseEvent return the SAME screenX/screenY (like real browser events).
 */
(() => {
  try {
    const h = String(location.hostname || "");
    if (!h.includes("challenges.cloudflare.com")) return;
  } catch (e) {
    return;
  }
  if (window.__ts_mouse_patch) return;
  window.__ts_mouse_patch = 1;

  const offsets = new WeakMap();

  function getOffset(ev) {
    let off = offsets.get(ev);
    if (!off) {
      let baseX = 0;
      let baseY = 0;
      try {
        baseX = Number(window.screenX) || 0;
        baseY = Number(window.screenY) || 0;
      } catch (e) {}
      // Sub-pixel / hardware jitter of a few pixels, fixed per event instance.
      const jitterX = Math.floor(Math.random() * 5) - 2;
      const jitterY = Math.floor(Math.random() * 5) - 2;
      off = { dx: baseX + jitterX, dy: baseY + jitterY };
      try {
        offsets.set(ev, off);
      } catch (e) {}
    }
    return off;
  }

  function patch(proto) {
    try {
      Object.defineProperty(proto, "screenX", {
        get: function () {
          return (this.clientX || 0) + getOffset(this).dx;
        },
        configurable: true,
      });
      Object.defineProperty(proto, "screenY", {
        get: function () {
          return (this.clientY || 0) + getOffset(this).dy;
        },
        configurable: true,
      });
    } catch (e) {}
  }

  patch(MouseEvent.prototype);
  try {
    patch(PointerEvent.prototype);
  } catch (e) {}
})();
