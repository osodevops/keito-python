from __future__ import annotations

import contextlib
import math
import random
import re
import time
from datetime import datetime, timezone
from email.utils import format_datetime, parsedate_to_datetime
from typing import Any, Optional, TypeVar
from urllib.parse import urlsplit, urlunsplit

import httpx

from keito._version import VERSION
from keito.core.api_error import (
    KeitoApiError,
    KeitoAuthError,
    KeitoConflictError,
    KeitoConnectionError,
    KeitoForbiddenError,
    KeitoNotFoundError,
    KeitoRateLimitError,
    KeitoServerError,
    KeitoTimeoutError,
    KeitoValidationError,
)
from keito.core.request_options import RequestOptions

T = TypeVar("T")

_MAX_RETRY_AFTER = 60.0
_RETRYABLE_STATUS_CODES = {408, 429, 500, 502, 503, 504}
_IDEMPOTENT_METHODS = {"GET", "PUT", "DELETE", "HEAD", "OPTIONS"}


def _normalize_base_url(base_url: str) -> str:
    parts = urlsplit(base_url)
    if (
        parts.scheme not in {"http", "https"}
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or parts.query
        or parts.fragment
    ):
        raise ValueError("base_url must be an HTTP(S) URL without credentials, query or fragment")
    path = parts.path.rstrip("/")
    if path.endswith("/api/v2"):
        path = path[: -len("/api/v2")]
    return urlunsplit((parts.scheme, parts.netloc, path, "", ""))


def _may_retry(method: str, headers: dict[str, str], *, multipart: bool) -> bool:
    if multipart:
        return False
    return method.upper() in _IDEMPOTENT_METHODS or any(
        name.lower() == "idempotency-key" and value.strip() for name, value in headers.items()
    )


_ERROR_MAP: dict[int, type[KeitoApiError]] = {
    400: KeitoValidationError,
    401: KeitoAuthError,
    403: KeitoForbiddenError,
    404: KeitoNotFoundError,
    409: KeitoConflictError,
}


def _calculate_backoff(attempt: int) -> float:
    base: float = min(2 ** (attempt - 1) * 0.5, 8.0)
    jitter: float = random.random() * base * 0.5
    return base + jitter


_RFC850 = re.compile(
    r"(Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday), "
    r"(\d{2})-([A-Z][a-z]{2})-(\d{2}) (\d{2}:\d{2}:\d{2}) GMT",
    re.ASCII,
)
_ASCTIME = re.compile(
    r"([A-Z][a-z]{2}) ([A-Z][a-z]{2}) ( [1-9]|[12]\d|3[01]) (\d{2}:\d{2}:\d{2}) (\d{4})", re.ASCII
)


def _canonical_http_date(header: str, now: float) -> str:
    # RFC 9110 §5.6.7 requires UTC for asctime and a moving cutoff for RFC 850 years.
    rfc850 = _RFC850.fullmatch(header)
    if rfc850:
        weekday, day, month, short_year, clock = rfc850.groups()
        limit = datetime.fromtimestamp(now, timezone.utc).year + 50
        year = limit - (limit - int(short_year)) % 100
        return f"{weekday[:3]}, {day} {month} {year} {clock} GMT"
    asctime = _ASCTIME.fullmatch(header)
    if asctime:
        weekday, month, day, clock, year_text = asctime.groups()
        return f"{weekday}, {int(day):02d} {month} {year_text} {clock} GMT"
    return header


def _parse_retry_after(response: httpx.Response) -> Optional[float]:
    header = response.headers.get("retry-after", "").strip()
    if header.isascii() and header.isdecimal():
        return float(header)
    try:
        now = time.time()
        header = _canonical_http_date(header, now)
        date = parsedate_to_datetime(header)
        if date.tzinfo is None or format_datetime(date, usegmt=True) != header:
            return None
        delay = date.timestamp() - now
        return delay if delay >= 0 else None
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def _retry_delay(response: httpx.Response, attempt: int) -> float:
    if response.status_code in {429, 503}:
        delay = _parse_retry_after(response)
        if delay is not None:
            # Never retry earlier than requested or block indefinitely.
            if delay > _MAX_RETRY_AFTER:
                _raise_for_status(response)
            return delay
    return _calculate_backoff(attempt)


def _raise_for_status(response: httpx.Response) -> None:
    if response.is_success:
        return

    body: Optional[dict[str, Any]] = None
    with contextlib.suppress(Exception):
        body = response.json()

    kwargs: dict[str, Any] = {
        "body": body,
        "headers": response.headers,
        "raw_response": response,
    }

    status = response.status_code

    if status == 429:
        retry_after = _parse_retry_after(response)
        if retry_after is not None and not math.isfinite(retry_after):
            retry_after = None
        raise KeitoRateLimitError(retry_after=retry_after, **kwargs)

    if status in _ERROR_MAP:
        raise _ERROR_MAP[status](**kwargs)

    if 500 <= status < 600:
        raise KeitoServerError(status_code=status, **kwargs)

    raise KeitoApiError(
        f"Unexpected status code: {status}",
        status_code=status,
        **kwargs,
    )


