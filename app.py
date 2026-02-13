import os
import re
import time
from calendar import monthrange
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

import requests
from dotenv import load_dotenv
from flask import Flask, render_template, request

from storage import get_conn, init_db, utc_now_iso

HUNTER_VERIFY_URL = "https://api.hunter.io/v2/email-verifier"
HUNTER_ACCOUNT_URL = "https://api.hunter.io/v2/account"
ABSTRACT_REPUTATION_URL = "https://emailreputation.abstractapi.com/v1/"
ZEROBOUNCE_VERIFY_URL = "https://api.zerobounce.net/v2/validate"
ZEROBOUNCE_CREDITS_URL = "https://api.zerobounce.net/v2/getcredits"
MAX_EMAILS = 40
EMAIL_SPLIT_RE = re.compile(r"[\s,;]+")
EMAIL_SHAPE_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


@dataclass
class ProviderConfig:
    provider_id: str
    kind: str
    api_key: str
    monthly_limit: int
    stop_at: int
    reset_day: int
    ttl_valid_days: int
    ttl_not_valid_days: int
    priority: int
    min_interval_s: float


def parse_input(raw: str) -> List[str]:
    parts = [p.strip() for p in EMAIL_SPLIT_RE.split(raw or "") if p.strip()]
    seen = set()
    unique = []
    for email in parts:
        lowered = email.lower()
        if lowered not in seen:
            seen.add(lowered)
            unique.append(email)
    return unique


def is_valid_shape(email: str) -> bool:
    return bool(EMAIL_SHAPE_RE.match(email))


def parse_positive_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
        return value if value > 0 else default
    except ValueError:
        return default


def parse_positive_float(name: str, default: float) -> float:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
        return value if value > 0 else default
    except ValueError:
        return default


def clamp_reset_day(day: int) -> int:
    return min(max(day, 1), 28)


def resolve_stop_at(prefix: str, monthly_limit: int, default_reserve: int) -> int:
    raw_stop = os.getenv(f"{prefix}_STOP_AT", "").strip()
    if raw_stop:
        try:
            val = int(raw_stop)
            return min(max(val, 1), monthly_limit)
        except ValueError:
            pass
    reserve = parse_positive_int(f"{prefix}_RESERVE", default_reserve)
    return min(max(monthly_limit - reserve, 1), monthly_limit)


