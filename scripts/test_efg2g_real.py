import time, random
from patchright.sync_api import sync_playwright

URL = "https://api.efg2g.social"
SK = "0x4AAAAAAGAhqg8SCSNFtmPn"

with sync_playwright() as p:
    b = p.chromium.launch(headless=True, channel="chrome", args=[
        "--no-sandbox",
        "--user-agent=Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36",
    ])
    page = b.new_page()

    # Approach 1: Navigate to the REAL URL (no route interception)
    print("navigating to real URL (no route interception)...", flush=True)
    try:
        page.goto(URL, timeout=15000, wait_until="domcontentloaded")
        print(f"page loaded. title: {page.title()[:50]}", flush=True)
        print(f"url: {page.url[:80]}", flush=True)
    except Exception as e:
        print(f"goto error: {str(e)[:60]}", flush=True)

    time.sleep(3)

    # Check if there's a Turnstile widget on the real page
    for sel in ['iframe[src*="challenges.cloudflare"]', '.cf-turnstile', '[data-sitekey]']:
        try:
            loc = page.locator(sel).first
            bd = loc.bounding_box(timeout=2000)
            if bd and bd["width"] > 0:
                print(f"found widget: {sel} size={bd['width']:.0f}x{bd['height']:.0f}", flush=True)

                # Human warmup
                time.sleep(random.uniform(0.5, 1.0))
                for _ in range(3):
                    page.mouse.move(random.uniform(100, 500), random.uniform(100, 300))
                    time.sleep(random.uniform(0.1, 0.2))

                # Click the checkbox
                x = bd["x"] + 30
                y = bd["y"] + bd["height"]/2
                page.mouse.move(x, y)
                time.sleep(0.2)
                page.mouse.click(x, y)
                print("clicked widget", flush=True)
                break
        except:
            continue
    else:
        print("no Turnstile widget found on real page", flush=True)
        # Check page content
        body = page.evaluate("() => document.body?.innerText?.substring(0, 200) || ''")
        print(f"body: {body[:150]}", flush=True)

    # Check all iframes
    frames = [f.url[:80] for f in page.frames]
    print(f"frames: {frames}", flush=True)

    # Wait for token
    for i in range(20):
        time.sleep(1)
        try:
            v = page.input_value("[name=cf-turnstile-response]", timeout=500)
            if v and len(v) > 20:
                print(f"TOKEN after {i+6}s: {v[:60]}...", flush=True)
                b.close()
                exit(0)
        except:
            pass
    print("NO TOKEN after 26s", flush=True)
    b.close()