class HttpClient:
    """Synchronous HTTP client with retry logic."""

    def __init__(
        self,
        *,
        api_key: str,
        account_id: str,
        base_url: str = "https://app.keito.ai",
        timeout: float = 60.0,
        max_retries: int = 2,
        httpx_client: Optional[httpx.Client] = None,
    ) -> None:
        self._api_key = api_key
        self._account_id = account_id
        self._base_url = _normalize_base_url(base_url)
        self._timeout = timeout
        self._max_retries = max_retries
        self._owns_client = httpx_client is None
        self._client = httpx_client or httpx.Client()

    def _build_headers(self, extra: Optional[dict[str, Any]] = None) -> dict[str, str]:
        headers: dict[str, str] = {
            "Authorization": f"Bearer {self._api_key}",
            "Keito-Account-Id": self._account_id,
            "User-Agent": f"keito-python/{VERSION}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        if extra:
            headers.update({k: str(v) for k, v in extra.items()})
        return headers

    def request(
        self,
        method: str,
        path: str,
        *,
        json: Optional[dict[str, Any]] = None,
        params: Optional[dict[str, Any]] = None,
        files: Optional[dict[str, Any]] = None,
        request_options: Optional[RequestOptions] = None,
    ) -> httpx.Response:
        opts = request_options or {}
        opts_retries = opts.get("max_retries")
        max_retries: int = opts_retries if opts_retries is not None else self._max_retries
        opts_timeout = opts.get("timeout")
        timeout: float = opts_timeout if opts_timeout is not None else self._timeout
        extra_headers = opts.get("additional_headers")

        url = f"{self._base_url}{path}"
        headers = self._build_headers(extra_headers)
        if files is not None:
            # HTTPX owns the multipart boundary, including with caller headers.
            headers = {k: v for k, v in headers.items() if k.lower() != "content-type"}

        # Filter out None values from params
        if params:
            params = {k: v for k, v in params.items() if v is not None}

        is_idempotent = _may_retry(method, headers, multipart=files is not None)
        last_exc: Optional[Exception] = None

        for attempt in range(max_retries + 1):
            try:
                response = self._client.request(
                    method=method.upper(),
                    url=url,
                    headers=headers,
                    json=json,
                    params=params,
                    files=files,
                    timeout=timeout,
                )
            except httpx.TimeoutException as e:
                last_exc = e
                if attempt < max_retries and is_idempotent:
                    time.sleep(_calculate_backoff(attempt + 1))
                    continue
                raise KeitoTimeoutError(str(e)) from e
            except httpx.ConnectError as e:
                last_exc = e
                if attempt < max_retries and is_idempotent:
                    time.sleep(_calculate_backoff(attempt + 1))
                    continue
                raise KeitoConnectionError(str(e)) from e

            if response.status_code in _RETRYABLE_STATUS_CODES and attempt < max_retries:
                if not is_idempotent:
                    _raise_for_status(response)

                time.sleep(_retry_delay(response, attempt + 1))
                continue

            _raise_for_status(response)
            return response

        if last_exc:
            raise last_exc
        raise KeitoApiError("Max retries exceeded", status_code=0)

    def close(self) -> None:
        if self._owns_client:
            self._client.close()


class AsyncHttpClient:
    """Asynchronous HTTP client with retry logic."""

    def __init__(
        self,
        *,
        api_key: str,
        account_id: str,
        base_url: str = "https://app.keito.ai",
        timeout: float = 60.0,
        max_retries: int = 2,
        httpx_client: Optional[httpx.AsyncClient] = None,
    ) -> None:
        self._api_key = api_key
        self._account_id = account_id
        self._base_url = _normalize_base_url(base_url)
        self._timeout = timeout
        self._max_retries = max_retries
        self._owns_client = httpx_client is None
        self._client = httpx_client or httpx.AsyncClient()

    def _build_headers(self, extra: Optional[dict[str, Any]] = None) -> dict[str, str]:
        headers: dict[str, str] = {
            "Authorization": f"Bearer {self._api_key}",
            "Keito-Account-Id": self._account_id,
            "User-Agent": f"keito-python/{VERSION}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        if extra:
            headers.update({k: str(v) for k, v in extra.items()})
        return headers

    async def request(
        self,
        method: str,
        path: str,
        *,
        json: Optional[dict[str, Any]] = None,
        params: Optional[dict[str, Any]] = None,
        files: Optional[dict[str, Any]] = None,
        request_options: Optional[RequestOptions] = None,
    ) -> httpx.Response:
        import asyncio

        opts = request_options or {}
        opts_retries = opts.get("max_retries")
        max_retries: int = opts_retries if opts_retries is not None else self._max_retries
        opts_timeout = opts.get("timeout")
        timeout: float = opts_timeout if opts_timeout is not None else self._timeout
        extra_headers = opts.get("additional_headers")

        url = f"{self._base_url}{path}"
        headers = self._build_headers(extra_headers)
        if files is not None:
            headers = {k: v for k, v in headers.items() if k.lower() != "content-type"}

        if params:
            params = {k: v for k, v in params.items() if v is not None}

        is_idempotent = _may_retry(method, headers, multipart=files is not None)
        last_exc: Optional[Exception] = None

        for attempt in range(max_retries + 1):
            try:
                response = await self._client.request(
                    method=method.upper(),
                    url=url,
                    headers=headers,
                    json=json,
                    params=params,
                    files=files,
                    timeout=timeout,
                )
            except httpx.TimeoutException as e:
                last_exc = e
                if attempt < max_retries and is_idempotent:
                    await asyncio.sleep(_calculate_backoff(attempt + 1))
                    continue
                raise KeitoTimeoutError(str(e)) from e
            except httpx.ConnectError as e:
                last_exc = e
                if attempt < max_retries and is_idempotent:
                    await asyncio.sleep(_calculate_backoff(attempt + 1))
                    continue
                raise KeitoConnectionError(str(e)) from e

            if response.status_code in _RETRYABLE_STATUS_CODES and attempt < max_retries:
                if not is_idempotent:
                    _raise_for_status(response)

                await asyncio.sleep(_retry_delay(response, attempt + 1))
                continue

            _raise_for_status(response)
            return response

        if last_exc:
            raise last_exc
        raise KeitoApiError("Max retries exceeded", status_code=0)

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()
