from patchright.sync_api import sync_playwright
import sys

p = sync_playwright().start()
try:
    b = p.chromium.launch(
        headless=False,
        channel="chrome",
        args=["--no-sandbox", "--disable-gpu", "--disable-dev-shm-usage",
              "--no-first-run", "--no-default-browser-check"]
    )
    print("CHROME_LAUNCHED_OK", flush=True)
    page = b.new_page()
    page.goto("https://example.com", timeout=10000)
    print(f"PAGE_TITLE: {page.title()}", flush=True)
    b.close()
    print("DONE", flush=True)
except Exception as e:
    print(f"ERROR: {str(e)[:300]}", flush=True)
finally:
    p.stop()
