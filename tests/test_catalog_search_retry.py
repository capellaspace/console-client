from unittest.mock import MagicMock, call

import pytest

from capella_console_client.catalog_search_retry import run_catalog_search_with_retry
from capella_console_client.exceptions import CapellaConsoleClientError, SearchResponseTooLargeError


def response_too_large(detail) -> SearchResponseTooLargeError:
    return SearchResponseTooLargeError(
        message="Search response too large",
        code="SEARCH_RESPONSE_TOO_LARGE",
        data={"detail": detail},
    )


def test_restarts_with_reduced_page_size():
    fetch = MagicMock(
        side_effect=[
            response_too_large({"maximumLimit": 500, "restartFromPage": 1}),
            response_too_large({"maximumLimit": 250, "restartFromPage": 1}),
            "result",
        ]
    )

    result = run_catalog_search_with_retry(fetch, page_size=850)

    assert result == "result"
    assert fetch.call_args_list == [
        call(page_size=850),
        call(page_size=500),
        call(page_size=250),
    ]


def test_reraises_final_error_after_two_retries():
    errors = [
        response_too_large({"maximumLimit": 500, "restartFromPage": 1}),
        response_too_large({"maximumLimit": 250, "restartFromPage": 1}),
        response_too_large({"maximumLimit": 125, "restartFromPage": 1}),
    ]
    fetch = MagicMock(side_effect=errors)

    with pytest.raises(SearchResponseTooLargeError) as excinfo:
        run_catalog_search_with_retry(fetch, page_size=850)

    assert excinfo.value is errors[-1]
    assert fetch.call_args_list == [
        call(page_size=850),
        call(page_size=500),
        call(page_size=250),
    ]


@pytest.mark.parametrize(
    "error",
    [
        response_too_large(None),
        response_too_large({"maximumLimit": 500, "restartFromPage": 2}),
        response_too_large({"maximumLimit": "500", "restartFromPage": 1}),
        response_too_large({"maximumLimit": 0, "restartFromPage": 1}),
        response_too_large({"maximumLimit": 850, "restartFromPage": 1}),
        CapellaConsoleClientError(message="Unrelated error"),
    ],
)
def test_does_not_retry_invalid_or_unrelated_error(error):
    fetch = MagicMock(side_effect=error)

    with pytest.raises(type(error)) as excinfo:
        run_catalog_search_with_retry(fetch, page_size=850)

    assert excinfo.value is error
    fetch.assert_called_once_with(page_size=850)
