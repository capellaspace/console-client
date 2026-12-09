from collections.abc import Callable
from typing import TypeVar

from capella_console_client.exceptions import SearchResponseTooLargeError
from capella_console_client.logconf import logger

SearchResultT = TypeVar("SearchResultT")
MAX_RETRIES = 2


def run_catalog_search_with_retry(fetch: Callable[..., SearchResultT], page_size: int) -> SearchResultT:
    for retry_count in range(MAX_RETRIES + 1):
        try:
            return fetch(page_size=page_size)
        except SearchResponseTooLargeError as error:
            if retry_count == MAX_RETRIES:
                raise

            next_page_size = _get_next_page_size(error, page_size)
            if next_page_size is None:
                raise

            logger.info(
                f"Catalog search response too large; restarting from page 1 with reduced page size {next_page_size}"
            )
            page_size = next_page_size

    raise RuntimeError(f"Catalog search retries ({MAX_RETRIES}) were exhausted unexpectedly")  # pragma: no cover


def _get_next_page_size(error: SearchResponseTooLargeError, current_page_size: int) -> int | None:
    maximum_limit = error.maximum_limit
    if error.restart_from_page != 1 or maximum_limit is None:
        return None
    if not 0 < maximum_limit < current_page_size:
        return None

    return maximum_limit
