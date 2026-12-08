#!/usr/bin/env python3
"""Direct nodriver diagnostic — checks what's actually on the page."""
import asyncio, nodriver as uc

async def test():
    browser = await uc.start(headless=False, browser_args=[
        "--no-sandbox", "--disable-dev-shm-usage",
        "--disable-background-timer-throttling",
        "--disable-renderer-backgrounding",
        "--window-size=1280,800",
    ])
    tab = await browser.get("https://peet.ws/turnstile-test/managed.html")
    await asyncio.sleep(5)

    # Check what's on the page
    title = await tab.evaluate("document.title")
    print(f"title: {title}")

    ts = await tab.evaluate("typeof window.turnstile")
    print(f"window.turnstile type: {ts}")

    div = await tab.evaluate("document.querySelector('.cf-turnstile') ? 'found' : 'not found'")
    print(f".cf-turnstile div: {div}")

    sk = await tab.evaluate("document.querySelector('[data-sitekey]') ? document.querySelector('[data-sitekey]').getAttribute('data-sitekey') : 'none'")
    print(f"data-sitekey: {sk}")

    iframes = await tab.evaluate("document.querySelectorAll('iframe').length")
    print(f"iframe count after 5s: {iframes}")

    body = await tab.evaluate("document.body.innerHTML.substring(0, 800)")
    print(f"body HTML (first 800): {body}")

    # Wait more for widget to render
    await asyncio.sleep(10)
    iframes2 = await tab.evaluate("document.querySelectorAll('iframe').length")
    print(f"iframe count after 15s: {iframes2}")

    # Try force render
    try:
        render_result = await tab.evaluate(
            "try { if (window.turnstile) { turnstile.render('.cf-turnstile', {sitekey: '0x4AAAAAAACBaIWFpKex6R84'}); 'rendered'; } else { 'no turnstile object'; } } catch(e) { e.toString() }"
        )
        print(f"force render: {render_result}")
    except Exception as e:
        print(f"force render error: {e}")

    await asyncio.sleep(10)
    iframes3 = await tab.evaluate("document.querySelectorAll('iframe').length")
    print(f"iframe count after force render: {iframes3}")

    token = await tab.evaluate(
        "(() => { const input = document.querySelector('input[name=\"cf-turnstile-response\"]'); return input ? input.value : 'no input'; })()"
    )
    print(f"token: {token}")

    browser.stop()

asyncio.run(test())
