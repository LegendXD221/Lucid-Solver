#!/usr/bin/env python3
"""Try ALL 3 methods WITH human-like behavior + CDP clicking.

The widget DOES render (300x65) but the click is detected as automated.
Fix: add mouse movement, delays, and use CDP Input.dispatchMouseEvent.
"""
import time, random, json, sys
from patchright.sync_api import sync_playwright

SK = "0x4AAAAAAGAhqg8SCSNFtmPn"
URL = "https://api.efg2g.social/"
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36"

def human_warmup(page, duration=2):
    """Simulate human-like mouse movement before clicking."""
    end = time.time() + duration
    while time.time() < end:
        try:
            x = random.uniform(50, 800)
            y = random.uniform(50, 400)
            page.mouse.move(x, y)
            time.sleep(random.uniform(0.05, 0.2))
        except:
            pass

def cdp_click(page, x, y):
    """Click via CDP Input.dispatchMouseEvent (harder to detect than page.mouse.click)."""
    try:
        client = page.context.new_cdp_session(page)
        # Mouse press
        client.send("Input.dispatchMouseEvent", {
            "type": "mousePressed",
            "x": x, "y": y,
            "button": "left",
            "clickCount": 1,
        })
        time.sleep(random.uniform(0.05, 0.15))  # human-like click duration
        # Mouse release
        client.send("Input.dispatchMouseEvent", {
            "type": "mouseReleased",
            "x": x, "y": y,
            "button": "left",
            "clickCount": 1,
        })
        print(f"  CDP click at ({x:.0f},{y:.0f})", flush=True)
        return True
    except Exception as e:
        print(f"  CDP click failed: {str(e)[:60]}, using mouse.click fallback", flush=True)
        try:
            page.mouse.click(x, y)
            return True
        except:
            return False

def wait_for_token(page, timeout=25, method="input"):
    """Wait for the Turnstile token."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            # Method 1: hidden input
            v = page.input_value("[name=cf-turnstile-response]", timeout=500)
            if v and len(v) > 20:
                return v
        except:
            pass
        try:
            # Method 2: JS callback
            v = page.evaluate("window.__tsToken")
            if v and len(str(v)) > 20:
                return str(v)
        except:
            pass
        try:
            # Method 3: turnstile.getResponse()
            v = page.evaluate("window.turnstile ? window.turnstile.getResponse() : null")
            if v and len(str(v)) > 20:
                return str(v)
        except:
            pass
        time.sleep(1)
    return None

def find_and_click_widget(page, use_cdp=True):
    """Find the Turnstile widget and click it with human-like behavior."""
    # Wait for widget to render
    for sel in ['iframe[src*="challenges.cloudflare"]', '.cf-turnstile']:
        try:
            loc = page.locator(sel).first
            bd = loc.bounding_box(timeout=5000)
            if bd and bd["width"] > 10:
                print(f"  WIDGET FOUND: {bd['width']:.0f}x{bd['height']:.0f} at ({bd['x']:.0f},{bd['y']:.0f})", flush=True)
                # Human warmup — move mouse around
                print("  human warmup (2s)...", flush=True)
                human_warmup(page, duration=2)
                # Move to widget area slowly
                cx = bd["x"] + bd["width"] / 2
                cy = bd["y"] + bd["height"] / 2
                # Approach from a random direction
                start_x = cx + random.uniform(-100, 100)
                start_y = cy + random.uniform(-50, 50)
                steps = 5
                for i in range(steps):
                    t = (i + 1) / steps
                    page.mouse.move(
                        start_x + (cx - start_x) * t,
                        start_y + (cy - start_y) * t
                    )
                    time.sleep(random.uniform(0.05, 0.15))
                # Click the checkbox area (left side of widget)
                click_x = bd["x"] + 30  # checkbox is ~30px from left
                click_y = bd["y"] + bd["height"] / 2
                time.sleep(random.uniform(0.3, 0.8))  # pause before click
                if use_cdp:
                    cdp_click(page, click_x, click_y)
                else:
                    page.mouse.click(click_x, click_y)
                    print(f"  mouse.click at ({click_x:.0f},{click_y:.0f})", flush=True)
                return True
        except Exception as e:
            print(f"  widget search ({sel}): {str(e)[:60]}", flush=True)
    print("  no widget found", flush=True)
    return False

def try_method_1(p):
    """Route interception + CDP click + human behavior."""
    print("\n=== METHOD 1: Route interception + CDP click ===", flush=True)
    HTML = ('<!DOCTYPE html><html><head>'
            '<script src="https://challenges.cloudflare.com/turnstile/v0/api.js" async></script>'
            '</head><body>'
            f'<div class="cf-turnstile" data-sitekey="{SK}"></div>'
            '</body></html>')
    b = p.chromium.launch(headless=True, channel="chrome", args=["--no-sandbox", f"--user-agent={UA}"])
    page = b.new_page()
    page.route(URL, lambda r: r.fulfill(body=HTML, status=200, content_type="text/html"))
    page.goto(URL, timeout=15000)
    print("  page loaded", flush=True)
    time.sleep(3)  # wait for widget to render
    # First wait for auto-solve (managed widget might solve without click)
    print("  waiting for auto-solve (5s)...", flush=True)
    token = wait_for_token(page, timeout=5)
    if token:
        print(f"  AUTO-SOLVED! token: {token[:50]}...", flush=True)
        b.close()
        return token
    # Click the widget
    find_and_click_widget(page, use_cdp=True)
    # Wait for token
    token = wait_for_token(page, timeout=25)
    if token:
        print(f"  TOKEN: {token[:50]}...", flush=True)
    else:
        print("  NO TOKEN after click", flush=True)
    b.close()
    return token

def try_method_3(p):
    """Direct navigation + CDP click + human behavior."""
    print("\n=== METHOD 3: Direct navigation + CDP click ===", flush=True)
    b = p.chromium.launch(headless=True, channel="chrome", args=["--no-sandbox", f"--user-agent={UA}"])
    page = b.new_page()
    page.goto(URL, timeout=15000, wait_until="domcontentloaded")
    print(f"  loaded: {page.title()[:40]}", flush=True)
    time.sleep(3)
    # Wait for auto-solve
    print("  waiting for auto-solve (5s)...", flush=True)
    token = wait_for_token(page, timeout=5)
    if token:
        print(f"  AUTO-SOLVED! token: {token[:50]}...", flush=True)
        b.close()
        return token
    # Click the widget
    find_and_click_widget(page, use_cdp=True)
    # Wait for token
    token = wait_for_token(page, timeout=25)
    if token:
        print(f"  TOKEN: {token[:50]}...", flush=True)
    else:
        print("  NO TOKEN after click", flush=True)
    b.close()
    return token

# Run
with sync_playwright() as p:
    results = {}
    for name, fn in [("method1_cdp", try_method_1), ("method3_cdp", try_method_3)]:
        try:
            token = fn(p)
            results[name] = token
            if token:
                print(f"\n*** {name} SUCCEEDED! ***", flush=True)
                break
        except Exception as e:
            print(f"  {name} crashed: {str(e)[:80]}", flush=True)
            results[name] = None
    print("\n=== SUMMARY ===", flush=True)
    for name, token in results.items():
        print(f"  {name}: {'SUCCESS' if token else 'FAILED'}", flush=True)
    print(json.dumps({n: bool(t) for n, t in results.items()}))
