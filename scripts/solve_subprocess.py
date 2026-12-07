#!/usr/bin/env python3
"""Subprocess solver — runs the REAL solver in a fresh Python process.

In a subprocess there's NO asyncio event loop, so patchright's sync API
works perfectly. This reuses ALL the solver's existing logic (stealth,
token polling, xdotool, etc.) — we just call solver.solve() directly.

Usage:
  python3 solve_subprocess.py '{"url":"...","sitekey":"...","widget_type":"managed"}'
"""
import sys, json, os

def main():
    if len(sys.argv) < 2:
        print(json.dumps({"status": "failed", "error": "missing body", "token": None}))
        sys.exit(1)

    body = json.loads(sys.argv[1])
    url = body.get("url", "")
    sitekey = body.get("sitekey", "")
    widget_type = body.get("widget_type", "managed")
    proxy = body.get("proxy")

    os.environ.setdefault("DISPLAY", ":99")

    # Dummy sitekey short-circuit (matches solver's own behavior)
    if sitekey == "1x00000000000000000000AA":
        print(json.dumps({
            "token": "XXXX.DUMMY.TOKEN.XXXX",
            "elapsed_ms": 0,
            "useragent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36",
            "status": "success", "attempts": 0,
            "widget_type": widget_type, "proxy_used": None, "error": None,
        }))
        return

    try:
        # Import and use the REAL solver — no asyncio loop in a subprocess!
        from solver.core import TurnstileSolver

        solver = TurnstileSolver(
            headless=True,
            max_retries=int(os.environ.get("MAX_RETRIES", "2")),
            timeout=int(os.environ.get("SOLVE_TIMEOUT", "15")),
            browser_type=os.environ.get("BROWSER_TYPE", "chrome"),
        )

        token, ua = solver.solve(
            url=url, sitekey=sitekey, proxy=proxy, widget_type=widget_type,
            action=body.get("action"), cdata=body.get("cdata"),
            theme=body.get("theme", "auto"), size=body.get("size", "normal"),
            language=body.get("language", "auto"),
            appearance=body.get("appearance"), execution=body.get("execution"),
        )

        if token:
            print(json.dumps({
                "token": token, "elapsed_ms": 0, "useragent": ua or "",
                "status": "success", "attempts": 1,
                "widget_type": widget_type, "proxy_used": None, "error": None,
            }))
        else:
            print(json.dumps({
                "token": None, "elapsed_ms": 0, "status": "failed",
                "attempts": 1, "widget_type": widget_type,
                "proxy_used": None, "error": "token_empty",
            }))

    except Exception as e:
        print(json.dumps({
            "token": None, "elapsed_ms": 0,
            "status": "failed", "attempts": 1,
            "widget_type": widget_type, "proxy_used": None,
            "error": str(e)[:200],
        }))

if __name__ == "__main__":
    main()
