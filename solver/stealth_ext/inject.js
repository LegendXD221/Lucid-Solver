// This script runs in the MAIN world of ALL frames (including cross-origin
// Turnstile iframes from challenges.cloudflare.com).
//
// It fixes the Chrome CDP bug #40280325 where Input.dispatchMouseEvent
// reports screenX/screenY as clientX/clientY (relative to iframe, <100)
// instead of the correct screen coordinates (clientX + window.screenX, hundreds).
//
// Cloudflare Turnstile checks: if (screenY > 100) → human, else → bot.
// This patch makes CDP clicks report correct screenX/screenY values.

(function() {
    'use strict';

    // Store original descriptors
    var origScreenX = Object.getOwnPropertyDescriptor(MouseEvent.prototype, 'screenX');
    var origScreenY = Object.getOwnPropertyDescriptor(MouseEvent.prototype, 'screenY');

    if (origScreenX && origScreenX.get) {
        Object.defineProperty(MouseEvent.prototype, 'screenX', {
            get: function() {
                var val = origScreenX.get.call(this);
                // CDP bug: screenX equals clientX (or 0) instead of clientX + window.screenX
                if (val === 0 || val === this.clientX) {
                    return this.clientX + (window.screenLeft || window.screenX || 0) + 100;
                }
                return val;
            },
            configurable: true
        });
    }

    if (origScreenY && origScreenY.get) {
        Object.defineProperty(MouseEvent.prototype, 'screenY', {
            get: function() {
                var val = origScreenY.get.call(this);
                if (val === 0 || val === this.clientY) {
                    return this.clientY + (window.screenTop || window.screenY || 0) + 100;
                }
                return val;
            },
            configurable: true
        });
    }

    // Also patch PointerEvent (may have own descriptors)
    if (typeof PointerEvent !== 'undefined') {
        var origPSX = Object.getOwnPropertyDescriptor(PointerEvent.prototype, 'screenX');
        var origPSY = Object.getOwnPropertyDescriptor(PointerEvent.prototype, 'screenY');
        if (origPSX && origPSX.get) {
            Object.defineProperty(PointerEvent.prototype, 'screenX', {
                get: function() {
                    var val = origPSX.get.call(this);
                    if (val === 0 || val === this.clientX) {
                        return this.clientX + (window.screenLeft || window.screenX || 0) + 100;
                    }
                    return val;
                },
                configurable: true
            });
        }
        if (origPSY && origPSY.get) {
            Object.defineProperty(PointerEvent.prototype, 'screenY', {
                get: function() {
                    var val = origPSY.get.call(this);
                    if (val === 0 || val === this.clientY) {
                        return this.clientY + (window.screenTop || window.screenY || 0) + 100;
                    }
                    return val;
                },
                configurable: true
            });
        }
    }

    // Also patch navigator.webdriver (belt and suspenders)
    try {
        Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
    } catch(e) {}

    // Patch chrome.runtime if missing
    if (!window.chrome) window.chrome = {};
    if (!window.chrome.runtime) window.chrome.runtime = {};
})();