def load_providers() -> List[ProviderConfig]:
    providers: List[ProviderConfig] = []

    hunter_key = os.getenv("HUNTER_API_KEY", "").strip()
    if hunter_key:
        hunter_limit = parse_positive_int("HUNTER_MONTHLY_LIMIT", 50)
        providers.append(
            ProviderConfig(
                provider_id="hunter",
                kind="hunter",
                api_key=hunter_key,
                monthly_limit=hunter_limit,
                stop_at=resolve_stop_at("HUNTER", hunter_limit, default_reserve=1),
                reset_day=clamp_reset_day(parse_positive_int("HUNTER_RESET_DAY", 1)),
                ttl_valid_days=parse_positive_int("HUNTER_TTL_VALID_DAYS", 30),
                ttl_not_valid_days=parse_positive_int("HUNTER_TTL_NOT_VALID_DAYS", 7),
                priority=parse_positive_int("HUNTER_PRIORITY", 1),
                min_interval_s=parse_positive_float("HUNTER_MIN_INTERVAL_S", 0.12),
            )
        )

    abstract_key = os.getenv("ABSTRACT_API_KEY", "").strip()
    if abstract_key:
        abstract_limit = parse_positive_int("ABSTRACT_MONTHLY_LIMIT", 100)
        providers.append(
            ProviderConfig(
                provider_id="abstract",
                kind="abstract",
                api_key=abstract_key,
                monthly_limit=abstract_limit,
                stop_at=resolve_stop_at("ABSTRACT", abstract_limit, default_reserve=1),
                reset_day=clamp_reset_day(parse_positive_int("ABSTRACT_RESET_DAY", 1)),
                ttl_valid_days=parse_positive_int("ABSTRACT_TTL_VALID_DAYS", 30),
                ttl_not_valid_days=parse_positive_int("ABSTRACT_TTL_NOT_VALID_DAYS", 7),
                priority=parse_positive_int("ABSTRACT_PRIORITY", 2),
                min_interval_s=parse_positive_float("ABSTRACT_MIN_INTERVAL_S", 1.05),
            )
        )

    zerobounce_key = os.getenv("ZEROBOUNCE_API_KEY", "").strip()
    if zerobounce_key:
        zerobounce_limit = parse_positive_int("ZEROBOUNCE_MONTHLY_LIMIT", 100)
        providers.append(
            ProviderConfig(
                provider_id="zerobounce",
                kind="zerobounce",
                api_key=zerobounce_key,
                monthly_limit=zerobounce_limit,
                stop_at=resolve_stop_at("ZEROBOUNCE", zerobounce_limit, default_reserve=1),
                reset_day=clamp_reset_day(parse_positive_int("ZEROBOUNCE_RESET_DAY", 1)),
                ttl_valid_days=parse_positive_int("ZEROBOUNCE_TTL_VALID_DAYS", 30),
                ttl_not_valid_days=parse_positive_int("ZEROBOUNCE_TTL_NOT_VALID_DAYS", 7),
                priority=parse_positive_int("ZEROBOUNCE_PRIORITY", 3),
                min_interval_s=parse_positive_float("ZEROBOUNCE_MIN_INTERVAL_S", 0.25),
            )
        )

    providers.sort(key=lambda p: p.priority)
    return providers


def month_shift(year: int, month: int, delta: int) -> Tuple[int, int]:
    total = (year * 12 + (month - 1)) + delta
    return total // 12, (total % 12) + 1


def cycle_key_for(provider: ProviderConfig, now: datetime) -> str:
    if now.day >= provider.reset_day:
        year, month = now.year, now.month
    else:
        year, month = month_shift(now.year, now.month, -1)
    return f"{year:04d}-{month:02d}-d{provider.reset_day:02d}"


def cycle_window_for(provider: ProviderConfig, cycle_key: str) -> Tuple[str, str]:
    year = int(cycle_key[0:4])
    month = int(cycle_key[5:7])
    start_day = min(provider.reset_day, monthrange(year, month)[1])
    start = datetime(year, month, start_day, tzinfo=timezone.utc)
    next_year, next_month = month_shift(year, month, 1)
    end_day = min(provider.reset_day, monthrange(next_year, next_month)[1])
    end = datetime(next_year, next_month, end_day, tzinfo=timezone.utc)
    return start.date().isoformat(), end.date().isoformat()


def build_state_dict(
    provider: ProviderConfig,
    used: int,
    monthly_limit: int,
    stop_at: int,
    cycle_key: str,
) -> Dict:
    remaining = max(monthly_limit - used, 0)
    active = used < stop_at
    cycle_start, cycle_end = cycle_window_for(provider, cycle_key)
    return {
        "provider_id": provider.provider_id,
        "used": used,
        "limit": monthly_limit,
        "remaining": remaining,
        "stop_at": stop_at,
        "active": active,
        "cycle_key": cycle_key,
        "cycle_start": cycle_start,
        "cycle_end": cycle_end,
    }


