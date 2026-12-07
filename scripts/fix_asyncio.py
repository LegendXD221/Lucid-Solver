#!/usr/bin/env python3
"""Fix the Playwright sync API + asyncio conflict on Python 3.14."""
import sys

core_path = "/opt/lucid-solver/solver/core.py"
with open(core_path) as f:
    src = f.read()

# The fix: at the start of the solve() method, create a fresh event loop
# so Playwright's sync API doesn't detect a running asyncio loop.
fix_line = "        import asyncio; asyncio.set_event_loop(asyncio.new_event_loop())  # py3.14 fix"

if fix_line in src:
    print("Fix already present")
    sys.exit(0)

# Find the solve method and add the fix right after its def line
lines = src.split("\n")
for i, line in enumerate(lines):
    if "def solve(self, url, sitekey" in line:
        lines.insert(i + 1, fix_line)
        print(f"Inserted fix at line {i+2}")
        break
else:
    print("ERROR: could not find solve method")
    sys.exit(1)

with open(core_path, "w") as f:
    f.write("\n".join(lines))

print("Fix applied successfully")
