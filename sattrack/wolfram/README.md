# SatTrack v2 — Wolfram Cloud Verification Deployment Guide

These two Wolfram Language `APIFunction` files give SatTrack an independent commercial 3rd-party verifier (**"Dual-Verified: SymPy 50-digit + Wolfram Cloud"**).

## Privacy Guarantee
`api/verify_wolfram.py` enforces a strict numeric allowlist firewall before any outbound HTTPS request.
**Never sent to Wolfram Cloud:** `satellite_name`, `norad_id`, `org_id`, `site_name`, `notes`, or any customer identifier.

## Option A — Deploy via `wolframscript` (CLI)
1. Authenticate once:
   ```bash
   wolframscript -authenticate
   ```
2. Deploy RF Link Budget verifier:
   ```bash
   wolframscript -file SatTrackVerify.wl
   ```
3. Deploy Orbit SSA / Foster Pc verifier:
   ```bash
   wolframscript -file SatTrackOrbitVerify.wl
   ```
4. Copy the returned `https://www.wolframcloud.com/obj/.../sattrack/verify-rf-v1` and `.../verify-orbit-v1` URLs.

## Option B — Wire Into `sattrack-api` (Cluster-Wide)
Set the Kubernetes secret keys on `tinai-space/sattrack-api-secrets` (without echoing tokens):
- `WOLFRAM_CLOUD_URL` — RF verifier URL (`.../sattrack/verify-rf-v1`)
- `WOLFRAM_ORBIT_CLOUD_URL` — Optional Orbit verifier URL (`.../sattrack/verify-orbit-v1`)
- `WOLFRAM_CLOUD_KEY` — Optional shared secret checked via `X-SatTrack-Key`
- `WOLFRAM_APP_ID` — Alternative fallback for Wolfram|Alpha Short Answers API (`https://api.wolframalpha.com/v1/result`)

## Option C — Enterprise Tenant BYOK
Enterprise customers can paste their own Wolfram Cloud URL inside **Admin → Integrations → Wolfram Cloud Verification (BYOK)** (`provider = wolfram_cloud`). Their key stays in `BFF_WOLFRAM_CLOUD_TOKEN` / Vault and never shares quotas with other tenants.

## Cost Control
Every Wolfram result is cached by deterministic SHA-256 hash of the anonymized physics payload (`24h` TTL, `1,024` entries LRU), so repeated verifications on identical parameters consume **0 Wolfram Cloud Credits**.
