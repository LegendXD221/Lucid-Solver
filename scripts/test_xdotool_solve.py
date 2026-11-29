import time, subprocess, random
from patchright.sync_api import sync_playwright

URL = "https://api.efg2g.social/"
SK = "0x4AAAAAAGAhqg8SCSNFtmPn"
HTML = (
    '<!DOCTYPE html><html><head>'
    '<script src="https://challenges.cloudflare.com/turnstile/v0/api.js" async></script>'
    '</head><body>'
    '<div class="cf-turnstile" data-sitekey="' + SK + '"></div>'
    '</body></html>'
)

with sync_playwright() as p:
    # TRUE headful mode — no --headless flag at all, running on Xvfb :99
    b = p.chromium.launch(
        headless=False,
        channel="chrome",
        args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu",
              "--no-first-run", "--no-default-browser-check",
              "--user-agent=Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36",
              "--window-size=1920,1080",
              "--start-maximized"]
    )
    page = b.new_page()
    page.route(URL, lambda r: r.fulfill(body=HTML, status=200, content_type="text/html"))
    page.goto(URL, timeout=15000)
    print("page loaded", flush=True)
    time.sleep(3)

    # Find widget
    try:
        loc = page.locator('iframe[src*="challenges.cloudflare"]').first
        bd = loc.bounding_box(timeout=3000)
        if bd:
            print(f"widget: {bd['width']:.0f}x{bd['height']:.0f} at ({bd['x']:.0f},{bd['y']:.0f})", flush=True)

            # Human warmup
            time.sleep(random.uniform(0.5, 1.0))
            for _ in range(3):
                page.mouse.move(random.uniform(100, 500), random.uniform(50, 200))
                time.sleep(random.uniform(0.1, 0.2))

            # Click with xdotool — REAL OS-level click with correct screenX/screenY
            click_x = int(bd["x"] + 30)
            click_y = int(bd["y"] + bd["height"]/2)
            print(f"xdotool click at ({click_x},{click_y})", flush=True)

            # Move mouse humanly then click
            subprocess.run(["xdotool", "mousemove", str(click_x), str(click_y)], timeout=3, capture_output=True)
            time.sleep(random.uniform(0.1, 0.2))
            subprocess.run(["xdotool", "click", "1"], timeout=3, capture_output=True)
            print("clicked via xdotool", flush=True)
        else:
            print("no widget box", flush=True)
    except Exception as e:
        print(f"widget error: {str(e)[:80]}", flush=True)

    # Wait for token
    for i in range(25):
        time.sleep(1)
        try:
            v = page.input_value("[name=cf-turnstile-response]", timeout=500)
            if v and len(v) > 20:
                print(f"TOKEN after {i+6}s: {v[:60]}...", flush=True)
                print(f"token_len: {len(v)}", flush=True)
                b.close()
                exit(0)
        except:
            pass
    print("NO TOKEN after 31s", flush=True)
    b.close()
