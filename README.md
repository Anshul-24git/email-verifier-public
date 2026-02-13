# Email Verifier Dashboard (Multi-Provider, Quota + TTL aware)

Local dashboard that accepts up to 40 emails and returns only valid emails.

It now supports provider pooling with automatic failover:
- Hunter
- Abstract (Email Reputation API)
- ZeroBounce

## Setup

```bash
cd email_verifier
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

## Configure

Set provider keys and quota settings in `.env`.

```bash
PORT=8012
VERIFIER_DB_PATH=data/verifier.db

HUNTER_API_KEY=...
ABSTRACT_API_KEY=...
ZEROBOUNCE_API_KEY=...
```

Defaults in `.env.example` are configured for:
- Hunter: limit `50`, stop at `49` (keeps 1 credit; reads Hunter `credits` bucket)
- Abstract: limit `100`, stop at `99` (keeps 1 credit)
- ZeroBounce: limit `100`, stop at `99` (keeps 1 credit)

## Run

```bash
source .venv/bin/activate
python app.py
```

Open: `http://127.0.0.1:8012`

## Validity Rules (strict)
- Hunter: `status=valid`
- Abstract: `email_deliverability.status=deliverable`
- ZeroBounce: `status=valid`

Only valid emails are shown in:
- copy output box
- tabular results

## Quota + Failover Behavior
- Provider usage is tracked in local SQLite (`VERIFIER_DB_PATH`).
- Monthly revival per provider via `*_RESET_DAY`.
- Provider auto-pauses at `*_STOP_AT`.
- If one provider hits threshold/quota/rate issues, router tries next provider without breaking the batch.
- Hunter and ZeroBounce live quota sync is attempted each run via their account/credits APIs.

## TTL Cache
- Valid and not-valid responses are cached separately via provider-specific TTLs.
- Cache hits prevent extra API calls and save credits.

## Provider Docs
- Hunter: [API v2 docs](https://hunter.io/api-documentation/v2)
- Abstract: [Email Validation docs](https://docs.abstractapi.com/api/email-validation)
- ZeroBounce: [Email Validation API quickstart](https://www.zerobounce.net/docs/email-validation-api-quickstart)
