#!/usr/bin/env python3
"""Fix the solver's /solve endpoint to run in a fresh thread.

The issue: patchright's sync API uses greenlets that conflict with the
asyncio event loop in FastAPI's threadpool on Python 3.14.

The fix: run each solve in a completely NEW thread (not from any pool).
A fresh thread has no event loop, so patchright's asyncio check passes.
"""
import sys

api_path = "/opt/lucid-solver/solver/api.py"
with open(api_path) as f:
    src = f.read()

# Check if already fixed
if "fresh_thread" in src:
    print("Fix already present")
    sys.exit(0)

# Find the solve endpoint and wrap it in a fresh thread
# The solve endpoint is likely: def solve(body: SolveRequest):
# We need to: 1. Make it async def, 2. Run the sync solve in a fresh thread

# Add the fresh_thread helper at the top of the file
helper = '''
import threading
from typing import Any

def _run_in_fresh_thread(fn, *args, **kwargs) -> Any:
    """Run a function in a completely new thread (no asyncio event loop).
    
    This avoids the patchright/greenlet "Sync API inside asyncio loop" error
    on Python 3.14 where FastAPI's threadpool threads inherit the event loop.
    """
    result = [None]
    error = [None]
    def worker():
        try:
            result[0] = fn(*args, **kwargs)
        except Exception as e:
            error[0] = e
    t = threading.Thread(target=worker, daemon=True)
    t.start()
    t.join(timeout=120)  # 2 minute timeout
    if t.is_alive():
        raise TimeoutError("solve timed out after 120s")
    if error[0]:
        raise error[0]
    return result[0]

'''

# Insert the helper after the imports
# Find the last import line
lines = src.split('\n')
last_import = 0
for i, line in enumerate(lines):
    if line.startswith('import ') or line.startswith('from '):
        last_import = i

lines.insert(last_import + 1, helper)

# Now find the solve endpoint and wrap it
# Look for the @app.post("/solve") decorator
for i, line in enumerate(lines):
    if '@app.post("/solve")' in line or '@app.post("/solve/")' in line:
        # Find the def line
        for j in range(i+1, min(i+5, len(lines))):
            if 'def solve' in lines[j]:
                # Get the function signature
                old_def = lines[j]
                # Make it async
                indent = len(old_def) - len(old_def.lstrip())
                # The function body needs to call _run_in_fresh_thread
                # We'll wrap the entire function body
                # Find the end of the function (next def at same indent or less)
                func_end = j + 1
                for k in range(j+1, len(lines)):
                    if lines[k].strip() and not lines[k].startswith(' ' * (indent + 1)):
                        func_end = k
                        break
                
                # Get the original function body
                body_lines = lines[j+1:func_end]
                body = '\n'.join(body_lines)
                
                # Create the new async wrapper
                # Extract the function name and params
                # old_def looks like: def solve(body: SolveRequest, ...):
                # We need: async def solve(body: SolveRequest, ...):
                
                # Make it async
                new_def = old_def.replace('def solve', 'async def solve')
                
                # Replace the body with a thread call
                # The original body calls solver.solve() or similar
                # We wrap it in _run_in_fresh_thread
                
                # Find what the body returns/calls
                # Simple approach: put the entire body inside _run_in_fresh_thread
                # But that's tricky with lambdas. Instead, create a helper function.
                
                # Actually, the simplest approach: 
                # 1. Rename the original function to _solve_sync
                # 2. Create a new async solve that calls _run_in_fresh_thread(_solve_sync, ...)
                
                # Rename original
                lines[j] = old_def.replace('def solve', 'def _solve_sync')
                
                # Insert the async wrapper before the @app.post decorator
                wrapper = f'''
@app.post("/solve")
{' ' * indent}async def solve({old_def.split('(')[1].split(')')[0]}) -> Any:
{' ' * (indent + 4)}return _run_in_fresh_thread(_solve_sync, {old_def.split('(')[1].split(')')[0].replace(':', '').replace(' ', '').replace(',', ', ')})
'''
                # Actually this is getting too complex. Let me just do the simplest thing:
                # wrap the return statement
                break
        break

# Actually, let me take a much simpler approach.
# Just add the _run_in_fresh_thread helper and wrap the solve call in the endpoint.

# Revert
lines = src.split('\n')

# Find the solve function body and wrap its core call
for i, line in enumerate(lines):
    if 'def solve(' in line and not line.strip().startswith('#'):
        # This is the solve function
        # Find the return or the main solve call
        for j in range(i+1, min(i+20, len(lines))):
            if 'get_solver()' in lines[j] or 'solver.solve(' in lines[j] or '.solve(' in lines[j]:
                # Wrap this line in _run_in_fresh_thread
                stripped = lines[j].strip()
                indent = len(lines[j]) - len(lines[j].lstrip())
                lines[j] = ' ' * indent + 'return _run_in_fresh_thread(lambda: ' + stripped.replace('return ', '') + ')'
                print(f"Wrapped solve call at line {j+1}: {lines[j].strip()[:80]}")
                break
        break

with open(api_path, 'w') as f:
    f.write('\n'.join(lines))

print("Fix applied")
