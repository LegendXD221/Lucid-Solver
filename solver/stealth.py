"""Stealth JavaScript + optimized Chrome launch args.

Combines techniques from:
- github.com/LATstudio-WeFun/lat-cf-challenger (stealth JS)
- github.com/vinyzu-archive/Botright (60+ launch flags, canvas noise, WebRTC)

The launch args are the single most impactful anti-detection measure.
Botright's flag list prevents:
- WebRTC IP leaks (--force-webrtc-ip-handling-policy=disable_non_proxied_udp)
- Canvas fingerprinting (--fingerprinting-canvas-image-data-noise)
- Automation detection (--disable-blink-features=AutomationControlled)
- Site isolation leaks (--disable-features=IsolateOrigins,site-per-process)
- And 50+ more anti-fingerprinting measures
"""

from __future__ import annotations

from typing import List

# ---------------------------------------------------------------------------
# Stealth JavaScript — self-executing, patches navigator fingerprints.
# ---------------------------------------------------------------------------

STEALTH_JS = """
(function() {
    Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
    Object.defineProperty(navigator, 'plugins', {
        get: () => {
            const plugins = [
                { name: 'Chrome PDF Plugin', filename: 'internal-pdf-viewer', description: 'Portable Document Format' },
                { name: 'Chrome PDF Viewer', filename: 'mhjfbmdgcfjbbpaeojofohoefgiehjai', description: '' },
                { name: 'Native Client', filename: 'internal-nacl-plugin', description: '' },
            ];
            plugins.length = 3;
            return plugins;
        },
    });
    Object.defineProperty(navigator, 'languages', { get: () => ['en-US', 'en'] });
    const originalQuery = window.navigator.permissions.query;
    window.navigator.permissions.query = (parameters) => (
        parameters.name === 'notifications'
            ? Promise.resolve({ state: Notification.permission })
            : originalQuery(parameters)
    );
    const getParameter = WebGLRenderingContext.prototype.getParameter;
    WebGLRenderingContext.prototype.getParameter = function(parameter) {
        if (parameter === 37445) return 'Intel Inc.';
        if (parameter === 37446) return 'Intel Iris OpenGL Engine';
        return getParameter.call(this, parameter);
    };
    if (window.chrome) {
        const original = window.chrome;
        const newChrome = {};
        for (const key of Object.keys(original)) { newChrome[key] = original[key]; }
        newChrome.runtime = {};
        Object.defineProperty(window, 'chrome', { get: () => newChrome });
    } else {
        window.chrome = { runtime: {} };
    }
    Object.defineProperty(navigator, 'connection', {
        get: () => ({ effectiveType: '4g', rtt: 50, downlink: 10, saveData: false }),
    });
    Object.defineProperty(navigator, 'hardwareConcurrency', { get: () => 8 });
    Object.defineProperty(navigator, 'deviceMemory', { get: () => 8 });
    const originalGetContext = HTMLCanvasElement.prototype.getContext;
    HTMLCanvasElement.prototype.getContext = function(type, attributes) {
        if (type === 'webgl' || type === 'webgl2') {
            const ctx = originalGetContext.call(this, type, attributes);
            if (ctx) {
                const getExt = ctx.getExtension;
                ctx.getExtension = function(name) {
                    if (name === 'WEBGL_debug_renderer_info') {
                        const ext = getExt.call(this, name);
                        if (ext) {
                            Object.defineProperty(ext, 'UNMASKED_VENDOR_WEBGL', { value: 0x9245 });
                            Object.defineProperty(ext, 'UNMASKED_RENDERER_WEBGL', { value: 0x9246 });
                        }
                        return ext;
                    }
                    return getExt.call(this, name);
                };
            }
            return ctx;
        }
        return originalGetContext.call(this, type, attributes);
    };
    const originalToString = Function.prototype.toString;
    Function.prototype.toString = function() {
        if (this === window.navigator.permissions.query) {
            return 'function query() { [native code] }';
        }
        return originalToString.call(this);
    };

    // === Botright/QIN2DIM puppeteer-extra-stealth evasions ===

    // chrome.app — mock the chrome.app object (absent in headless)
    if (!window.chrome) window.chrome = {};
    if (!window.chrome.app) {
        window.chrome.app = {
            isInstalled: false,
            InstallState: { DISABLED: 'disabled', INSTALLED: 'installed', NOT_INSTALLED: 'not_installed' },
            RunningState: { CANNOT_RUN: 'cannot_run', READY_TO_RUN: 'ready_to_run', RUNNING: 'running' },
            getDetails: function() { return null; },
            getIsInstalled: function() { return false; },
        };
    }

    // chrome.csi — mock chrome.csi() (absent in headless)
    if (!window.chrome.csi) {
        window.chrome.csi = function() {
            return { startE: Date.now(), onloadT: Date.now(), pageT: 0, tran: 15 };
        };
    }

    // chrome.loadTimes — mock chrome.loadTimes() (absent in headless)
    if (!window.chrome.loadTimes) {
        window.chrome.loadTimes = function() {
            return {
                requestTime: Date.now() / 1000,
                startLoadTime: Date.now() / 1000,
                commitLoadTime: Date.now() / 1000,
                finishDocumentLoadTime: Date.now() / 1000,
                finishLoadTime: Date.now() / 1000,
                firstPaintTime: Date.now() / 1000,
                firstPaintAfterLoadTime: 0,
                navigationType: 'Other',
                wasFetchedViaSpdy: true,
                wasNpnNegotiated: true,
                npnNegotiatedProtocol: 'h2',
                wasAlternateProtocolAvailable: false,
                connectionInfo: 'h2',
            };
        };
    }

    // iframe.contentWindow — fix iframe.contentWindow.chrome detection
    const originalContentWindow = Object.getOwnPropertyDescriptor(HTMLIFrameElement.prototype, 'contentWindow');
    if (originalContentWindow) {
        Object.defineProperty(HTMLIFrameElement.prototype, 'contentWindow', {
            get: function() {
                const frame = originalContentWindow.get.call(this);
                if (frame) {
                    try {
                        if (!frame.chrome) frame.chrome = window.chrome;
                    } catch (e) {}
                }
                return frame;
            },
        });
    }

    // media.codecs — fix codec support reporting (headless reports differently)
    const originalCanPlayType = HTMLMediaElement.prototype.canPlayType;
    HTMLMediaElement.prototype.canPlayType = function(type) {
        const result = originalCanPlayType.call(this, type);
        if (result === '' && type && type.includes('mp4')) return 'maybe';
        if (result === '' && type && type.includes('avc1')) return 'probably';
        return result;
    };

    // window.outerdimensions — fix missing outerWidth/outerHeight in headless
    if (!window.outerWidth || window.outerWidth === 0) {
        Object.defineProperty(window, 'outerWidth', { get: () => window.innerWidth });
    }
    if (!window.outerHeight || window.outerHeight === 0) {
        Object.defineProperty(window, 'outerHeight', { get: () => window.innerHeight + 85 });
    }

    // === CRITICAL: screenX/screenY fix for CDP mouse events ===
    // Chrome bug #40280325: CDP Input.dispatchMouseEvent reports screenX/screenY
    // as clientX/clientY (relative to iframe, usually <100).
    // Real mouse events report screenX/screenY as clientX + window.screenX (hundreds).
    // Cloudflare Turnstile checks: if (screenY > 100) → human, else → bot.
    // Fix: override MouseEvent.prototype.screenX/screenY to compute correct values.
    // Source: ObjectAscended/CDP-bug-MouseEvent-screenX-screenY-patcher
    const origScreenX = Object.getOwnPropertyDescriptor(MouseEvent.prototype, 'screenX');
    const origScreenY = Object.getOwnPropertyDescriptor(MouseEvent.prototype, 'screenY');
    if (origScreenX && origScreenX.get) {
        Object.defineProperty(MouseEvent.prototype, 'screenX', {
            get: function() {
                // If screenX is 0 or equals clientX (CDP bug), compute correct value
                var realScreenX = origScreenX.get.call(this);
                if (realScreenX === 0 || realScreenX === this.clientX) {
                    return this.clientX + (window.screenLeft || window.screenX || 0);
                }
                return realScreenX;
            },
            configurable: true,
        });
    }
    if (origScreenY && origScreenY.get) {
        Object.defineProperty(MouseEvent.prototype, 'screenY', {
            get: function() {
                var realScreenY = origScreenY.get.call(this);
                if (realScreenY === 0 || realScreenY === this.clientY) {
                    return this.clientY + (window.screenTop || window.screenY || 0);
                }
                return realScreenY;
            },
            configurable: true,
        });
    }
    // Also patch PointerEvent (inherits from MouseEvent but may have own descriptors)
    if (typeof PointerEvent !== 'undefined') {
        const origPScreenX = Object.getOwnPropertyDescriptor(PointerEvent.prototype, 'screenX');
        const origPScreenY = Object.getOwnPropertyDescriptor(PointerEvent.prototype, 'screenY');
        if (origPScreenX && origPScreenX.get) {
            Object.defineProperty(PointerEvent.prototype, 'screenX', {
                get: function() {
                    var v = origPScreenX.get.call(this);
                    if (v === 0 || v === this.clientX) {
                        return this.clientX + (window.screenLeft || window.screenX || 0);
                    }
                    return v;
                },
                configurable: true,
            });
        }
        if (origPScreenY && origPScreenY.get) {
            Object.defineProperty(PointerEvent.prototype, 'screenY', {
                get: function() {
                    var v = origPScreenY.get.call(this);
                    if (v === 0 || v === this.clientY) {
                        return this.clientY + (window.screenTop || window.screenY || 0);
                    }
                    return v;
                },
                configurable: true,
            });
        }
    }
})();
"""

