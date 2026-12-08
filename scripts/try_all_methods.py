#!/usr/bin/env python3
"""Try ALL 3 solving methods for efg2g Turnstile.

Method 1: Route interception (serve custom HTML)
Method 2: JS injection (navigate to example.com, inject widget)
Method 3: Direct navigation (load real page, find widget)
"""
import time, random, json, sys
from patchright.sync_api import sync_playwright

SK = "0x4AAAAAAGAhqg8SCSNFtmPn"
URL = "https://api.efg2g.social/"
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36"

def try_method_1_route_interception(p):
    """Method 1: Route interception — serve custom HTML."""
    print("\n=== METHOD 1: Route interception ===", flush=True)
    HTML = ('<!DOCTYPE html><html><head>'
            '<script src="https://challenges.cloudflare.com/turnstile/v0/api.js" async></script>'
            '</head><body>'
            f'<div class="cf-turnstile" data-sitekey="{SK}"></div>'
            '</body></html>')
    b = p.chromium.launch(headless=True, channel="chrome", args=["--no-sandbox", f"--user-agent={UA}"])
    page = b.new_page()
    page.route(URL, lambda r: r.fulfill(body=HTML, status=200, content_type="text/html"))
    page.goto(URL, timeout=15000)
    print("  page loaded (route intercepted)", flush=True)
    time.sleep(3)
    # Check for iframe
    try:
        loc = page.locator('iframe[src*="challenges.cloudflare"]').first
        bd = loc.bounding_box(timeout=5000)
        if bd and bd["width"] > 10:
            print(f"  WIDGET FOUND: {bd['width']:.0f}x{bd['height']:.0f}", flush=True)
            page.mouse.click(bd["x"]+30, bd["y"]+bd["height"]/2)
            print("  clicked widget", flush=True)
        else:
            print("  no widget box", flush=True)
    except Exception as e:
        print(f"  widget check error: {str(e)[:60]}", flush=True)
    # Wait for token
    for i in range(20):
        time.sleep(1)
        try:
            v = page.input_value("[name=cf-turnstile-response]", timeout=500)
            if v and len(v) > 20:
                print(f"  TOKEN after {i+4}s: {v[:60]}...", flush=True)
                b.close()
                return v
        except:
            pass
    print("  NO TOKEN after 23s", flush=True)
    b.close()
    return None

def try_method_2_js_injection(p):
    """Method 2: Navigate to example.com, inject Turnstile widget."""
    print("\n=== METHOD 2: JS injection ===", flush=True)
    b = p.chromium.launch(headless=True, channel="chrome", args=["--no-sandbox", f"--user-agent={UA}"])
    page = b.new_page()
    page.goto("https://example.com", timeout=10000)
    print(f"  loaded example.com: {page.title()}", flush=True)
    # Inject Turnstile
    page.evaluate(f"""(sitekey) => {{
        var s = document.createElement('script');
        s.src = 'https://challenges.cloudflare.com/turnstile/v0/api.js?onload=__tsLoad';
        s.async = true;
        document.head.appendChild(s);
        var div = document.createElement('div');
        div.id = 'cf-turnstile';
        document.body.appendChild(div);
        window.__tsToken = null;
        window.__tsError = null;
        window.__tsLoad = function() {{
            turnstile.render('#cf-turnstile', {{
                sitekey: sitekey,
                callback: function(token) {{ window.__tsToken = token; }},
                'error-callback': function(err) {{ window.__tsError = err; }},
            }});
        }};
    }}""", SK)
    print("  injected Turnstile widget", flush=True)
    time.sleep(3)
    # Check for iframe
    try:
        loc = page.locator('iframe[src*="challenges.cloudflare"]').first
        bd = loc.bounding_box(timeout=5000)
        if bd and bd["width"] > 10:
            print(f"  WIDGET FOUND: {bd['width']:.0f}x{bd['height']:.0f}", flush=True)
            page.mouse.click(bd["x"]+30, bd["y"]+bd["height"]/2)
            print("  clicked widget", flush=True)
        else:
            print("  no widget box", flush=True)
    except Exception as e:
        print(f"  widget check: {str(e)[:60]}", flush=True)
    # Wait for token
    for i in range(20):
        time.sleep(1)
        try:
            token = page.evaluate("window.__tsToken")
            if token and len(str(token)) > 20:
                print(f"  TOKEN after {i+3}s: {str(token)[:60]}...", flush=True)
                b.close()
                return str(token)
            err = page.evaluate("window.__tsError")
            if err:
                print(f"  Turnstile error: {err}", flush=True)
                break
        except:
            pass
    # Also check hidden input
    try:
        v = page.input_value("[name=cf-turnstile-response]", timeout=500)
        if v and len(v) > 20:
            print(f"  TOKEN (input): {v[:60]}...", flush=True)
            b.close()
            return v
    except:
        pass
    print("  NO TOKEN after 23s", flush=True)
    b.close()
    return None

