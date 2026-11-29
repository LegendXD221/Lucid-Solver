import time, random
from patchright.sync_api import sync_playwright

SK = "0x4AAAAAAGAhqg8SCSNFtmPn"
# Navigate to a REAL page, then inject the Turnstile widget via JS.
# This avoids route interception detection.

with sync_playwright() as p:
    b = p.chromium.launch(headless=True, channel="chrome", args=[
        "--no-sandbox",
        "--user-agent=Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36",
    ])
    page = b.new_page()

    # Navigate to a real page first.
    print("navigating to example.com...", flush=True)
    page.goto("https://example.com", timeout=10000)
    print(f"loaded. title: {page.title()}", flush=True)

    # Inject Turnstile script + widget via JavaScript.
    print("injecting Turnstile widget...", flush=True)
    page.evaluate("""(sitekey) => {
        // Load the Turnstile API script.
        var s = document.createElement('script');
        s.src = 'https://challenges.cloudflare.com/turnstile/v0/api.js?onload=__tsLoad';
        s.async = true;
        document.head.appendChild(s);

        // Create a container for the widget.
        var div = document.createElement('div');
        div.id = 'cf-turnstile';
        document.body.appendChild(div);

        // Set up the callback.
        window.__tsToken = null;
        window.__tsError = null;
        window.__tsLoad = function() {
            turnstile.render('#cf-turnstile', {
                sitekey: sitekey,
                callback: function(token) { window.__tsToken = token; },
                'error-callback': function(e) { window.__tsError = 'error:' + e; },
                'expired-callback': function() { window.__tsError = 'expired'; },
                'timeout-callback': function() { window.__tsError = 'timeout'; }
            });
        };
    }""", SK)

    # Wait for the widget to render.
    print("waiting for widget...", flush=True)
    time.sleep(3)

    # Check if the widget loaded.
    try:
        loc = page.locator('iframe[src*="challenges.cloudflare"]').first
        bd = loc.bounding_box(timeout=3000)
        if bd:
            print(f"widget: {bd['width']:.0f}x{bd['height']:.0f}", flush=True)
            # Human warmup
            time.sleep(random.uniform(0.5, 1.0))
            for _ in range(3):
                page.mouse.move(random.uniform(100, 500), random.uniform(50, 200))
                time.sleep(random.uniform(0.1, 0.2))
            # Click
            x = bd["x"] + 30
            y = bd["y"] + bd["height"]/2
            page.mouse.move(x, y)
            time.sleep(0.2)
            page.mouse.click(x, y)
            print("clicked", flush=True)
        else:
            print("no widget box", flush=True)
    except Exception as e:
        print(f"widget error: {str(e)[:60]}", flush=True)

    # Check frames
    frames = [f.url[:80] for f in page.frames]
    print(f"frames: {frames}", flush=True)

    # Wait for token
    for i in range(20):
        time.sleep(1)
        try:
            # Check callback variable
            tok = page.evaluate("() => window.__tsToken")
            if tok and len(tok) > 20:
                print(f"TOKEN (callback) after {i+6}s: {tok[:60]}...", flush=True)
                b.close()
                exit(0)
        except:
            pass
        try:
            v = page.input_value("[name=cf-turnstile-response]", timeout=300)
            if v and len(v) > 20:
                print(f"TOKEN (input) after {i+6}s: {v[:60]}...", flush=True)
                b.close()
                exit(0)
        except:
            pass
        # Check errors
        try:
            err = page.evaluate("() => window.__tsError")
            if err:
                print(f"ERROR: {err}", flush=True)
                break
        except:
            pass

    print("NO TOKEN after 26s", flush=True)
    b.close()
