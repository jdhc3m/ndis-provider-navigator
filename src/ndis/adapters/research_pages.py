"""The research page store: a provider's stored ``ok`` pages plus live fetching through the
existing polite fetcher, for the research graph.

``stored_pages`` reads the ``ok`` rows of ``page_meta`` joined to their text files (the same
source the extraction pipeline uses), so a provider with a cached crawl needs no fetch.
``fetch_page`` runs one URL through the polite fetcher, extracts and stores it, and returns
both the stored page and the raw HTML (the graph chooses same-site links from it). A
transient network failure raises ``TransientFetchError`` so the graph's RetryPolicy retries;
a terminal failure is recorded and reported as no page.
"""

from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from ndis.adapters.sqlite_repository import FilePageStore, PageMetaRow
from ndis.application.pages import PageFetcher, TextExtractor
from ndis.application.research import FetchedPage, TransientFetchError
from ndis.domain.extraction import StoredPage
from ndis.domain.pages import (
    FetchStatus,
    PageMeta,
    PageSource,
    is_transient,
    normalise_text,
    text_hash,
    text_path,
)


def _utc_now() -> datetime:
    return datetime.now(UTC)


class FileResearchPageStore:
    """``ResearchPageStore`` over ``page_meta``/the private pages directory and the fetcher."""

    def __init__(
        self,
        engine: Engine,
        pages_dir: Path,
        fetcher: PageFetcher,
        extractor: TextExtractor,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        self._engine = engine
        self._pages_dir = pages_dir
        self._fetcher = fetcher
        self._extractor = extractor
        self._clock = clock
        self._store = FilePageStore(engine, pages_dir)

    def stored_pages(self, provider_key: str) -> tuple[StoredPage, ...]:
        pages: list[StoredPage] = []
        with Session(self._engine) as session:
            rows = session.execute(
                select(PageMetaRow.url, PageMetaRow.title, PageMetaRow.text_path)
                .where(
                    PageMetaRow.provider_key == provider_key,
                    PageMetaRow.status == FetchStatus.OK.value,
                )
                .order_by(PageMetaRow.url)
            )
            for url, title, text_path_value in rows:
                pages.append(
                    StoredPage(
                        provider_key=provider_key,
                        url=url,
                        title=title,
                        text=self._read(text_path_value),
                    )
                )
        return tuple(pages)

    def fetch_page(self, provider_key: str, url: str) -> FetchedPage | None:
        result = self._fetcher.fetch(url)
        fetched_at = self._clock()
        if result.status is FetchStatus.OK and result.body is not None:
            extracted = self._extractor.extract(result.body, url)
            text = normalise_text(extracted.text)
            status = FetchStatus.OK if text else FetchStatus.EMPTY
            self._store.save(
                PageMeta(
                    url=url,
                    provider_key=provider_key,
                    fetched_at=fetched_at,
                    status=status,
                    source=PageSource.LIVE,
                    text_hash=text_hash(text) if text else None,
                    text_path=text_path(url) if text else None,
                    title=extracted.title,
                ),
                text or None,
            )
            if status is FetchStatus.OK:
                return FetchedPage(
                    page=StoredPage(provider_key, url, extracted.title, text),
                    html=result.body.decode("utf-8", errors="replace"),
                )
            return None
        if is_transient(result.status, result.http_status):
            raise TransientFetchError(f"{url} failed transiently: {result.status.value}")
        self._store.save(
            PageMeta(url, provider_key, fetched_at, result.status, PageSource.LIVE), None
        )
        return None

    def _read(self, text_path_value: str | None) -> str:
        if not text_path_value:
            return ""
        file = self._pages_dir / text_path_value
        if not file.is_file():
            return ""
        try:
            return file.read_text(encoding="utf-8")
        except OSError:
            return ""
