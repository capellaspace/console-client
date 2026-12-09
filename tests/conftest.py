import re
import tempfile
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock

import httpx2
import pytest
from pytest_httpx2 import HTTPXMock

from capella_console_client import CapellaConsoleClient, client
from capella_console_client import client as capella_client_module
from capella_console_client import search as search_modules
from capella_console_client.config import CONSOLE_API_URL

from .test_data import (
    create_mock_asset_hrefs,
    get_canned_search_results_multi_page_page1,
    get_canned_search_results_multi_page_page2,
    get_canned_search_results_single_page,
    get_mock_responses,
    post_mock_responses,
)

MOCK_ASSET_HREF = create_mock_asset_hrefs()["HH"]["href"]


def _search_too_large_error(maximum_limit):
    return {
        "error": {
            "code": "SEARCH_RESPONSE_TOO_LARGE",
            "detail": {"maximumLimit": maximum_limit, "restartFromPage": 1},
        }
    }


def pytest_collection_modifyitems(session, config, items):
    """Preserve the suite-wide optional-response behavior for HTTP mocks."""
    for item in items:
        item.add_marker(pytest.mark.httpx2_mock(assert_all_responses_were_requested=False))


@pytest.fixture
def disable_validate_uuid(monkeypatch):
    monkeypatch.setattr(capella_client_module, "_validate_uuid", lambda x: None)
    monkeypatch.setattr(capella_client_module, "_validate_uuids", lambda x: None)
    monkeypatch.setattr(search_modules, "_validate_uuids", lambda x: None)


@pytest.fixture
def auth_httpx2_mock(httpx2_mock: HTTPXMock):
    httpx2_mock.add_response(
        url=f"{CONSOLE_API_URL}/user",
        json=get_mock_responses("/user"),
        is_reusable=True,
    )
    yield httpx2_mock


@pytest.fixture
def temp_download_file():
    """
    Create a temporary file for download tests with automatic cleanup.

    Returns a factory function that creates a temp file with optional initial content.
    """

    def _create_temp_file(initial_content: str | bytes | None = None):
        """
        Create a temporary file with optional initial content.

        Args:
            initial_content: Optional content to write to the file (str or bytes)

        Returns:
            Path object for the temporary file (auto-cleaned up after test)
        """
        file_path = Path(tempfile.NamedTemporaryFile(delete=False).name)

        if initial_content is not None:
            if isinstance(initial_content, str):
                file_path.write_text(initial_content)
            else:
                file_path.write_bytes(initial_content)

        return file_path

    files_created = []

    # Create factory that tracks files
    def factory(initial_content: str | bytes | None = None):
        file_path = _create_temp_file(initial_content)
        files_created.append(file_path)
        return file_path

    yield factory

    # Cleanup all created files
    for file_path in files_created:
        if file_path.exists():
            file_path.unlink()


@pytest.fixture
def test_client(auth_httpx2_mock):
    client = CapellaConsoleClient(api_key="MOCK_API_KEY")
    yield client


@pytest.fixture
def verbose_test_client(auth_httpx2_mock):
    client = CapellaConsoleClient(api_key="MOCK_API_KEY", verbose=True)
    yield client


@pytest.fixture
def search_client(test_client, monkeypatch):
    monkeypatch.setattr(client.StacSearch, "fetch_all", MagicMock())
    yield test_client


@pytest.fixture
def review_client_insufficient_funds(test_client, auth_httpx2_mock):
    auth_httpx2_mock.add_response(
        url=f"{CONSOLE_API_URL}/orders?customerId=MOCK_ID",
        json=get_mock_responses("/orders"),
    )
    auth_httpx2_mock.add_response(
        url=f"{CONSOLE_API_URL}/orders/review",
        json=get_mock_responses("/orders/review_insufficient_funds"),
    )
    yield test_client


