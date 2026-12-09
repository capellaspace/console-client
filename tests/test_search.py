#!/usr/bin/env python

import json

import pytest

from capella_console_client.config import CONSOLE_API_URL
from capella_console_client.search import StacSearch
from capella_console_client.validate import _validate_uuid

from .test_data import (
    get_canned_search_results_multi_page_page1,
    get_canned_search_results_multi_page_page2,
    get_canned_search_results_single_page,
    get_search_test_cases,
)


@pytest.mark.parametrize("search_args,expected", get_search_test_cases())
def test_search_payload(search_args, expected, search_client):
    search = StacSearch(search_client._sesh, **search_args)
    assert search.payload == expected


def test_validate_uuid_raises():
    with pytest.raises(ValueError):
        _validate_uuid("123")


def test_paginated_search_single_page(single_page_search_client):
    search = StacSearch(single_page_search_client._sesh, limit=1)
    results = search.fetch_all()
    assert len(results) == 1
    assert results[0] == get_canned_search_results_single_page()["features"][0]


def test_paginated_search_limits(multi_page_search_client):
    search = StacSearch(multi_page_search_client._sesh, limit=6)
    results = search.fetch_all()
    assert len(results) == len(get_canned_search_results_multi_page_page1()["features"]) + len(
        get_canned_search_results_multi_page_page2()["features"]
    )


def test_search_result_to_feature_collection(multi_page_search_client):
    search = StacSearch(multi_page_search_client._sesh)
    results = search.fetch_all()
    feature_collection = results.to_feature_collection()
    assert feature_collection["type"] == "FeatureCollection"

    page_ret = [
        *get_canned_search_results_multi_page_page1()["features"],
        *get_canned_search_results_multi_page_page2()["features"],
    ]
    assert feature_collection["features"] == page_ret


def test_search_result_repr(multi_page_search_client):
    search = StacSearch(multi_page_search_client._sesh)
    results = search.fetch_all()
    assert repr(results)


def test_paginated_search_multi_page(single_page_search_client):
    search = StacSearch(single_page_search_client._sesh, limit=1)
    results = search.fetch_all()
    assert len(results) == 1
    assert results[0] == get_canned_search_results_single_page()["features"][0]


def test_threaded_paginated_search_multi_page(single_page_search_client):
    search = StacSearch(single_page_search_client._sesh, limit=1, threaded=True)
    results = search.fetch_all()
    assert len(results) == 1
    assert results[0] == get_canned_search_results_single_page()["features"][0]


def test_threaded_search_no_match(search_client_no_match):
    search = StacSearch(search_client_no_match._sesh, limit=1, threaded=True)
    results = search.fetch_all()
    assert len(results) == 0


def test_catalog_search_uses_850_item_pages(verbose_test_client, auth_httpx2_mock):
    auth_httpx2_mock.add_response(
        url=f"{CONSOLE_API_URL}/catalog/search",
        json={"features": [], "numberMatched": 851},
    )
    search = StacSearch(verbose_test_client._sesh, limit=851)

    search.fetch_all()

    request = auth_httpx2_mock.get_request(method="POST", url=f"{CONSOLE_API_URL}/catalog/search")
    assert json.loads(request.content)["limit"] == 850
    assert search.payload["limit"] == 851


def test_threaded_catalog_search_uses_850_item_pages(verbose_test_client, auth_httpx2_mock):
    auth_httpx2_mock.add_response(
        url=f"{CONSOLE_API_URL}/catalog/search",
        json={"features": [], "numberMatched": 10_000},
        is_reusable=True,
    )

    StacSearch(verbose_test_client._sesh, limit=10_000, threaded=True).fetch_all()

    requests = auth_httpx2_mock.get_requests(method="POST", url=f"{CONSOLE_API_URL}/catalog/search")
    # The first request fetches one item to determine the total match count.
    page_payloads = sorted(
        [json.loads(request.content) for request in requests[1:]],
        key=lambda payload: payload["page"],
    )
    assert len(page_payloads) == 12
    assert all(payload["limit"] == 850 for payload in page_payloads[:-1])
    assert page_payloads[-1] == {"limit": 650, "page": 15}


def test_sync_catalog_search_restarts_from_page_one_with_reduced_limits(sync_retry_search_client, auth_httpx2_mock):
    search_url = f"{CONSOLE_API_URL}/catalog/search"
    results = StacSearch(sync_retry_search_client._sesh, limit=5).fetch_all()

    assert len(results) == 1
    requests = auth_httpx2_mock.get_requests(method="POST", url=search_url)
    assert [json.loads(request.content) for request in requests] == [{"limit": 4}, {"limit": 2}, {"limit": 1}]


def test_sync_catalog_search_discards_partial_results_before_retry(partial_retry_search_client, auth_httpx2_mock):
    results = StacSearch(partial_retry_search_client._sesh, limit=5).fetch_all()

    requests = auth_httpx2_mock.get_requests(method="POST")
    payloads = [json.loads(request.content) for request in requests]
    assert [(payload["limit"], payload.get("page", 1)) for payload in payloads] == [
        (4, 1),
        (4, 2),
        (2, 1),
        (2, 2),
        (2, 3),
    ]
    assert results.stac_ids == [str(index) for index in range(5)]
    assert all(feature["attempt"] == "retry" for feature in results)


def test_threaded_catalog_search_rebuilds_all_pages_before_retry(threaded_retry_search_client, auth_httpx2_mock):
    search_url = f"{CONSOLE_API_URL}/catalog/search"
    results = StacSearch(threaded_retry_search_client._sesh, limit=5, threaded=True).fetch_all()

    requests = auth_httpx2_mock.get_requests(method="POST", url=search_url)
    payloads = [json.loads(request.content) for request in requests]
    preflight_payloads = [payload for payload in payloads if "page" not in payload]
    page_payloads = sorted((payload["limit"], payload["page"]) for payload in payloads if "page" in payload)
    assert preflight_payloads == [{"limit": 1}, {"limit": 1}]
    assert page_payloads == [
        (2, 1),
        (2, 2),
        (2, 3),
        (4, 1),
        (4, 2),
    ]
    assert results.stac_ids == [str(index) for index in range(5)]
    assert all(feature["attempt"] == "retry" for feature in results)
