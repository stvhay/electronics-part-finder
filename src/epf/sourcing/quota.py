"""Persistent SQLite rate-limit budgeter, negative cache, and taxonomy cache (SPEC.md §11.4)."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any

import orjson

from epf.core.db import Database
from epf.core.models import QuotaEntry, utc_now
from epf.sourcing.base import QuotaExhaustedError

WARN_RATE_LIMIT_WARNING = "RATE_LIMIT_WARNING"
WARN_RATE_LIMIT_EXHAUSTED = "RATE_LIMIT_EXHAUSTED"
WARN_STALE_CACHE_USED = "STALE_CACHE_USED"

DEFAULT_WARN_RATIO = 0.80
DEFAULT_HARD_STOP_RATIO = 0.95
DEFAULT_NEGATIVE_CACHE_TTL_SECONDS = 86400  # 24h
DEFAULT_TAXONOMY_CACHE_TTL_SECONDS = 604800  # 7d


def next_utc_midnight(now: datetime | None = None) -> datetime:
    """Return the next UTC midnight strictly after ``now`` (FU-001 fallback)."""
    ref = utc_now() if now is None else now
    ref_utc = ref.astimezone(UTC) if ref.tzinfo else ref.replace(tzinfo=UTC)
    return datetime(ref_utc.year, ref_utc.month, ref_utc.day, tzinfo=UTC) + timedelta(days=1)


def _ensure_utc(dt: datetime) -> datetime:
    return dt.astimezone(UTC) if dt.tzinfo else dt.replace(tzinfo=UTC)


def _parse_int_header(headers_lower: Mapping[str, str], *names: str) -> int | None:
    for name in names:
        raw = headers_lower.get(name)
        if raw is None:
            continue
        cleaned = raw.strip()
        if not cleaned:
            continue
        try:
            return int(cleaned)
        except ValueError:
            try:
                return int(float(cleaned))
            except ValueError:
                continue
    return None


def parse_retry_after(value: str | None, now: datetime) -> tuple[int | None, datetime | None]:
    """Parse HTTP ``Retry-After`` header as delta-seconds or RFC 7231 HTTP-date."""
    if not value:
        return None, None
    cleaned = value.strip()
    if not cleaned:
        return None, None
    now_utc = _ensure_utc(now)
    try:
        seconds = max(0, int(float(cleaned)))
        return seconds, now_utc + timedelta(seconds=seconds)
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(cleaned)
        dt_utc = _ensure_utc(dt)
        delta = max(0, int((dt_utc - now_utc).total_seconds()))
        return delta, dt_utc
    except (TypeError, ValueError):
        return None, None


def parse_reset_header(value: str | None, now: datetime) -> datetime | None:
    """Parse ``X-RateLimit-Reset`` as epoch seconds, delta seconds, ISO-8601, or HTTP-date."""
    if not value:
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    now_utc = _ensure_utc(now)
    try:
        num = float(cleaned)
        # Treat large numbers (>= 1e9, year ~2001+) as UNIX epoch timestamps, small as deltas.
        if num >= 1_000_000_000:
            return datetime.fromtimestamp(num, tz=UTC)
        if num >= 0:
            return now_utc + timedelta(seconds=num)
    except (ValueError, OverflowError, OSError):
        pass
    try:
        dt = datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
        return _ensure_utc(dt)
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(cleaned)
        return _ensure_utc(dt)
    except (TypeError, ValueError):
        return None


@contextmanager
def _write_tx(conn: sqlite3.Connection) -> Iterator[None]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


class RateLimitBudgeter:
    """Persistent quota tracker, 24h negative cache, and 7-day taxonomy cache over ``Database``."""

    def __init__(
        self,
        db: Database,
        *,
        warn_threshold: float = DEFAULT_WARN_RATIO,
        hard_stop_threshold: float = DEFAULT_HARD_STOP_RATIO,
        negative_cache_ttl_seconds: int = DEFAULT_NEGATIVE_CACHE_TTL_SECONDS,
        taxonomy_cache_ttl_seconds: int = DEFAULT_TAXONOMY_CACHE_TTL_SECONDS,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        if not (0.0 < warn_threshold <= hard_stop_threshold <= 1.0):
            raise ValueError(
                "Thresholds must satisfy 0 < warn_threshold <= hard_stop_threshold <= 1.0"
            )
        self.db = db
        self.warn_threshold = warn_threshold
        self.hard_stop_threshold = hard_stop_threshold
        self.negative_cache_ttl_seconds = negative_cache_ttl_seconds
        self.taxonomy_cache_ttl_seconds = taxonomy_cache_ttl_seconds
        self._clock = clock

    def _now(self) -> datetime:
        return _ensure_utc(self._clock())

    @staticmethod
    def usage_ratio(entry: QuotaEntry) -> float | None:
        """Compute daily usage fraction in [0.0, 1.0], or None if limit/remaining unknown."""
        if entry.limit_day is None or entry.limit_day <= 0 or entry.remaining_day is None:
            return None
        used = max(0, entry.limit_day - entry.remaining_day)
        return min(1.0, used / entry.limit_day)

    def _row_to_quota(self, row: sqlite3.Row) -> QuotaEntry:
        reset_raw = row["reset_at"]
        reset_dt = _ensure_utc(datetime.fromisoformat(reset_raw)) if reset_raw else None
        return QuotaEntry(
            remaining_day=row["remaining_day"],
            limit_day=row["limit_day"],
            remaining_minute=row["remaining_minute"],
            limit_minute=row["limit_minute"],
            reset_at=reset_dt,
        )

    def _apply_window_rollover(
        self,
        entry: QuotaEntry,
        now: datetime,
        *,
        updated_at: datetime | None = None,
    ) -> QuotaEntry:
        """If the recorded reset window has elapsed, refresh minute/daily quota appropriately."""
        if entry.reset_at is not None:
            reset_utc = _ensure_utc(entry.reset_at)
            if now >= reset_utc:
                is_midnight_reset = (
                    reset_utc.hour == 0 and reset_utc.minute == 0 and reset_utc.second == 0
                )
                same_utc_day = (
                    updated_at is not None
                    and now < next_utc_midnight(_ensure_utc(updated_at))
                )
                is_short_burst_cooldown = (
                    entry.remaining_minute == 0
                    and entry.remaining_day is not None
                    and entry.remaining_day > 0
                    and not is_midnight_reset
                    and same_utc_day
                )
                if is_short_burst_cooldown:
                    return QuotaEntry(
                        remaining_day=entry.remaining_day,
                        limit_day=entry.limit_day,
                        remaining_minute=entry.limit_minute,
                        limit_minute=entry.limit_minute,
                        reset_at=next_utc_midnight(now),
                    )
                return QuotaEntry(
                    remaining_day=entry.limit_day,
                    limit_day=entry.limit_day,
                    remaining_minute=entry.limit_minute,
                    limit_minute=entry.limit_minute,
                    reset_at=next_utc_midnight(now),
                )
        return entry

    def get_status(self, provider: str) -> QuotaEntry:
        """Return persisted quota state for ``provider`` (empty QuotaEntry if unseen)."""
        key = provider.strip().lower()
        row = self.db.connection.execute(
            "SELECT * FROM rate_limits WHERE provider = ?",
            (key,),
        ).fetchone()
        if row is None:
            return QuotaEntry()
        entry = self._row_to_quota(row)
        updated_raw = row["updated_at"]
        updated_dt = _ensure_utc(datetime.fromisoformat(updated_raw)) if updated_raw else None
        return self._apply_window_rollover(entry, self._now(), updated_at=updated_dt)

    def get_all_statuses(self) -> dict[str, QuotaEntry]:
        """Return persisted quota snapshots for all tracked providers."""
        rows = self.db.connection.execute(
            "SELECT * FROM rate_limits ORDER BY provider ASC"
        ).fetchall()
        now = self._now()
        results: dict[str, QuotaEntry] = {}
        for row in rows:
            updated_raw = row["updated_at"]
            updated_dt = (
                _ensure_utc(datetime.fromisoformat(updated_raw)) if updated_raw else None
            )
            results[str(row["provider"])] = self._apply_window_rollover(
                self._row_to_quota(row), now, updated_at=updated_dt
            )
        return results

    def set_quota(self, provider: str, entry: QuotaEntry) -> QuotaEntry:
        """Persist an explicit QuotaEntry snapshot for ``provider``."""
        key = provider.strip().lower()
        now = self._now()
        reset_at = _ensure_utc(entry.reset_at) if entry.reset_at is not None else None
        stored = entry.model_copy(update={"reset_at": reset_at})
        with _write_tx(self.db.connection):
            self.db.connection.execute(
                """
                INSERT INTO rate_limits (
                    provider, remaining_day, limit_day, remaining_minute,
                    limit_minute, reset_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(provider) DO UPDATE SET
                    remaining_day = excluded.remaining_day,
                    limit_day = excluded.limit_day,
                    remaining_minute = excluded.remaining_minute,
                    limit_minute = excluded.limit_minute,
                    reset_at = excluded.reset_at,
                    updated_at = excluded.updated_at
                """,
                (
                    key,
                    stored.remaining_day,
                    stored.limit_day,
                    stored.remaining_minute,
                    stored.limit_minute,
                    stored.reset_at.isoformat() if stored.reset_at is not None else None,
                    now.isoformat(),
                ),
            )
        return stored

    def check_before_request(self, provider: str) -> list[str]:
        """Validate quota before making an outbound API call.

        Raises ``QuotaExhaustedError`` when usage >= 95% or remaining <= 0.
        Returns a warning list containing ``RATE_LIMIT_WARNING`` at >= 80% usage.
        """
        key = provider.strip().lower()
        entry = self.get_status(key)
        now = self._now()

        if entry.remaining_day is not None and entry.remaining_day <= 0:
            retry_s: int | None = None
            if entry.reset_at is not None:
                retry_s = max(0, int((_ensure_utc(entry.reset_at) - now).total_seconds()))
            raise QuotaExhaustedError(
                key,
                quota=entry,
                retry_after_seconds=retry_s,
                reason=WARN_RATE_LIMIT_EXHAUSTED,
                message=f"Provider '{key}' daily quota exhausted (0 remaining).",
            )

        ratio = self.usage_ratio(entry)
        if ratio is not None and ratio >= self.hard_stop_threshold:
            retry_s = None
            if entry.reset_at is not None:
                retry_s = max(0, int((_ensure_utc(entry.reset_at) - now).total_seconds()))
            pct = round(ratio * 100.0, 1)
            raise QuotaExhaustedError(
                key,
                quota=entry,
                retry_after_seconds=retry_s,
                reason=WARN_RATE_LIMIT_EXHAUSTED,
                message=(
                    f"Provider '{key}' reached hard-stop quota threshold "
                    f"({pct}% >= {round(self.hard_stop_threshold * 100.0, 1)}%)."
                ),
            )

        if entry.remaining_minute is not None and entry.remaining_minute <= 0:
            retry_s = None
            if entry.reset_at is not None:
                retry_s = max(0, int((_ensure_utc(entry.reset_at) - now).total_seconds()))
            raise QuotaExhaustedError(
                key,
                quota=entry,
                retry_after_seconds=retry_s,
                reason=WARN_RATE_LIMIT_EXHAUSTED,
                message=f"Provider '{key}' burst/minute quota exhausted.",
            )

        warnings: list[str] = []
        if ratio is not None and ratio >= self.warn_threshold:
            pct = round(ratio * 100.0, 1)
            warnings.append(
                f"{WARN_RATE_LIMIT_WARNING}: provider '{key}' daily quota at {pct}% "
                f"({entry.remaining_day}/{entry.limit_day} remaining)."
            )
        return warnings

    def record_response(
        self,
        provider: str,
        status_code: int,
        headers: Mapping[str, str],
    ) -> tuple[QuotaEntry, list[str], int | None]:
        """Persist rate-limit headers from any HTTP response (including 4xx/429).

        Falls back to next UTC midnight when ``x-ratelimit-reset`` and ``retry-after``
        are absent (FU-001 / Spike S1 finding).

        Returns ``(updated_quota, warnings, retry_after_seconds)``.
        """
        key = provider.strip().lower()
        now = self._now()
        headers_lower = {k.lower(): v for k, v in headers.items()}
        prev = self.get_status(key)

        limit_day = _parse_int_header(
            headers_lower,
            "x-ratelimit-limit",
            "x-ratelimit-limit-day",
        )
        remaining_day = _parse_int_header(
            headers_lower,
            "x-ratelimit-remaining",
            "x-ratelimit-remaining-day",
        )
        limit_minute = _parse_int_header(
            headers_lower,
            "x-burstlimit-limit",
            "x-ratelimit-limit-minute",
        )
        remaining_minute = _parse_int_header(
            headers_lower,
            "x-burstlimit-remaining",
            "x-ratelimit-remaining-minute",
        )

        retry_after_s, retry_after_dt = parse_retry_after(
            headers_lower.get("retry-after"), now
        )
        reset_dt = parse_reset_header(headers_lower.get("x-ratelimit-reset"), now)

        # Merge with previously persisted values if headers were partial.
        eff_limit_day = limit_day if limit_day is not None else prev.limit_day
        eff_remaining_day = remaining_day if remaining_day is not None else prev.remaining_day
        eff_limit_minute = limit_minute if limit_minute is not None else prev.limit_minute
        eff_remaining_minute = (
            remaining_minute if remaining_minute is not None else prev.remaining_minute
        )

        if status_code == 429 and remaining_day is None:
            # Ensure exhausted state is recorded even when upstream omits x-ratelimit-remaining.
            if retry_after_dt is None or (retry_after_s is not None and retry_after_s >= 3600):
                eff_remaining_day = 0
            else:
                eff_remaining_minute = 0

        # Resolve reset_at: explicit x-ratelimit-reset > Retry-After > next UTC midnight (FU-001).
        eff_reset_at = reset_dt or retry_after_dt or next_utc_midnight(now)

        updated = QuotaEntry(
            remaining_day=eff_remaining_day,
            limit_day=eff_limit_day,
            remaining_minute=eff_remaining_minute,
            limit_minute=eff_limit_minute,
            reset_at=eff_reset_at,
        )
        # Only persist if we got quota headers or a 429, or if we already track this provider.
        has_quota_signal = (
            status_code == 429
            or limit_day is not None
            or remaining_day is not None
            or limit_minute is not None
            or remaining_minute is not None
            or reset_dt is not None
            or retry_after_dt is not None
        )
        if has_quota_signal:
            updated = self.set_quota(key, updated)

        warnings: list[str] = []
        ratio = self.usage_ratio(updated)
        if (
            status_code == 429
            or (updated.remaining_day is not None and updated.remaining_day <= 0)
            or (ratio is not None and ratio >= self.hard_stop_threshold)
        ):
            warnings.append(WARN_RATE_LIMIT_EXHAUSTED)
        elif ratio is not None and ratio >= self.warn_threshold:
            pct = round(ratio * 100.0, 1)
            warnings.append(
                f"{WARN_RATE_LIMIT_WARNING}: provider '{key}' daily quota at {pct}% "
                f"({updated.remaining_day}/{updated.limit_day} remaining)."
            )

        return updated, warnings, retry_after_s

    def is_negative_cached(self, provider: str, lookup_key: str) -> str | None:
        """Return cached miss reason if ``(provider, lookup_key)`` is within TTL, else None."""
        prov = provider.strip().lower()
        key = lookup_key.strip()
        row = self.db.connection.execute(
            """
            SELECT reason, cached_at, ttl_seconds FROM negative_cache
            WHERE provider = ? AND lookup_key = ?
            """,
            (prov, key),
        ).fetchone()
        if row is None:
            return None
        cached_at = _ensure_utc(datetime.fromisoformat(str(row["cached_at"])))
        ttl = int(row["ttl_seconds"])
        if self._now() >= cached_at + timedelta(seconds=ttl):
            return None
        return str(row["reason"] or "not_found")

    def record_negative_cache(
        self,
        provider: str,
        lookup_key: str,
        reason: str = "not_found",
        *,
        ttl_seconds: int | None = None,
    ) -> None:
        """Persist a 24h (default) negative cache entry for an MPN/SKU miss."""
        prov = provider.strip().lower()
        key = lookup_key.strip()
        ttl = self.negative_cache_ttl_seconds if ttl_seconds is None else ttl_seconds
        now = self._now()
        with _write_tx(self.db.connection):
            self.db.connection.execute(
                """
                INSERT INTO negative_cache (
                    provider, lookup_key, reason, cached_at, ttl_seconds
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(provider, lookup_key) DO UPDATE SET
                    reason = excluded.reason,
                    cached_at = excluded.cached_at,
                    ttl_seconds = excluded.ttl_seconds
                """,
                (prov, key, reason, now.isoformat(), ttl),
            )

    def clear_negative_cache(self, provider: str, lookup_key: str | None = None) -> int:
        """Delete one or all negative cache entries for ``provider``."""
        prov = provider.strip().lower()
        with _write_tx(self.db.connection):
            if lookup_key is None:
                cur = self.db.connection.execute(
                    "DELETE FROM negative_cache WHERE provider = ?",
                    (prov,),
                )
            else:
                cur = self.db.connection.execute(
                    "DELETE FROM negative_cache WHERE provider = ? AND lookup_key = ?",
                    (prov, lookup_key.strip()),
                )
        return cur.rowcount

    def get_taxonomy_cache(
        self,
        provider: str,
        cache_key: str,
        *,
        allow_stale: bool = False,
    ) -> tuple[Any | None, bool]:
        """Return ``(payload, is_stale)`` from ``taxonomy_cache``, or ``(None, False)``."""
        prov = provider.strip().lower()
        key = cache_key.strip()
        row = self.db.connection.execute(
            """
            SELECT payload_json, cached_at, ttl_seconds FROM taxonomy_cache
            WHERE provider = ? AND cache_key = ?
            """,
            (prov, key),
        ).fetchone()
        if row is None:
            return None, False
        cached_at = _ensure_utc(datetime.fromisoformat(str(row["cached_at"])))
        ttl = int(row["ttl_seconds"])
        is_stale = self._now() >= cached_at + timedelta(seconds=ttl)
        if is_stale and not allow_stale:
            return None, False
        return orjson.loads(row["payload_json"]), is_stale

    def set_taxonomy_cache(
        self,
        provider: str,
        cache_key: str,
        payload: Any,
        *,
        ttl_seconds: int | None = None,
    ) -> None:
        """Persist a 7-day (default) taxonomy or parameter-ID cache payload."""
        prov = provider.strip().lower()
        key = cache_key.strip()
        ttl = self.taxonomy_cache_ttl_seconds if ttl_seconds is None else ttl_seconds
        now = self._now()
        encoded = orjson.dumps(payload, option=orjson.OPT_SORT_KEYS).decode("utf-8")
        with _write_tx(self.db.connection):
            self.db.connection.execute(
                """
                INSERT INTO taxonomy_cache (
                    provider, cache_key, payload_json, cached_at, ttl_seconds
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(provider, cache_key) DO UPDATE SET
                    payload_json = excluded.payload_json,
                    cached_at = excluded.cached_at,
                    ttl_seconds = excluded.ttl_seconds
                """,
                (prov, key, encoded, now.isoformat(), ttl),
            )
