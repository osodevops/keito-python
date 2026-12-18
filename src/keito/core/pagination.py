from __future__ import annotations

from collections.abc import Awaitable, Iterator
from typing import Any, Callable, Generic, Optional, TypeVar

from pydantic import BaseModel

from keito.core.request_options import RequestOptions

T = TypeVar("T", bound=BaseModel)


class SyncPageIterator(Generic[T]):
    """Lazily paginates through all pages, yielding individual items."""

    def __init__(
        self,
        *,
        fetch_page: Callable[..., dict[str, Any]],
        params: dict[str, Any],
        item_key: str,
        model_cls: type[T],
        request_options: Optional[RequestOptions] = None,
    ) -> None:
        self._fetch_page = fetch_page
        self._params = dict(params)
        self._item_key = item_key
        self._model_cls = model_cls
        self._request_options = request_options
        self._current_page = 0
        self._total_pages: Optional[int] = None
        self._buffer: list[T] = []
        self._buffer_index = 0
        self._exhausted = False

        # Pagination metadata (set after first page fetch)
        self.total_entries: Optional[int] = None
        self.total_pages: Optional[int] = None
        self.per_page: Optional[int] = None
        self.page: Optional[int] = None
        self.items: list[T] = []

    def _fetch_next_page(self) -> bool:
        if self._exhausted:
            return False

        if self._total_pages is not None and self._current_page >= self._total_pages:
            self._exhausted = True
            return False

        next_page = self._params.get("page", 1) if self.page is None else self._current_page + 1
        data = self._fetch_page(
            params={**self._params, "page": next_page}, request_options=self._request_options
        )
        page_items = [self._model_cls.model_validate(item) for item in data.get(self._item_key, [])]

        # A failed fetch or invalid item must leave the same page available for retry.
        if self.page is None:
            self.items = page_items
        self._current_page = next_page
        self._total_pages = data.get("total_pages", 1)
        self.total_entries = data.get("total_entries")
        self.total_pages = self._total_pages
        self.per_page = data.get("per_page")
        self.page = next_page
        self._buffer = page_items
        self._buffer_index = 0

        if not page_items:
            self._exhausted = True
            return False

        if self._current_page >= self._total_pages:
            self._exhausted = True

        return True

    def __iter__(self) -> Iterator[T]:
        return self

    def __next__(self) -> T:
        while self._buffer_index >= len(self._buffer):
            if not self._fetch_next_page():
                raise StopIteration
        item = self._buffer[self._buffer_index]
        self._buffer_index += 1
        return item


class AsyncPageIterator(Generic[T]):
    """Async variant — lazily paginates through all pages, yielding individual items."""

    def __init__(
        self,
        *,
        fetch_page: Callable[..., Awaitable[dict[str, Any]]],
        params: dict[str, Any],
        item_key: str,
        model_cls: type[T],
        request_options: Optional[RequestOptions] = None,
    ) -> None:
        self._fetch_page = fetch_page
        self._params = dict(params)
        self._item_key = item_key
        self._model_cls = model_cls
        self._request_options = request_options
        self._current_page = 0
        self._total_pages: Optional[int] = None
        self._buffer: list[T] = []
        self._buffer_index = 0
        self._exhausted = False

        self.total_entries: Optional[int] = None
        self.total_pages: Optional[int] = None
        self.per_page: Optional[int] = None
        self.page: Optional[int] = None
        self.items: list[T] = []

    async def _fetch_next_page(self) -> bool:
        if self._exhausted:
            return False

        if self._total_pages is not None and self._current_page >= self._total_pages:
            self._exhausted = True
            return False

        next_page = self._params.get("page", 1) if self.page is None else self._current_page + 1
        data = await self._fetch_page(
            params={**self._params, "page": next_page}, request_options=self._request_options
        )
        page_items = [self._model_cls.model_validate(item) for item in data.get(self._item_key, [])]

        # A failed fetch or invalid item must leave the same page available for retry.
        if self.page is None:
            self.items = page_items
        self._current_page = next_page
        self._total_pages = data.get("total_pages", 1)
        self.total_entries = data.get("total_entries")
        self.total_pages = self._total_pages
        self.per_page = data.get("per_page")
        self.page = next_page
        self._buffer = page_items
        self._buffer_index = 0

        if not page_items:
            self._exhausted = True
            return False

        if self._current_page >= self._total_pages:
            self._exhausted = True

        return True

    def __aiter__(self) -> AsyncPageIterator[T]:
        return self

    async def __anext__(self) -> T:
        while self._buffer_index >= len(self._buffer):
            if not await self._fetch_next_page():
                raise StopAsyncIteration
        item = self._buffer[self._buffer_index]
        self._buffer_index += 1
        return item