def try_method_3_direct_navigation(p):
    """Method 3: Navigate to the real URL, find widget, click."""
    print("\n=== METHOD 3: Direct navigation ===", flush=True)
    b = p.chromium.launch(headless=True, channel="chrome", args=["--no-sandbox", f"--user-agent={UA}"])
    page = b.new_page()
    try:
        page.goto(URL, timeout=15000, wait_until="domcontentloaded")
        print(f"  loaded: {page.title()[:40]}", flush=True)
    except Exception as e:
        print(f"  goto error: {str(e)[:60]}", flush=True)
        b.close()
        return None
    time.sleep(3)
    # Look for widget
    for sel in ['iframe[src*="challenges.cloudflare"]', '.cf-turnstile', '[data-sitekey]']:
        try:
            loc = page.locator(sel).first
            bd = loc.bounding_box(timeout=2000)
            if bd and bd["width"] > 0:
                print(f"  WIDGET FOUND: {sel} size={bd['width']:.0f}x{bd['height']:.0f}", flush=True)
                # Human warmup
                time.sleep(random.uniform(0.5, 1.0))
                for _ in range(3):
                    page.mouse.move(random.uniform(100, 500), random.uniform(100, 300))
                    time.sleep(random.uniform(0.1, 0.2))
                # Click
                page.mouse.click(bd["x"]+30, bd["y"]+bd["height"]/2)
                print("  clicked widget", flush=True)
                break
        except:
            pass
    else:
        print("  no widget found on page", flush=True)
    # Wait for token
    for i in range(20):
        time.sleep(1)
        try:
            v = page.input_value("[name=cf-turnstile-response]", timeout=500)
            if v and len(v) > 20:
                print(f"  TOKEN after {i+6}s: {v[:60]}...", flush=True)
                b.close()
                return v
        except:
            pass
    print("  NO TOKEN after 26s", flush=True)
    b.close()
    return None

# Run all 3 methods
with sync_playwright() as p:
    results = {}
    for name, fn in [("route_interception", try_method_1_route_interception),
                     ("js_injection", try_method_2_js_injection),
                     ("direct_navigation", try_method_3_direct_navigation)]:
        try:
            token = fn(p)
            results[name] = token
            if token:
                print(f"\n*** {name} SUCCEEDED! ***", flush=True)
                break
        except Exception as e:
            print(f"\n  {name} crashed: {str(e)[:80]}", flush=True)
            results[name] = None

    # Summary
    print("\n=== SUMMARY ===", flush=True)
    for name, token in results.items():
        status = "SUCCESS" if token else "FAILED"
        print(f"  {name}: {status}", flush=True)

    # Output JSON result
    output = {name: {"success": bool(t), "token": t[:50] if t else None} for name, t in results.items()}
    print(f"\n{json.dumps(output)}", flush=True)
