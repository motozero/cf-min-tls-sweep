# cf-min-tls-sweep

A small, well-commented Python script for sweeping the Cloudflare zone-level **Minimum TLS Version** setting across every zone in one or more accounts.

Cloudflare's `min_tls_version` setting is per-zone. There's no built-in "default this for every zone in my account or org" toggle, so when you want a uniform floor (e.g. TLS 1.2) across a large estate, you sweep the API.

This script does that, with dry-run, account scoping, skip-if-already-set, and rate limiting baked in.

## Why this script exists

If you operate a Cloudflare estate with more than a handful of zones, you've probably wanted to enforce TLS 1.2+ everywhere. The zone-level Minimum TLS Version setting is the right knob (it rejects pre-1.2 clients at the TLS handshake), but it has to be applied to each zone individually. This is a simple, readable example of doing that at scale.

It's deliberately heavily commented to be useful for people learning Python or learning the Cloudflare API.

## Requires

- Python 3.10+
- `requests` (`pip install -r requirements.txt`)
- A Cloudflare API token with these permissions:
  - `Zone Settings:Edit` (to PATCH the setting)
  - `Zone:Read` (to list zones)
  - `Account:Read` (to list accounts; not needed if you pass `--account-ids`)

Create tokens here: <https://dash.cloudflare.com/profile/api-tokens>

## Install

```bash
git clone https://github.com/<you>/cf-min-tls-sweep.git
cd cf-min-tls-sweep
pip install -r requirements.txt
```

## Usage

```bash
export CLOUDFLARE_API_TOKEN="<your token>"

# 1. Dry-run across every account the token can see
python min-tls-sweep.py --dry-run

# 2. Scope to specific accounts
python min-tls-sweep.py --dry-run --account-ids 1234abcd,5678efgh

# 3. Apply for real, skipping zones already at 1.2
python min-tls-sweep.py --skip-already-set

# 4. Target TLS 1.3 instead of 1.2
python min-tls-sweep.py --min-tls 1.3 --skip-already-set
```

### Flags

| Flag | Default | Purpose |
| --- | --- | --- |
| `--token` | `$CLOUDFLARE_API_TOKEN` | Cloudflare API token |
| `--account-ids` | every account the token can see | Comma-separated account IDs to target |
| `--min-tls` | `1.2` | Target version (one of `1.0`, `1.1`, `1.2`, `1.3`) |
| `--dry-run` | off | Print intended changes without making PATCH calls |
| `--skip-already-set` | off | Skip zones already at the target version (one GET per zone) |
| `--rate-limit-sleep` | `0.25` | Seconds to sleep between write calls |

### Output

Per-zone result lines go to **stdout** so you can grep / pipe them:

```
  [ok] example.com: set min_tls_version -> 1.2
  [skip] another.example.com: already at 1.2
  [fail] broken.example.com: HTTP 403: Authentication error
```

Progress messages and the final summary go to **stderr** so they don't pollute the structured output.

The process exits non-zero if any zone failed.

## What about the WAF approach?

Cloudflare's WAF custom rules support a `cf.tls_version` field, so you can write an account-level WAF custom ruleset that blocks pre-1.2 traffic. That's a valid alternative or complementary pattern. Considerations:

- The zone-level Minimum TLS Version setting (what this script touches) rejects connections at the **TLS handshake**.
- The WAF rule lets the handshake complete and blocks at the **HTTP layer**. The result for the client is similar, but the connection counts as a processed request.

For most "enforce a floor" use cases, the zone-level setting is the cleanest. For "enforce a floor on every zone, including new ones added later, without re-running a script," the account-level WAF custom ruleset is worth a look.

Docs:

- [Minimum TLS Version (zone setting)](https://developers.cloudflare.com/ssl/edge-certificates/additional-options/minimum-tls/)
- [WAF Custom Rules](https://developers.cloudflare.com/waf/custom-rules/)
- [Account-level custom rulesets (Enterprise)](https://developers.cloudflare.com/waf/account/custom-rulesets/)
- [`cf.tls_version` field reference](https://developers.cloudflare.com/ruleset-engine/rules-language/fields/reference/cf.tls_version/)

## License

MIT. See `LICENSE`.
