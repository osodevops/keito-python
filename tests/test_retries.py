from datetime import datetime, timezone
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from pytest_httpx import HTTPXMock

from keito import AsyncKeito, Keito, KeitoApiError, KeitoServerError
from keito.core.http_client import _parse_retry_after

_USER_JSON = {
    "id": "user_123",
    "email": "test@example.com",
    "is_active": True,
    "roles": [],
    "created_at": "2026-03-05T10:00:00Z",
    "updated_at": "2026-03-05T10:00:00Z",
}


def test_retries_on_500(httpx_mock: HTTPXMock):
    client = Keito(api_key="kto_test", account_id="acc_test", max_retries=2)

    # First two fail, third succeeds
    httpx_mock.add_response(status_code=500)
    httpx_mock.add_response(status_code=500)
    httpx_mock.add_response(json=_USER_JSON)

    user = client.users.me()
    assert user.id == "user_123"
    assert len(httpx_mock.get_requests()) == 3


def test_retries_on_502(httpx_mock: HTTPXMock):
    client = Keito(api_key="kto_test", account_id="acc_test", max_retries=1)

    httpx_mock.add_response(status_code=502)
    httpx_mock.add_response(json=_USER_JSON)

    user = client.users.me()
    assert user.id == "user_123"


def test_exhausted_retries_raises(httpx_mock: HTTPXMock):
    client = Keito(api_key="kto_test", account_id="acc_test", max_retries=1)

    httpx_mock.add_response(status_code=500)
    httpx_mock.add_response(status_code=500)

    with pytest.raises(KeitoServerError):
        client.users.me()


def test_no_retry_on_post(httpx_mock: HTTPXMock):
    client = Keito(api_key="kto_test", account_id="acc_test", max_retries=2)

    httpx_mock.add_response(status_code=500)

    with pytest.raises(KeitoServerError):
        client.time_entries.create(
            project_id="p",
            task_id="t",
            spent_date="2026-01-01",
            hours=1,
        )

    # POST should not retry — only 1 request
    assert len(httpx_mock.get_requests()) == 1


def test_max_retries_zero(httpx_mock: HTTPXMock):
    client = Keito(api_key="kto_test", account_id="acc_test", max_retries=0)

    httpx_mock.add_response(status_code=503)

    with pytest.raises(KeitoServerError):
        client.users.me()

    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize(
    "status,header,delay",
    [
        (503, "1", 1),
        (503, "Thu, 01 Jan 1970 00:00:04 GMT", 3),
        (503, "Thursday, 01-Jan-70 00:00:04 GMT", 3),
        (429, "Thu Jan  1 00:00:04 1970", 3),
        (503, "Friday, 01-Jan-70 00:00:04 GMT", 0.5),
        (429, "Thu Jan 01 00:00:04 1970", 0.5),
        (429, "Thursday, 31-Feb-70 00:00:04 GMT", 0.5),
        (503, "1970-01-01T00:00:04Z", 0.5),
        (503, "Thursday, 01-Jan-70 00:01:02 GMT", None),
        (429, "Thu Jan  1 00:01:02 1970", None),
        (429, "60", 60),
        (429, "0", 0),
        (429, "3seconds", 0.5),
        (429, "NaN", 0.5),
        (429, "-1", 0.5),
        (503, "Thu, 01 Jan 1970 00:00:00 GMT", 0.5),
        (503, "1.5", 0.5),
        (503, "61", None),
        (429, "9" * 400, None),
    ],
)
async def test_bounded_retry_after(httpx_mock, monkeypatch, asynchronous, status, header, delay):
    monkeypatch.setattr("time.time", lambda: 1)
    monkeypatch.setattr("random.random", lambda: 0)
    sleep = AsyncMock() if asynchronous else Mock()
    monkeypatch.setattr("asyncio.sleep" if asynchronous else "time.sleep", sleep)
    httpx_mock.add_response(status_code=status, headers={"Retry-After": header})
    if delay is not None:
        httpx_mock.add_response(json={"projects": [], "total_pages": 0})

    options = {"api_key": "test", "account_id": "account", "max_retries": 1}

    async def read():
        if asynchronous:
            async with AsyncKeito(**options) as client:
                return [project async for project in client.projects.list()]
        with Keito(**options) as client:
            return list(client.projects.list())

    if delay is None:
        with pytest.raises(KeitoApiError) as exc:
            await read()
        assert exc.value.status_code == status
        assert len(httpx_mock.get_requests()) == 1
        sleep.assert_not_called()
    else:
        assert await read() == []
        sleep.assert_called_once_with(delay)
        assert len(httpx_mock.get_requests()) == 2


def test_rfc850_year_uses_current_century_window(monkeypatch):
    now = datetime(2075, 1, 1, tzinfo=timezone.utc).timestamp()
    monkeypatch.setattr("time.time", lambda: now)
    response = httpx.Response(429, headers={"Retry-After": "Tuesday, 01-Jan-75 00:00:20 GMT"})
    assert _parse_retry_after(response) == 20