# ---------------------------------------------------------------------------
# Launch args — adapted from Botright's 60+ flag list.
#
# These flags are CRITICAL for anti-detection. Without them, Cloudflare
# can detect automation through:
# - WebRTC IP leaks (real IP exposed despite proxy)
# - Canvas fingerprinting (consistent across sessions)
# - Automation indicators (blink features, enable-automation)
# - Site isolation (CF can detect cross-origin automation)
# ---------------------------------------------------------------------------

LAUNCH_ARGS: List[str] = [
    # Core anti-detection
    "--no-sandbox",
    # CRITICAL: Position window at (100,100) so window.screenLeft=100.
    # This makes the screenX/screenY fix compute screenY = clientY + 100 > 100.
    # Without this, window.screenLeft=0 and the fix produces the same buggy values.
    "--window-position=100,100",
    "--window-size=1280,800",
    "--disable-blink-features=AutomationControlled",
    "--disable-features=IsolateOrigins,site-per-process,AudioServiceOutOfProcess,TranslateUI,BlinkGenPropertyTrees",
    "--enable-features=NetworkService,NetworkServiceInProcess,TrustTokens,TrustTokensAlwaysAllowIssuance",

    # WebRTC IP leak prevention (critical when using proxy)
    "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
    "--webrtc-ip-handling-policy=disable_non_proxied_udp",

    # Canvas fingerprint noise (prevents consistent canvas fingerprint)
    "--fingerprinting-canvas-image-data-noise",

    # Browser appearance / behavior
    "--incognito",
    "--accept-lang=en-US",
    "--lang=en-US",
    "--no-pings",
    "--mute-audio",
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-cloud-import",
    "--disable-gesture-typing",
    "--disable-offer-store-unmasked-wallet-cards",
    "--disable-offer-upload-credit-cards",
    "--disable-print-preview",
    "--disable-voice-input",
    "--disable-wake-on-wifi",
    "--disable-cookie-encryption",
    "--ignore-gpu-blocklist",
    "--enable-async-dns",
    "--enable-simple-cache-backend",
    "--enable-tcp-fast-open",
    "--prerender-from-omnibox=disabled",
    "--enable-web-bluetooth",

    # Disable automation indicators
    "--disable-extensions",
    "--disable-ipc-flooding-protection",
    "--test-type",
    "--disable-component-extensions-with-background-pages",
    "--disable-default-apps",
    "--disable-breakpad",
    "--disable-component-update",
    "--disable-domain-reliability",
    "--disable-sync",
    "--disable-client-side-phishing-detection",
    "--disable-hang-monitor",
    "--disable-popup-blocking",
    "--disable-prompt-on-repost",
    "--metrics-recording-only",
    "--safebrowsing-disable-auto-update",
    "--password-store=basic",
    "--autoplay-policy=no-user-gesture-required",
    "--use-mock-keychain",

    # Rendering / performance
    "--disable-gpu",
    "--disable-dev-shm-usage",
    "--disable-renderer-backgrounding",
    "--disable-background-timer-throttling",
    "--disable-backgrounding-occluded-windows",
    "--disable-infobars",
    "--hide-scrollbars",
    "--font-render-hinting=none",
    "--disable-logging",
    "--enable-surface-synchronization",
    "--run-all-compositor-stages-before-draw",
    "--disable-threaded-animation",
    "--disable-threaded-scrolling",
    "--disable-checker-imaging",
    "--disable-new-content-rendering-timeout",
    "--disable-image-animation-resync",
    "--disable-partial-raster",
    "--force-color-profile=srgb",
    "--disable-translate",
    "--disable-background-networking",
    "--disable-crash-reporter",
    "--disable-session-crashed-bubble",

    # Blink settings — realistic hover/pointer types
    "--blink-settings=primaryHoverType=2,availableHoverTypes=2,primaryPointerType=4,availablePointerTypes=4",

    # Memory optimization for high-throughput / low-RAM VPS
    "--js-flags=--max-old-space-size=64",  # limit JS heap to 64MB per context
    "--disable-software-rasterizer",
    "--no-zygote",  # skip zygote pre-fork (saves ~20MB)
    "--disable-backing-store-limit",
    "--disable-low-res-2x-canvas-images",
]


def get_stealth_js() -> str:
    return STEALTH_JS


def get_launch_args(extra: List[str] | None = None) -> List[str]:
    args = list(LAUNCH_ARGS)
    if extra:
        args.extend(extra)
    return args
