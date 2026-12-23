# LuxAlgo Multi-Timeframe Commodity Bot (MCX futures, Upstox)

Trendline breakouts and support/resistance bounces on 3m, 5m and 15m, long and short.

## Get Upstox access token (OAuth)

Upstox access tokens expire daily (~3:30 AM IST). Generate a fresh one:

1. Create an app at [Upstox Developer Console](https://account.upstox.com/developer/apps) and note **API Key** + **API Secret**.
2. Set redirect URI to something you control (e.g. `https://localhost` or a simple callback page).
3. Open this authorization URL in a browser (replace `YOUR_API_KEY` and `YOUR_REDIRECT_URI`):

```
https://api.upstox.com/v2/login/authorization/dialog?response_type=code&client_id=YOUR_API_KEY&redirect_uri=YOUR_REDIRECT_URI
```

4. After login, the redirect will contain `?code=...`. Exchange the code for a token:

```bash
curl -X POST 'https://api.upstox.com/v2/login/authorization/token' \
  -H 'Content-Type: application/x-www-form-urlencoded' \
  -H 'Accept: application/json' \
  -d 'code=AUTH_CODE' \
  -d 'client_id=YOUR_API_KEY' \
  -d 'client_secret=YOUR_API_SECRET' \
  -d 'redirect_uri=YOUR_REDIRECT_URI' \
  -d 'grant_type=authorization_code'
```

5. Copy `access_token` from the JSON response and export it:

```bash
export UPSTOX_TOKEN=eyJ...
```

Never commit real tokens. Use `.env` (gitignored) or the environment only.

## Run (paper mode is the default)

    pip install -r requirements.txt
    export UPSTOX_TOKEN=...   # expires daily at 3:30 AM IST
    python luxalgo_upstox_multi_tf_commodity.py --commodity CRUDEOIL

Run one process per commodity. `--lots` is the number of lots per timeframe.

## Before using `--mode live`

- Contract rollover: a position saved from an older contract is priced using the new contract's LTP. Close positions before expiry.
- The timeframes share one contract, so the broker nets opposite positions.
- Paper-test first; this code has not been run against live Upstox data.

## Note
The main Python engine (`luxalgo_upstox_multi_tf_commodity.py`) is ~48KB. If the file in the repo is a short placeholder, replace it with the full script from the original zip attachment.