def ensure_provider_state(conn, provider: ProviderConfig) -> Dict:
    now = datetime.now(timezone.utc)
    cycle_key = cycle_key_for(provider, now)
    row = conn.execute(
        """
        SELECT provider_id, monthly_limit, stop_at, used, cycle_key
        FROM provider_state
        WHERE provider_id = ?
        """,
        (provider.provider_id,),
    ).fetchone()

    monthly_limit = provider.monthly_limit
    stop_at = min(max(provider.stop_at, 1), monthly_limit)

    if row is None:
        used = 0
        conn.execute(
            """
            INSERT INTO provider_state (provider_id, monthly_limit, stop_at, used, cycle_key, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                provider.provider_id,
                monthly_limit,
                stop_at,
                used,
                cycle_key,
                utc_now_iso(),
            ),
        )
        conn.commit()
    else:
        used = int(row["used"]) if row["cycle_key"] == cycle_key else 0
        conn.execute(
            """
            UPDATE provider_state
            SET monthly_limit = ?, stop_at = ?, used = ?, cycle_key = ?, updated_at = ?
            WHERE provider_id = ?
            """,
            (
                monthly_limit,
                stop_at,
                used,
                cycle_key,
                utc_now_iso(),
                provider.provider_id,
            ),
        )
        conn.commit()

    return build_state_dict(provider, used, monthly_limit, stop_at, cycle_key)


def set_provider_state(
    conn,
    provider: ProviderConfig,
    *,
    used: Optional[int] = None,
    monthly_limit: Optional[int] = None,
    stop_at: Optional[int] = None,
) -> Dict:
    row = conn.execute(
        """
        SELECT monthly_limit, stop_at, used, cycle_key
        FROM provider_state
        WHERE provider_id = ?
        """,
        (provider.provider_id,),
    ).fetchone()
    if row is None:
        ensure_provider_state(conn, provider)
        row = conn.execute(
            """
            SELECT monthly_limit, stop_at, used, cycle_key
            FROM provider_state
            WHERE provider_id = ?
            """,
            (provider.provider_id,),
        ).fetchone()

    current_limit = int(row["monthly_limit"])
    current_stop_at = int(row["stop_at"])
    current_used = int(row["used"])
    cycle_key = row["cycle_key"]

    next_limit = int(monthly_limit if monthly_limit is not None else current_limit)
    next_limit = max(next_limit, 1)
    next_stop_at = int(stop_at if stop_at is not None else current_stop_at)
    next_stop_at = min(max(next_stop_at, 1), next_limit)
    next_used = int(used if used is not None else current_used)
    next_used = min(max(next_used, 0), next_limit)

    conn.execute(
        """
        UPDATE provider_state
        SET monthly_limit = ?, stop_at = ?, used = ?, updated_at = ?
        WHERE provider_id = ?
        """,
        (next_limit, next_stop_at, next_used, utc_now_iso(), provider.provider_id),
    )
    conn.commit()

    return build_state_dict(provider, next_used, next_limit, next_stop_at, cycle_key)


def increment_provider_usage(conn, provider: ProviderConfig, state: Dict) -> Dict:
    return set_provider_state(conn, provider, used=int(state["used"]) + 1)


def mark_provider_exhausted(conn, provider: ProviderConfig, state: Dict) -> Dict:
    return set_provider_state(conn, provider, used=int(state["limit"]))


def sync_provider_quota_remote(
    session: requests.Session,
    conn,
    provider: ProviderConfig,
    state: Dict,
) -> Optional[Dict]:
    try:
        if provider.kind == "hunter":
            response = session.get(HUNTER_ACCOUNT_URL, params={"api_key": provider.api_key}, timeout=20)
            if response.status_code != 200:
                return None
            payload = response.json().get("data", {})
            bucket = (os.getenv("HUNTER_QUOTA_BUCKET", "credits").strip().lower() or "credits")
            request_data = payload.get("requests", {}) or {}
            quota_data = request_data.get(bucket) or request_data.get("credits") or request_data.get("verifications") or {}
            used = int(float(quota_data.get("used", 0) or 0))
            available = int(float(quota_data.get("available", 0) or 0))
            # Hunter account payload typically returns total monthly allowance in "available".
            # If a provider returns remaining credits instead, fall back to used + available.
            monthly_limit = available if available >= used else used + available
            monthly_limit = max(monthly_limit, 1)
            stop_at = min(max(provider.stop_at, 1), monthly_limit)
            return set_provider_state(
                conn,
                provider,
                used=used,
                monthly_limit=monthly_limit,
                stop_at=stop_at,
            )

        if provider.kind == "zerobounce":
            response = session.get(ZEROBOUNCE_CREDITS_URL, params={"api_key": provider.api_key}, timeout=20)
            if response.status_code != 200:
                return None
            payload = response.json()
            remaining = int(float(payload.get("Credits", payload.get("credits", 0)) or 0))
            monthly_limit = max(int(state["limit"]), remaining, 1)
            used = max(monthly_limit - remaining, 0)
            stop_at = min(max(provider.stop_at, 1), monthly_limit)
            return set_provider_state(
                conn,
                provider,
                used=used,
                monthly_limit=monthly_limit,
                stop_at=stop_at,
            )

    except (ValueError, requests.RequestException):
        return None

    return None


def get_fresh_cache(conn, email: str, now: datetime) -> Optional[Dict]:
    row = conn.execute(
        """
        SELECT provider_id, status, result, score, decision
        FROM verification_cache
        WHERE email = ? AND expires_at > ?
        ORDER BY checked_at DESC
        LIMIT 1
        """,
        (email.lower(), now.isoformat()),
    ).fetchone()
    if row is None:
        return None
    return {
        "provider_id": row["provider_id"],
        "status": row["status"],
        "result": row["result"],
        "score": row["score"],
        "decision": row["decision"],
    }


def upsert_cache(
    conn,
    provider: ProviderConfig,
    email: str,
    status: str,
    result: str,
    score: Optional[int],
    decision: str,
) -> None:
    ttl_days = provider.ttl_valid_days if decision == "VALID" else provider.ttl_not_valid_days
    now = datetime.now(timezone.utc)
    expires_at = now + timedelta(days=ttl_days)
    conn.execute(
        """
        INSERT INTO verification_cache (
            provider_id, email, status, result, score, decision, checked_at, expires_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(provider_id, email) DO UPDATE SET
            status = excluded.status,
            result = excluded.result,
            score = excluded.score,
            decision = excluded.decision,
            checked_at = excluded.checked_at,
            expires_at = excluded.expires_at
        """,
        (
            provider.provider_id,
            email.lower(),
            status,
            result,
            score,
            decision,
            now.isoformat(),
            expires_at.isoformat(),
        ),
    )
    conn.commit()


def normalize_score(value) -> Optional[int]:
    if value is None:
        return None
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return None
    if numeric <= 1:
        return int(round(numeric * 100))
    return int(round(numeric))


def hunter_request(session: requests.Session, email: str, api_key: str) -> Tuple[Dict, str]:
    params = {"email": email, "api_key": api_key}
    max_attempts = 8

    for attempt in range(max_attempts):
        response = session.get(HUNTER_VERIFY_URL, params=params, timeout=20)
        code = response.status_code

        if code == 200:
            data = response.json().get("data", {})
            return {
                "status": str(data.get("status") or ""),
                "result": str(data.get("result") or ""),
                "score": normalize_score(data.get("score")),
            }, "ok"

        if code == 202:
            if attempt < max_attempts - 1:
                time.sleep(1.0)
                continue
            return {}, "pending"

        if code == 222:
            return {}, "smtp_unavailable"
        if code == 401:
            return {}, "auth_error"
        if code == 402:
            return {}, "quota_exceeded"
        if code == 429:
            return {}, "rate_limited"
        if code >= 500:
            return {}, "server_error"

        return {}, f"http_{code}"

    return {}, "pending"


def abstract_request(session: requests.Session, email: str, api_key: str) -> Tuple[Dict, str]:
    url = os.getenv("ABSTRACT_API_URL", ABSTRACT_REPUTATION_URL).strip() or ABSTRACT_REPUTATION_URL
    params = {"api_key": api_key, "email": email}

    response = session.get(url, params=params, timeout=20)
    code = response.status_code

    if code == 200:
        payload = response.json()
        if isinstance(payload.get("error"), dict):
            error_code = str(payload["error"].get("code") or "").lower()
            if "unauthorized" in error_code:
                return {}, "auth_error"
            if "quota" in error_code:
                return {}, "quota_exceeded"
            return {}, "provider_error"

        deliverability = payload.get("email_deliverability") or {}
        quality = payload.get("email_quality") or {}
        status = str(deliverability.get("status") or payload.get("deliverability") or "")
        result = str(deliverability.get("status_detail") or "")
        score = normalize_score(quality.get("score", payload.get("quality_score")))
        return {"status": status, "result": result, "score": score}, "ok"

    if code == 401:
        return {}, "auth_error"
    if code == 422:
        return {}, "quota_exceeded"
    if code == 429:
        return {}, "rate_limited"
    if code >= 500:
        return {}, "server_error"

    return {}, f"http_{code}"


def zerobounce_request(session: requests.Session, email: str, api_key: str) -> Tuple[Dict, str]:
    params = {"api_key": api_key, "email": email}
    response = session.get(ZEROBOUNCE_VERIFY_URL, params=params, timeout=20)
    code = response.status_code

    if code == 200:
        payload = response.json()
        err = str(payload.get("error") or "").strip()
        if err:
            lower_err = err.lower()
            if "credit" in lower_err or "insufficient" in lower_err:
                return {}, "quota_exceeded"
            if "api key" in lower_err or "invalid" in lower_err:
                return {}, "auth_error"
            return {}, "provider_error"

        status = str(payload.get("status") or "")
        result = str(payload.get("sub_status") or "")
        return {"status": status, "result": result, "score": None}, "ok"

    if code == 401:
        return {}, "auth_error"
    if code in {402, 422}:
        return {}, "quota_exceeded"
    if code == 429:
        return {}, "rate_limited"
    if code >= 500:
        return {}, "server_error"

    return {}, f"http_{code}"


def provider_request(session: requests.Session, provider: ProviderConfig, email: str) -> Tuple[Dict, str]:
    try:
        if provider.kind == "hunter":
            return hunter_request(session, email, provider.api_key)
        if provider.kind == "abstract":
            return abstract_request(session, email, provider.api_key)
        if provider.kind == "zerobounce":
            return zerobounce_request(session, email, provider.api_key)
    except requests.RequestException:
        return {}, "request_failed"

    return {}, "provider_not_implemented"


def evaluate(provider: ProviderConfig, data: Dict) -> str:
    status = str(data.get("status") or "").strip().lower()

    if provider.kind == "hunter":
        return "VALID" if status == "valid" else "NOT_VALID"

    if provider.kind == "abstract":
        return "VALID" if status == "deliverable" else "NOT_VALID"

    if provider.kind == "zerobounce":
        return "VALID" if status == "valid" else "NOT_VALID"

    return "NOT_VALID"


def call_consumed_credit(call_status: str) -> bool:
    if call_status in {"quota_exceeded", "auth_error", "rate_limited", "request_failed"}:
        return False
    return True


def has_routable_provider(
    providers: List[ProviderConfig],
    state_map: Dict[str, Dict],
    blocked_providers: set,
) -> bool:
    for provider in providers:
        provider_id = provider.provider_id
        if provider_id in blocked_providers:
            continue
        state = state_map.get(provider_id, {})
        if state.get("active"):
            return True
    return False


def throttle_provider(provider: ProviderConfig, last_call_at: Dict[str, float]) -> None:
    last = last_call_at.get(provider.provider_id)
    if last is None:
        return
    elapsed = time.monotonic() - last
    wait_s = provider.min_interval_s - elapsed
    if wait_s > 0:
        time.sleep(wait_s)


load_dotenv()
app = Flask(__name__)


@app.route("/", methods=["GET", "POST"])
def index():
    raw_input = ""
    valid_emails = []
    valid_rows = []
    errors = []

    providers = load_providers()
    db_path = os.getenv("VERIFIER_DB_PATH", "data/verifier.db")
    os.makedirs(os.path.dirname(db_path) or ".", exist_ok=True)
    conn = get_conn(db_path)
    init_db(conn)

    state_map: Dict[str, Dict] = {}
    for provider in providers:
        state_map[provider.provider_id] = ensure_provider_state(conn, provider)

    if request.method == "POST":
        raw_input = request.form.get("emails", "")
        if not providers:
            errors.append("No provider API key configured. Add at least one provider key in .env.")
        else:
            emails = parse_input(raw_input)
            if not emails:
                errors.append("Please provide at least one email.")
            elif len(emails) > MAX_EMAILS:
                errors.append(f"Maximum {MAX_EMAILS} emails per run. You provided {len(emails)}.")
            else:
                with requests.Session() as session:
                    # Sync live quota where providers expose it.
                    for provider in providers:
                        synced = sync_provider_quota_remote(session, conn, provider, state_map[provider.provider_id])
                        if synced is not None:
                            state_map[provider.provider_id] = synced

                    blocked_providers = set()
                    last_call_at: Dict[str, float] = {}

                    for email in emails:
                        if not is_valid_shape(email):
                            continue

                        cached = get_fresh_cache(conn, email, datetime.now(timezone.utc))
                        if cached is not None:
                            if cached["decision"] == "VALID":
                                valid_emails.append(email)
                                valid_rows.append(
                                    {
                                        "email": email,
                                        "status": cached["status"],
                                        "result": cached["result"],
                                        "score": cached["score"] if cached["score"] is not None else "",
                                        "decision": "VALID",
                                        "provider": cached["provider_id"],
                                    }
                                )
                            continue

                        verified = False
                        for provider in providers:
                            provider_id = provider.provider_id
                            state = state_map[provider_id]
                            if provider_id in blocked_providers:
                                continue
                            if not state["active"]:
                                continue

                            throttle_provider(provider, last_call_at)
                            data, call_status = provider_request(session, provider, email)
                            last_call_at[provider_id] = time.monotonic()

                            if call_consumed_credit(call_status):
                                state_map[provider_id] = increment_provider_usage(conn, provider, state)
                                state = state_map[provider_id]

                            if call_status != "ok":
                                if call_status == "quota_exceeded":
                                    state_map[provider_id] = mark_provider_exhausted(conn, provider, state)
                                    blocked_providers.add(provider_id)
                                elif call_status in {"rate_limited", "auth_error"}:
                                    blocked_providers.add(provider_id)
                                continue

                            decision = evaluate(provider, data)
                            upsert_cache(
                                conn=conn,
                                provider=provider,
                                email=email,
                                status=str(data.get("status") or ""),
                                result=str(data.get("result") or ""),
                                score=data.get("score"),
                                decision=decision,
                            )

                            if decision == "VALID":
                                valid_emails.append(email)
                                valid_rows.append(
                                    {
                                        "email": email,
                                        "status": str(data.get("status") or ""),
                                        "result": str(data.get("result") or ""),
                                        "score": data.get("score") if data.get("score") is not None else "",
                                        "decision": "VALID",
                                        "provider": provider_id,
                                    }
                                )

                            verified = True
                            break

                        if not verified and not has_routable_provider(providers, state_map, blocked_providers):
                            errors.append("All providers are at threshold/limit. Remaining emails were skipped.")
                            break

    provider_states = [state_map[p.provider_id] for p in providers]
    conn.close()

    valid_output = ",".join(valid_emails)
    return render_template(
        "index.html",
        raw_input=raw_input,
        valid_output=valid_output,
        valid_rows=valid_rows,
        provider_states=provider_states,
        errors=errors,
        max_emails=MAX_EMAILS,
    )


if __name__ == "__main__":
    port = int(os.getenv("PORT", "8012"))
    app.run(host="127.0.0.1", port=port, debug=False)
