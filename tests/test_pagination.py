import pytest
from pydantic import ValidationError
from pytest_httpx import HTTPXMock

from keito import AsyncKeito, Keito, KeitoServerError

_BASE = "https://app.keito.ai/api/v2/time_entries"

_ENTRY_TEMPLATE = {
    "user_id": "user_1",
    "project_id": "proj_1",
    "task_id": "task_1",
    "user": {"id": "user_1", "name": "User"},
    "project": {"id": "proj_1", "name": "Project"},
    "task": {"id": "task_1", "name": "Task"},
    "spent_date": "2026-03-05",
    "hours": 1.0,
    "is_running": False,
    "is_locked": False,
    "is_closed": False,
    "is_billed": False,
    "billable": True,
    "budgeted": False,
    "source": "api",
    "created_at": "2026-03-05T10:00:00Z",
    "updated_at": "2026-03-05T10:00:00Z",
}


def _make_entry(id: str) -> dict:
    return {**_ENTRY_TEMPLATE, "id": id}


def test_sync_pagination_multiple_pages(httpx_mock: HTTPXMock, client: Keito):
    httpx_mock.add_response(
        json={
            "time_entries": [_make_entry("e1"), _make_entry("e2")],
            "per_page": 2,
            "total_pages": 3,
            "total_entries": 5,
            "page": 1,
        },
    )
    httpx_mock.add_response(
        json={
            "time_entries": [_make_entry("e3"), _make_entry("e4")],
            "per_page": 2,
            "total_pages": 3,
            "total_entries": 5,
            "page": 2,
        },
    )
    httpx_mock.add_response(
        json={
            "time_entries": [_make_entry("e5")],
            "per_page": 2,
            "total_pages": 3,
            "total_entries": 5,
            "page": 3,
        },
    )

    entries = list(client.time_entries.list(per_page=2))
    assert len(entries) == 5
    assert [e.id for e in entries] == ["e1", "e2", "e3", "e4", "e5"]


def test_sync_pagination_empty_result(httpx_mock: HTTPXMock, client: Keito):
    httpx_mock.add_response(
        json={
            "time_entries": [],
            "per_page": 100,
            "total_pages": 0,
            "total_entries": 0,
            "page": 1,
        },
    )

    entries = list(client.time_entries.list())
    assert entries == []


def test_sync_pagination_metadata(httpx_mock: HTTPXMock, client: Keito):
    httpx_mock.add_response(
        json={
            "time_entries": [_make_entry("e1")],
            "per_page": 50,
            "total_pages": 1,
            "total_entries": 1,
            "page": 1,
        },
    )

    iterator = client.time_entries.list(per_page=50)
    # Consume first item to trigger page fetch
    first = next(iterator)
    assert first.id == "e1"
    assert iterator.total_entries == 1
    assert iterator.total_pages == 1
    assert iterator.per_page == 50


@pytest.mark.asyncio
async def test_async_pagination(httpx_mock: HTTPXMock):
    client = AsyncKeito(api_key="kto_test", account_id="acc_test")

    httpx_mock.add_response(
        json={
            "time_entries": [_make_entry("e1")],
            "per_page": 1,
            "total_pages": 2,
            "total_entries": 2,
            "page": 1,
        },
    )
    httpx_mock.add_response(
        json={
            "time_entries": [_make_entry("e2")],
            "per_page": 1,
            "total_pages": 2,
            "total_entries": 2,
            "page": 2,
        },
    )

    entries = []
    async for entry in client.time_entries.list(per_page=1):
        entries.append(entry)

    assert len(entries) == 2
    assert entries[0].id == "e1"
    assert entries[1].id == "e2"

    await client.close()


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("failed_page", [1, 2, 3])
@pytest.mark.parametrize("failure", ["server", "validation"])
async def test_resume_after_failed_page(httpx_mock: HTTPXMock, asynchronous, failed_page, failure):
    for page in range(1, 4):
        if page == failed_page:
            if failure == "server":
                httpx_mock.add_response(status_code=503, headers={"Retry-After": "1"})
            else:
                httpx_mock.add_response(json={"time_entries": [_make_entry("partial"), {}], "total_pages": 1})
        httpx_mock.add_response(
            json={"time_entries": [_make_entry(str(page))], "total_pages": 3, "per_page": 1, "total_entries": 3}
        )

    options = {"api_key": "test", "account_id": "account", "max_retries": 0}
    client = AsyncKeito(**options) if asynchronous else Keito(**options)
    iterator = client.time_entries.list(per_page=1)

    async def advance():
        return await iterator.__anext__() if asynchronous else next(iterator)

    try:
        seen = [(await advance()).id for _ in range(failed_page - 1)]
        with pytest.raises(KeitoServerError if failure == "server" else ValidationError):
            await advance()
        assert iterator.page == (failed_page - 1 or None)
        assert iterator.total_pages == (3 if failed_page > 1 else None)
        assert [item.id for item in iterator.items] == (["1"] if failed_page > 1 else [])
        remaining = [item.id async for item in iterator] if asynchronous else [item.id for item in iterator]
        assert seen + remaining == ["1", "2", "3"]
        expected = [1, 2, 3]
        expected.insert(failed_page, failed_page)
        assert [int(req.url.params["page"]) for req in httpx_mock.get_requests()] == expected
    finally:
        if asynchronous:
            await client.close()
        else:
            client.close()


@pytest.mark.parametrize("asynchronous", [False, True])
async def test_resume_expenses_from_requested_page(httpx_mock, asynchronous):
    options = {"api_key": "test", "account_id": "account", "max_retries": 0}
    httpx_mock.add_response(status_code=502)
    httpx_mock.add_response(json={"expenses": [], "total_pages": 2, "page": 2})
    if asynchronous:
        async with AsyncKeito(**options) as client:
            iterator = client.expenses.list(page=2, project_id="p")
            with pytest.raises(KeitoServerError):
                await iterator.__anext__()
            assert [item async for item in iterator] == []
    else:
        with Keito(**options) as client:
            iterator = client.expenses.list(page=2, project_id="p")
            with pytest.raises(KeitoServerError):
                next(iterator)
            assert list(iterator) == []
    assert [dict(req.url.params) for req in httpx_mock.get_requests()] == [{"page": "2", "project_id": "p"}] * 2
    assert iterator.page == 2
