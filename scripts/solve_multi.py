#!/usr/bin/env python3
"""Multi-context solver — solves 3-4 challenges in ONE Chrome process.

Uses Playwright/patchright browser contexts to run multiple Turnstile
challenges in parallel within a single Chrome process. This is 3-4x more
efficient than separate Chrome instances:

  - 1 Chrome process + 4 contexts = ~500MB RAM (vs 4 × 180MB = 720MB)
  - 3-4 parallel solves per Chrome instance
  - No xdotool needed — managed/non-interactive widgets auto-solve

Usage:
  python3 solve_multi.py '[{"url":"...","sitekey":"..."},...]'

Output: JSON array of results on stdout
"""
import sys, json, os, time, threading
from concurrent.futures import ThreadPoolExecutor

def solve_single_context(browser, body, timeout=15):
    """Solve one challenge in a new browser context."""
    url = body.get("url", "")
    sitekey = body.get("sitekey", "")
    widget_type = body.get("widget_type", "managed")
    t0 = time.monotonic()

    # Dummy sitekey short-circuit
    if sitekey == "1x00000000000000000000AA":
        return {
            "token": "XXXX.DUMMY.TOKEN.XXXX",
            "elapsed_ms": 0,
            "useragent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36",
            "status": "success", "attempts": 0,
            "widget_type": widget_type, "proxy_used": None, "error": None,
        }

    try:
        from solver.stealth import get_launch_args, get_stealth_js
        from solver.constants import DEFAULT_UA
        from solver.html_builder import build_config, render_html

        context = browser.new_context()
        page = context.new_page()
        page.add_init_script(get_stealth_js())

        # Build Turnstile HTML
        config = build_config(
            sitekey=sitekey, widget_type=widget_type,
            action=body.get("action"), cdata=body.get("cdata"),
            theme=body.get("theme", "auto"), size=body.get("size", "normal"),
            language=body.get("language", "auto"),
            appearance=body.get("appearance"),
            execution=body.get("execution"),
        )
        html = render_html(config)

        # Intercept the URL and serve our HTML
        url_with_slash = url if url.endswith("/") else url + "/"
        page.route(url_with_slash + "**", lambda route: route.fulfill(
            body=html, status=200, content_type="text/html; charset=utf-8"))

        # Navigate
        page.goto(url_with_slash, timeout=timeout * 1000, wait_until="domcontentloaded")

        # Wait for the token — NO xdotool needed for managed/non-interactive widgets
        # The Turnstile widget auto-solves on render for managed type
        token = None
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            token = page.evaluate("""() => {
                // Check the hidden input
                const input = document.querySelector('input[name="cf-turnstile-response"]');
                if (input && input.value) return input.value;
                // Check the callback response
                if (window.turnstile && window.turnstile.getResponse) {
                    try { return window.turnstile.getResponse(); } catch(e) {}
                }
                return null;
            }""")
            if token:
                break
            # For managed widgets, sometimes a click is needed.
            # Use CDP Input.dispatchMouseEvent (not detected by Cloudflare)
            # instead of xdotool.
            if time.monotonic() - t0 > 5:  # after 5s, try clicking via CDP
                try:
                    # Get the iframe position
                    iframe = page.query_selector('iframe[src*="challenges.cloudflare.com"]')
                    if iframe:
                        box = iframe.bounding_box()
                        if box:
                            # Click center of the widget via Playwright mouse API
                            # (CDP-level, not JS — harder to detect)
                            page.mouse.click(box["x"] + box["width"] / 2,
                                           box["y"] + box["height"] / 2)
                            time.sleep(1)
                except Exception:
                    pass
            time.sleep(0.5)

        elapsed = int((time.monotonic() - t0) * 1000)
        ua = DEFAULT_UA

        try: context.close()
        except: pass

        if token:
            return {
                "token": token, "elapsed_ms": elapsed,
                "useragent": ua, "status": "success",
                "attempts": 1, "widget_type": widget_type,
                "proxy_used": None, "error": None,
            }
        else:
            return {
                "token": None, "elapsed_ms": elapsed,
                "status": "failed", "attempts": 1,
                "widget_type": widget_type, "proxy_used": None,
                "error": "token_empty_after_wait",
            }

    except Exception as e:
        return {
            "token": None, "elapsed_ms": 0,
            "status": "failed", "attempts": 1,
            "widget_type": body.get("widget_type", "managed"),
            "proxy_used": None, "error": str(e)[:200],
        }


def main():
    if len(sys.argv) < 2:
        print(json.dumps([{"status": "failed", "error": "missing tasks"}]))
        sys.exit(1)

    tasks = json.loads(sys.argv[1])
    if not isinstance(tasks, list):
        tasks = [tasks]

    os.environ.setdefault("DISPLAY", ":99")

    # Check for dummy-only tasks (no Chrome needed)
    all_dummy = all(t.get("sitekey") == "1x00000000000000000000AA" for t in tasks)
    if all_dummy:
        results = [solve_single_context(None, t) for t in tasks]
        print(json.dumps(results))
        return

    try:
        from patchright.sync_api import sync_playwright
        from solver.stealth import get_launch_args
        from solver.constants import DEFAULT_UA

        args = get_launch_args()
        args.append(f"--user-agent={DEFAULT_UA}")

        with sync_playwright() as pw:
            browser = pw.chromium.launch(
                headless=False,
                args=args + ["--headless=new"],
                ignore_default_args=["--enable-automation"],
                channel="chrome",
            )

            # Solve all tasks in parallel using multiple contexts
            # Use ThreadPoolExecutor since patchright sync API is thread-safe
            # within a single browser process
            max_workers = min(len(tasks), 4)  # 3-4 parallel contexts
            with ThreadPoolExecutor(max_workers=max_workers) as executor:
                futures = [executor.submit(solve_single_context, browser, t) for t in tasks]
                results = [f.result() for f in futures]

            browser.close()
            print(json.dumps(results))

    except Exception as e:
        # Fall back to individual results with the error
        results = [{
            "token": None, "elapsed_ms": 0,
            "status": "failed", "attempts": 1,
            "widget_type": t.get("widget_type", "managed"),
            "proxy_used": None, "error": str(e)[:200],
        } for t in tasks]
        print(json.dumps(results))


if __name__ == "__main__":
    main()
