import time, random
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
    # Test 1: Direct (no proxy)
    b = p.chromium.launch(headless=True, channel="chrome", args=[
        "--no-sandbox",
        "--user-agent=Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36",
    ])
    page = b.new_page()
    page.route(URL, lambda r: r.fulfill(body=HTML, status=200, content_type="text/html"))
    print("Test 1: Direct (no proxy)", flush=True)
    page.goto(URL, timeout=15000)
    print("  page loaded", flush=True)
    time.sleep(3)
    # Check widget
    try:
        loc = page.locator('iframe[src*="challenges.cloudflare"]').first
        bd = loc.bounding_box(timeout=3000)
        if bd:
            print(f"  widget: {bd['width']:.0f}x{bd['height']:.0f}", flush=True)
            if bd["width"] > 10:
                page.mouse.click(bd["x"]+30, bd["y"]+bd["height"]/2)
                print("  clicked", flush=True)
        else:
            print("  no widget box", flush=True)
    except Exception as e:
        print(f"  widget error: {str(e)[:60]}", flush=True)
    # Check frames
    frames = [f.url[:80] for f in page.frames]
    print(f"  frames: {frames}", flush=True)
    # Wait for token
    for i in range(15):
        time.sleep(1)
        try:
            v = page.input_value("[name=cf-turnstile-response]", timeout=500)
            if v and len(v) > 20:
                print(f"  TOKEN after {i+6}s: {v[:60]}...", flush=True)
                b.close()
                exit(0)
        except:
            pass
    print("  NO TOKEN after 18s", flush=True)
    b.close()
