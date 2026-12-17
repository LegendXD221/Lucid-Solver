# cfsolve Request-Based Solver Integration

## Status: **Ready but requires fresh profile**

The cfsolve request-based solver is fully integrated into the Lucid Turnstile Solver. It can solve Turnstile challenges without a headless browser by replaying pre-recorded challenge responses from a browser profile.

## Architecture

```
┌─────────────────────────────────────────────────────────────────┐
│                    Lucid Turnstile Solver                        │
├─────────────────────────────────────────────────────────────────┤
│  /solve endpoint                                                 │
│       │                                                          │
│       ▼                                                          │
│  ┌─────────────┐    cfsolve enabled?    ┌──────────────────┐   │
│  │  Cache Hit? │──────Yes──────────────▶│ Return cached    │   │
│  └─────────────┘                        └──────────────────┘   │
│       │ No                                                        │
│       ▼                                                          │
│  ┌─────────────┐    cfsolve ok?       ┌──────────────────┐     │
│  │ cfsolve try │──────Yes────────────▶│ Return cfsolve   │     │
│  └─────────────┘                      │ token + cache    │     │
│       │ No                            └──────────────────┘     │
│       ▼                                                          │
│  ┌─────────────┐    fallback?         ┌──────────────────┐     │
│  │   Browser   │──────Yes────────────▶│ Return browser   │     │
│  │   Solve     │                      │ token + cache    │     │
│  └─────────────┘                      └──────────────────┘     │
└─────────────────────────────────────────────────────────────────┘
```

## Configuration

Environment variables (in `.env`):

```bash
# cfsolve binary path (required)
CFSOLVE_BIN=/root/cfsolve-challenge

# Browser profile with recorded answers (required)
CFSOLVE_PROFILE=/root/safari-26-ios.json

# Enable cfsolve (auto-enabled if both files exist)
CFSOLVE_ENABLED=true

# Fallback to browser on cfsolve failure
CFSOLVE_FALLBACK=true

# Timeout for cfsolve subprocess (seconds)
CFSOLVE_TIMEOUT=30

# Seconds to wait before retrying cfsolve after failure
CFSOLVE_RETRY_S=60

# Concurrent cfsolve solves
CFSOLVE_CONCURRENCY=4
```

## Current Profile Status

**Profile: `/root/safari-26-ios.json` (Safari iOS 26.2)**

- ✅ Valid profile structure
- ✅ Contains transport, browser, timeline, orchestrator, interaction, resource_timing
- ✅ Contains `answers` and `challenge_page_answers`
- ❌ **Answers are stale** - Turnstile script version has changed since profile capture
- ❌ **Result**: cfsolve returns "the script installs no program runner"

## Capturing a Fresh Profile

### Option 1: Real Machine + Real Browser (Recommended)

Run the capture proxy on a physical machine with a real browser (not headless):

```bash
# On your machine with cfsolve built
./capture-proxy \
  --fingerprint safari-26-ios.json \
  --site https://your-target-site.com \
  --listen 0.0.0.0:8888 \
  --out ./captures \
  --ca-dir ./proxy-ca

# In browser: configure proxy to 127.0.0.1:8888
# Visit http://proxy.ca/ssl to install CA certificate
# Navigate to target site and solve Turnstile challenges manually
# Ctrl+C to stop capture proxy

# Build fresh profile from captures
./build_profile safari-26-ios.json ./captures/sessions/session-0000 ./captures/sessions/session-0001 > fresh-answers.json

# Update profile
cp safari-26-ios.json safari-26-ios-fresh.json
# Edit fresh profile to include new answers.json
```

### Option 2: VPS with Stealthed Browser (Experimental)

The VPS browser (patchright + stealth) CAN solve Turnstile but fails in capture proxy due to:
- Proxy TLS fingerprint differences
- Certificate pinning detection
- Turnstile automation detection in proxied context

**Workaround**: Use CDP network interception on the working browser to capture challenge traffic, then convert to cfsolve capture format. This requires custom tooling.

## cfsolve Binary

Located at: `/root/cfsolve-challenge` (24MB static binary)

Built from: `chris124567/cfsolve` commit `master` (Rust 1.98)

Capabilities:
- Turnstile widget solving (`--page URL --solve --sitekey KEY --blank-page`)
- Cloudflare challenge page solving (`--page URL --solve`)
- Proxy support (HTTP/HTTPS/SOCKS5)
- Custom fingerprint profiles

## Health Monitoring

`/health` endpoint includes cfsolve stats:

```json
{
  "pool": {
    "cfsolve_enabled": true,
    "cfsolve_ok": 0,
    "cfsolve_fail": 2
  }
}
```

## Response Attribution

All solve responses include `solver` field:
- `"solver": "cache"` - served from token cache
- `"solver": "browser"` - solved by headless Chrome
- `"solver": "cfsolve"` - solved by request-based solver

## Next Steps for Activation

1. **Capture fresh profile** on real machine with real browser
2. **Deploy fresh profile** to VPS: `scp fresh-profile.json root@VPS:/root/safari-26-ios-fresh.json`
2. **Update .env**: `CFSOLVE_PROFILE=/root/safari-26-ios-fresh.json`
3. **Restart solver**: `bash /root/bench_flags.sh ""`
4. **Verify**: Check `/health` for `cfsolve_ok > 0`

## Performance Targets (with fresh profile)

| Metric | Browser Solver | cfsolve (projected) |
|--------|----------------|---------------------|
| Fresh solve time | 3.8–5.5s | ~1–2s |
| CPU per solve | ~8 CPU-seconds | ~0.5 CPU-seconds |
| Max RPS (1.46 cores) | ~0.25 | ~2–3 |
| Memory | ~3.5 GB | ~3.5 GB (shared) |

## Troubleshooting

**cfsolve fails with "script installs no program runner"**
- Profile answers are stale for current Turnstile version
- Capture new profile with current Turnstile script

**cfsolve fails with "page answered HTTP 403"**
- Target site blocks the fingerprint's IP/user-agent
- Use residential proxy via `--proxy` option

**cfsolve timeout**
- Increase `CFSOLVE_TIMEOUT` (default 30s)
- Check network connectivity to challenges.cloudflare.com

**No cfsolve attempts in health**
- Verify `CFSOLVE_BIN` and `CFSOLVE_PROFILE` paths exist
- Check logs for "cfsolve_enabled" at startup