@pytest.fixture
def order_client(test_client, auth_httpx2_mock):
    auth_httpx2_mock.add_response(
        url=f"{CONSOLE_API_URL}/orders?customerId=MOCK_ID",
        json=get_mock_responses("/orders"),
    )
    auth_httpx2_mock.add_response(
        url=f"{CONSOLE_API_URL}/orders",
        method="POST",
        json=post_mock_responses("/submitOrder"),
    )
    auth_httpx2_mock.add_response(
        url=f"{CONSOLE_API_URL}/orders/review",
        json=get_mock_responses("/orders/review_success"),
    )

    yield test_client


@pytest.fixture
def order_client_unsuccessful(test_client, auth_httpx2_mock):
    auth_httpx2_mock.add_response(
        url=f"{CONSOLE_API_URL}/orders?customerId=MOCK_ID",
        json=get_mock_responses("/orders"),
    )
    auth_httpx2_mock.add_response(
        url=f"{CONSOLE_API_URL}/orders/review",
        json=get_mock_responses("/orders/review_success"),
    )
    auth_httpx2_mock.add_response(
        url=f"{CONSOLE_API_URL}/orders",
        method="POST",
        json=post_mock_responses("/orders_rejected"),
    )
    yield test_client


@pytest.fixture
def non_expired_order_mock(test_client, auth_httpx2_mock):
    orders = get_mock_responses("/orders")
    non_expired_order = deepcopy(orders[0])
    non_expired_order["expirationDate"] = (datetime.now(UTC) + timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    orders.append(non_expired_order)
    auth_httpx2_mock.add_response(url=f"{CONSOLE_API_URL}/orders?customerId=MOCK_ID", json=orders)

    yield test_client, non_expired_order


@pytest.fixture
def authed_tasking_request_mock(auth_httpx2_mock):
    MOCK_IDENTIFIER_LIST = (
        "/task/abc",
        "/task/def",
        "/tasks/search?page=1&limit=250",
        "/tasks/paged?page=1&limit=100&organizationId=MOCK_ORG_ID",
        "/repeat-requests/search?page=1&limit=250",
        "/repeat-requests/paged?page=1&limit=250&organizationId=MOCK_ORG_ID",
    )
    for mock_id in MOCK_IDENTIFIER_LIST:
        endpoint_qs = mock_id.split("#")[0]
        auth_httpx2_mock.add_response(
            url=f"{CONSOLE_API_URL}{endpoint_qs}",
            json=get_mock_responses(mock_id),
        )

    auth_httpx2_mock.add_response(url=f"{CONSOLE_API_URL}/task", method="POST", json=post_mock_responses("/task"))
    yield auth_httpx2_mock


TR_UPDATE_ERR = {
    "message": "Cannot update tasking request in current state",
    "code": "UNABLE_TO_UPDATE_TASKING_REQUEST",
}


@pytest.fixture
def task_update_mock(authed_tasking_request_mock):
    authed_tasking_request_mock.add_response(
        url=re.compile(rf"{CONSOLE_API_URL}/task/[0-9a-f\-]{{36}}$"),
        method="PATCH",
        json=get_mock_responses("/task/abc"),
        is_reusable=True,
    )
    yield authed_tasking_request_mock


@pytest.fixture
def task_update_error_mock(authed_tasking_request_mock):
    authed_tasking_request_mock.add_response(
        url=re.compile(rf"{CONSOLE_API_URL}/task/[0-9a-f\-]{{36}}$"),
        method="PATCH",
        status_code=400,
        json={"error": TR_UPDATE_ERR},
        is_reusable=True,
    )
    yield authed_tasking_request_mock


@pytest.fixture
def task_update_partial_mock(authed_tasking_request_mock):
    authed_tasking_request_mock.add_response(
        url=re.compile(rf"{CONSOLE_API_URL}/task/[a\-]{{36}}$"),
        method="PATCH",
        json=get_mock_responses("/task/abc"),
    )
    authed_tasking_request_mock.add_response(
        url=re.compile(rf"{CONSOLE_API_URL}/task/[b\-]{{36}}$"),
        method="PATCH",
        status_code=400,
        json={"error": TR_UPDATE_ERR},
    )
    yield authed_tasking_request_mock


@pytest.fixture
def authed_repeat_request_mock(auth_httpx2_mock):
    auth_httpx2_mock.add_response(
        url=f"{CONSOLE_API_URL}/repeat-requests",
        method="POST",
        json=post_mock_responses("/repeat-requests"),
    )

    yield auth_httpx2_mock


RR_UPDATE_ERR = {
    "message": "Cannot update repeat request in current state",
    "code": "UNABLE_TO_UPDATE_REPEAT_REQUEST",
}


@pytest.fixture
def rr_update_mock(authed_repeat_request_mock):
    authed_repeat_request_mock.add_response(
        url=re.compile(rf"{CONSOLE_API_URL}/repeat-requests/[0-9a-f\-]{{36}}$"),
        method="PATCH",
        json=post_mock_responses("/repeat-requests"),
        is_reusable=True,
    )
    yield authed_repeat_request_mock


@pytest.fixture
def rr_update_error_mock(authed_repeat_request_mock):
    authed_repeat_request_mock.add_response(
        url=re.compile(rf"{CONSOLE_API_URL}/repeat-requests/[0-9a-f\-]{{36}}$"),
        method="PATCH",
        status_code=400,
        json={"error": RR_UPDATE_ERR},
    )
    yield authed_repeat_request_mock


@pytest.fixture
def rr_update_partial_mock(authed_repeat_request_mock):
    authed_repeat_request_mock.add_response(
        url=re.compile(rf"{CONSOLE_API_URL}/repeat-requests/[a\-]{{36}}$"),
        method="PATCH",
        json=post_mock_responses("/repeat-requests"),
    )
    authed_repeat_request_mock.add_response(
        url=re.compile(rf"{CONSOLE_API_URL}/repeat-requests/[b\-]{{36}}$"),
        method="PATCH",
        status_code=400,
        json={"error": RR_UPDATE_ERR},
    )
    yield authed_repeat_request_mock


@pytest.fixture
def download_client(test_client, auth_httpx2_mock):
    auth_httpx2_mock.add_response(
        text="MOCK_CONTENT",
        headers={"Content-Length": "12"},
        is_reusable=True,
    )
    yield test_client


@pytest.fixture
def big_download_client(test_client, auth_httpx2_mock):
    auth_httpx2_mock.add_response(
        text="MOCK_CONTENT",
        headers={"Content-Length": "12"},
        is_reusable=True,
    )
    yield test_client


@pytest.fixture
def verbose_download_client(verbose_test_client, auth_httpx2_mock):
    auth_httpx2_mock.add_response(
        text="MOCK_CONTENT",
        headers={"Content-Length": "12"},
        is_reusable=True,
    )
    yield verbose_test_client


@pytest.fixture
def verbose_download_multiple_client(verbose_test_client, auth_httpx2_mock):
    auth_httpx2_mock.add_response(
        url=f"{CONSOLE_API_URL}/catalog/search",
        json=get_canned_search_results_single_page(),
        is_reusable=True,
    )
    auth_httpx2_mock.add_response(
        url=f"{CONSOLE_API_URL}/orders/review",
        json=get_mock_responses("/orders/review_success"),
    )
    auth_httpx2_mock.add_response(
        url=f"{CONSOLE_API_URL}/orders",
        json=post_mock_responses("/submitOrder"),
    )
    auth_httpx2_mock.add_response(
        url=f"{CONSOLE_API_URL}/orders/1/download",
        json=get_mock_responses("/orders/1/download"),
    )
    auth_httpx2_mock.add_response(
        url=MOCK_ASSET_HREF,
        text="MOCK_CONTENT",
        headers={"Content-Length": "12"},
        is_reusable=True,
    )
    yield verbose_test_client


@pytest.fixture
def single_page_search_client(verbose_test_client, auth_httpx2_mock):
    auth_httpx2_mock.add_response(
        url=f"{CONSOLE_API_URL}/catalog/search",
        json=get_canned_search_results_single_page(),
        is_reusable=True,
    )
    yield verbose_test_client


@pytest.fixture
def search_client_no_match(verbose_test_client, auth_httpx2_mock):
    auth_httpx2_mock.add_response(
        url=f"{CONSOLE_API_URL}/catalog/search",
        json={
            "features": [],
            "numberMatched": 0,
        },
    )
    yield verbose_test_client


@pytest.fixture
def multi_page_search_client(verbose_test_client, auth_httpx2_mock):
    auth_httpx2_mock.add_response(
        url=f"{CONSOLE_API_URL}/catalog/search",
        json=get_canned_search_results_multi_page_page1(),
    )
    auth_httpx2_mock.add_response(
        url=f"{CONSOLE_API_URL}/catalog/search?page=2",
        json=get_canned_search_results_multi_page_page2(),
    )
    yield verbose_test_client


@pytest.fixture
def sync_retry_search_client(test_client, auth_httpx2_mock, monkeypatch):
    search_url = f"{CONSOLE_API_URL}/catalog/search"
    monkeypatch.setattr(search_modules, "CATALOG_MAX_PAGE_SIZE", 4)
    for page_size, maximum_limit in ((4, 2), (2, 1)):
        auth_httpx2_mock.add_response(
            url=search_url,
            method="POST",
            match_json={"limit": page_size},
            status_code=422,
            json=_search_too_large_error(maximum_limit),
        )
    auth_httpx2_mock.add_response(
        url=search_url,
        method="POST",
        match_json={"limit": 1},
        json={"features": [{"id": "retry"}], "numberMatched": 1},
    )
    yield test_client


@pytest.fixture
def partial_retry_search_client(test_client, auth_httpx2_mock, monkeypatch):
    search_url = f"{CONSOLE_API_URL}/catalog/search"
    monkeypatch.setattr(search_modules, "CATALOG_MAX_PAGE_SIZE", 4)
    retry_features = [{"id": str(index), "attempt": "retry"} for index in range(5)]
    auth_httpx2_mock.add_response(
        url=search_url,
        method="POST",
        match_json={"limit": 4},
        json={
            "features": [{"id": str(index), "attempt": "initial"} for index in range(4)],
            "numberMatched": 5,
            "links": [{"rel": "next", "href": f"{search_url}?page=2"}],
        },
    )
    auth_httpx2_mock.add_response(
        url=f"{search_url}?page=2",
        method="POST",
        match_json={"limit": 4, "page": 2},
        status_code=422,
        json=_search_too_large_error(2),
    )
    for page, features in enumerate((retry_features[:2], retry_features[2:4], retry_features[4:]), start=1):
        auth_httpx2_mock.add_response(
            url=search_url if page == 1 else f"{search_url}?page={page}",
            method="POST",
            match_json={"limit": 2, **({} if page == 1 else {"page": page})},
            json={
                "features": features,
                "numberMatched": 5,
                "links": [{"rel": "next", "href": f"{search_url}?page={page + 1}"}] if page < 3 else [],
            },
        )
    yield test_client


@pytest.fixture
def threaded_retry_search_client(test_client, auth_httpx2_mock, monkeypatch):
    search_url = f"{CONSOLE_API_URL}/catalog/search"
    monkeypatch.setattr(search_modules, "CATALOG_MAX_PAGE_SIZE", 4)
    retry_features = [{"id": str(index), "attempt": "retry"} for index in range(5)]
    for _ in range(2):
        auth_httpx2_mock.add_response(
            url=search_url,
            method="POST",
            match_json={"limit": 1},
            json={"features": [], "numberMatched": 5},
        )
    auth_httpx2_mock.add_response(
        url=search_url,
        method="POST",
        match_json={"limit": 4, "page": 1},
        json={
            "features": [{"id": str(index), "attempt": "initial"} for index in range(4)],
            "numberMatched": 5,
        },
    )
    auth_httpx2_mock.add_response(
        url=search_url,
        method="POST",
        match_json={"limit": 4, "page": 2},
        status_code=422,
        json=_search_too_large_error(2),
    )
    for page, features in enumerate((retry_features[:2], retry_features[2:4], retry_features[4:]), start=1):
        auth_httpx2_mock.add_response(
            url=search_url,
            method="POST",
            match_json={"limit": 2, "page": page},
            json={"features": features, "numberMatched": 5},
        )
    yield test_client


@pytest.fixture
def s3path_mock(monkeypatch):
    call_tracker = {"calls": []}

    class MockS3Path:
        def __init__(self, path="s3://mock-bucket/mock-path"):
            self._path = path

        def __truediv__(self, other):
            call_tracker["calls"].append(("truediv", other))
            return MockS3Path(f"{self._path}/{other}")

        def __itruediv__(self, other):
            call_tracker["calls"].append(("itruediv", other))
            self._path = f"{self._path}/{other}"
            return self

        def __str__(self):
            return self._path

        def exists(self):
            return True

        def is_file(self):
            return True

        def is_dir(self):
            # Mock S3 paths are treated as directories if they don't have a file extension
            # or are the root mock path
            return self._path == "s3://mock-bucket/mock-path" or "." not in self._path.split("/")[-1]

        def relative_to(self, other):
            return self

        def mkdir(self, **kwargs):
            pass

    mock_instance = MockS3Path()

    # add assert_called method to __truediv__ for test compatibility
    class TruedivProxy:
        def assert_called(self):
            if not call_tracker["calls"]:
                raise AssertionError("Expected '__truediv__' to have been called")

    # replace __truediv__ on the instance with a proxy that has assert_called
    proxy = TruedivProxy()
    original_truediv = mock_instance.__truediv__

    # create a callable that wraps it
    def truediv_wrapper(other):
        return original_truediv(other)

    truediv_wrapper.assert_called = proxy.assert_called
    mock_instance.__truediv__ = truediv_wrapper

    monkeypatch.setattr("capella_console_client.s3.S3Path", MockS3Path)
    monkeypatch.setattr("tests.test_download.S3Path", MockS3Path)
    monkeypatch.setattr("capella_console_client.assets.S3Path", MockS3Path)

    yield mock_instance


def patch_task_status_matcher(request: httpx2.Request) -> bool:
    return request.method.upper() == "PATCH" and re.match(r"/task/[0-9a-f-]{36}/status$", str(request.url.path))


@pytest.fixture
def task_cancel_success_mock(authed_tasking_request_mock):
    for prefix in ("task", "repeat-requests"):
        authed_tasking_request_mock.add_response(
            url=re.compile(rf".*/{prefix}/[0-9a-f-]{{36}}/status$"),
            method="PATCH",
            json={"status": "canceled"},
            is_reusable=True,
        )
    yield authed_tasking_request_mock


CANCEL_ERR = {
    "message": "This transaction has been finalized with a status of 'customer-cancelled'. It cannot be further modified.",
    "code": "UNABLE_TO_UPDATE_FINALIZED_TRANSACTION",
}


@pytest.fixture
def task_cancel_error_mock(authed_tasking_request_mock):
    for prefix in ("task", "repeat-requests"):
        authed_tasking_request_mock.add_response(
            url=re.compile(rf".*/{prefix}/[0-9a-f-]{{36}}/status$"),
            method="PATCH",
            status_code=400,
            json={"error": CANCEL_ERR},
        )
    yield authed_tasking_request_mock


@pytest.fixture
def task_cancel_partial_success_mock(authed_tasking_request_mock):
    for prefix in ("task", "repeat-requests"):
        authed_tasking_request_mock.add_response(
            url=re.compile(rf".*/{prefix}/[a-]{{36}}/status$"),
            method="PATCH",
            status_code=200,
            json={"status": "canceled"},
        )

        authed_tasking_request_mock.add_response(
            url=re.compile(rf".*/{prefix}/[b-]{{36}}/status$"),
            method="PATCH",
            status_code=400,
            json={"error": CANCEL_ERR},
        )

    yield authed_tasking_request_mock
