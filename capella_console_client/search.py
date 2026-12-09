import json
from abc import ABCMeta, abstractmethod
from collections import defaultdict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from copy import deepcopy
from dataclasses import dataclass, field
from functools import partial, wraps
from itertools import repeat
from math import ceil
from typing import Any, ClassVar
from urllib.parse import urlparse

from rich.progress import BarColumn, Progress, SpinnerColumn, TaskProgressColumn, TextColumn

from capella_console_client.catalog_search_retry import run_catalog_search_with_retry
from capella_console_client.config import (
    CATALOG_DEFAULT_LIMIT,
    CATALOG_MAX_PAGE_SIZE,
    CATALOG_STAC_MAX_ITEM_RETURN,
    QUERY_OPERATORS,
    RR_FILTERS_BY_QUERY_FIELDS,
    RR_SUPPORTED_GROUPBY_FIELDS,
    STAC_ALL_SUPPORTED_SEARCH_FIELDS,
    STAC_ALL_SUPPORTED_SORTBY,
    STAC_PREFIXED_BY_QUERY_FIELDS,
    STAC_ROOT_LEVEL_GROUPBY_FIELDS,
    STAC_SUPPORTED_QUERY_FIELDS,
    STAC_SUPPORTED_ROOT_FIELDS,
    SUPPORTED_RR_SEARCH_QUERY_FIELDS,
    SUPPORTED_TASKING_REQUEST_SEARCH_QUERY_FIELDS,
    TR_FILTERS_BY_QUERY_FIELDS,
    TR_MAX_CONCURRENCY,
    TR_SEARCH_DEFAULT_PAGE_SIZE,
    TR_SUPPORTED_GROUPBY_FIELDS,
    UNKNOWN_GROUPBY_FIELD,
)
from capella_console_client.enumerations import (
    BaseEnum,
    CollectionTier,
    CollectionType,
    OwnershipOption,
    RepeatCollectionTier,
    TaskingRequestStatus,
)
from capella_console_client.logconf import logger
from capella_console_client.report import print_task_search_result
from capella_console_client.session import CapellaConsoleSession
from capella_console_client.validate import _compact_unique, _validate_uuids


class GroupbyResult(dict):
    def __init__(self, *args, **kwargs):
        self._field_name = kwargs.pop("_groupby_field_name")
        super().__init__(*args, **kwargs)

    def value_counts(self) -> dict[str, int]:
        return {k: len(v) for (k, v) in self.items()}

    def __repr__(self):
        return f"{self.__class__} by {self._field_name} ({len(self)} keys)"


class Groupby(metaclass=ABCMeta):
    ROOT_GROUPBY_FIELDS: ClassVar[set[str]] = NotImplemented
    PROPERTIES_GROUPBY_FIELDS: ClassVar[set[str]] = NotImplemented

    @property
    def supported_fields(self):
        return self.ROOT_GROUPBY_FIELDS | self.PROPERTIES_GROUPBY_FIELDS

    def groupby(self, search_result: "SearchResult", field: str) -> GroupbyResult:
        """
        group matched features by provided field name

        * items not containing the respective field will returned as part of 'unknown' key
        * non-hashable fields (lists, sets) are '-'.joined (e.g. polarizations = ["HH", "HV"] -> "HH-HV")
        """

        if field not in self.supported_fields:
            logger.warning(
                f"groupby(field='{field}') not supported - using '{UNKNOWN_GROUPBY_FIELD}' as value - supported: {', '.join(self.supported_fields)}"
            )

        search_result_by_field: defaultdict[str, SearchResult] = defaultdict(type(search_result))
        for feature in search_result:
            value = self._get_safe_field_value(field=field, item=feature)
            search_result_by_field[value].add_feature(feature)

        return GroupbyResult(search_result_by_field, _groupby_field_name=field)

    @abstractmethod
    def _get_safe_field_value(self, field: str, item: dict[str, Any]): ...


class SearchEntity(str, BaseEnum):
    STAC_ITEM = "STAC item"
    TASKING_REQUEST = "tasking request"
    REPEAT_REQUEST = "repeat request"


@dataclass
class SearchResult(metaclass=ABCMeta):
    entity: ClassVar[SearchEntity]
    request_body: dict[str, Any] = field(default_factory=dict)
    _pages: list[dict[str, Any]] = field(default_factory=list)
    _features: list[dict[str, Any]] = field(default_factory=list)

    grouper: ClassVar[Groupby] = NotImplemented

    def _truncate(self):
        len_features = len(self)
        requested_limit = self.request_body.get("limit")
        if requested_limit and len_features > requested_limit:
            self._features = self._features[:requested_limit]

    def log_summary(self, with_request_body: bool = False):
        if with_request_body:
            logger.info(f"request: {json.dumps(self.request_body)}")

        len_results = len(self)
        if not len_results:
            message = f"found no {self.entity.value}s matching your query"
        else:
            message = f"found {len_results} {self.entity.value}{self.multiple_suffix}"
        logger.info(message)

    @property
    def multiple_suffix(self):
        len_results = len(self)
        return "s" if len_results > 1 else ""

    # backwards compatibility
    def __getitem__(self, key):
        return self._features.__getitem__(key)

    def __iter__(self):
        return self._features.__iter__()

    def __len__(self):
        return len(self._features)

    def to_feature_collection(self):
        return {"type": "FeatureCollection", "features": self._features}

    @abstractmethod
    def add(self, page: dict[str, Any], keep_duplicates: bool = False) -> int: ...

    def add_feature(self, feature: dict[str, Any]) -> None:
        self._features.append(feature)

    def merge(self, other: "SearchResult", keep_duplicates: bool = False) -> "SearchResult":
        copy = deepcopy(self)
        for page in other._pages:
            copy.add(page=page, keep_duplicates=keep_duplicates)

        return copy

    def groupby(self, field: str) -> GroupbyResult:
        """
        group matched features by provided field name

        * items not containing the respective field will returned as part of 'unknown' key
        * non-hashable fields (lists, sets) are '-'.joined
        """
        return self.grouper.groupby(field=field, search_result=self)


class StacGroupby(Groupby):
    ROOT_GROUPBY_FIELDS: ClassVar[set[str]] = STAC_ROOT_LEVEL_GROUPBY_FIELDS
    PROPERTIES_GROUPBY_FIELDS: ClassVar[set[str]] = STAC_SUPPORTED_QUERY_FIELDS

    def _get_safe_field_value(self, field: str, item: dict[str, Any]):
        if field in STAC_ROOT_LEVEL_GROUPBY_FIELDS:
            return item[field]

        target_field = STAC_PREFIXED_BY_QUERY_FIELDS.get(field, field)
        try:
            value = item["properties"][target_field]
        except KeyError:
            value = UNKNOWN_GROUPBY_FIELD

        try:
            hash(value)
        except TypeError:
            value = "-".join(value)
        return value


class StacSearchResult(SearchResult):
    entity: ClassVar[SearchEntity] = SearchEntity.STAC_ITEM
    grouper: ClassVar[Groupby] = StacGroupby()

    def __repr__(self):
        return f"{self.__class__} ({len(self)} {self.entity.value}{self.multiple_suffix})"

    @property
    def stac_ids(self):
        return [item["id"] for item in self._features]

    @property
    def collect_ids(self):
        return [item["properties"].get("capella:collect_id", "N/A") for item in self._features]

    def add(self, page: dict[str, Any], keep_duplicates: bool = False) -> int:
        if not keep_duplicates:
            page = self._filter_dupes(page)
        self._pages.append(page)
        self._features.extend(page["features"])
        return len(page["features"])

    def _filter_dupes(self, page: dict[str, Any]) -> dict[str, Any]:
        # drop duplicates within page features
        page_stac_ids = [feat["id"] for feat in page["features"]]
        set_page_stac_ids = set(page_stac_ids)

        if len(set_page_stac_ids) != len(page["features"]):
            page["features"] = [page["features"][page_stac_ids.index(p_id)] for p_id in set_page_stac_ids]

        # drop duplicates within StacSearchResult
        dupes = set_page_stac_ids.intersection(self.stac_ids)

        if dupes:
            page["features"] = [p for p in page["features"] if p["id"] not in dupes]

        return page

    def drop(self, stac_ids: list[str]):
        stac_ids_set = set(stac_ids)
        if not stac_ids_set:
            return

        orig_cnt = len(self._features)
        self._features = [feat for feat in self._features if feat.get("id") not in stac_ids_set]
        total_dropped_cnt = orig_cnt - len(self._features)

        if not total_dropped_cnt:
            return

        for page in self._pages:
            self._drop_from_page(page, stac_ids_set, total_dropped_cnt)

    def _drop_from_page(self, page, stac_ids: set[str], total_dropped_cnt: int):
        if "numberMatched" in page:
            page["numberMatched"] -= total_dropped_cnt

        if "context" in page and "matched" in page["context"]:
            page["context"]["matched"] -= total_dropped_cnt

        orig_page_cnt = len(page["features"])
        page["features"] = [feat for feat in page["features"] if feat.get("id") not in stac_ids]
        dropped_page_count = orig_page_cnt - len(page["features"])

        if not dropped_page_count:
            return

        if "numberReturned" in page:
            page["numberReturned"] -= dropped_page_count

        if "context" in page and "returned" in page["context"]:
            page["context"]["returned"] -= dropped_page_count


class TaskingRequestGroupby(Groupby):
    ROOT_GROUPBY_FIELDS: ClassVar[set[str]] = set()
    PROPERTIES_GROUPBY_FIELDS: ClassVar[set[str]] = TR_SUPPORTED_GROUPBY_FIELDS

    def _get_safe_field_value(self, field: str, item: dict[str, Any]):
        if field in self.ROOT_GROUPBY_FIELDS:
            return item[field]

        try:
            value = item["properties"][field]
        except KeyError:
            value = UNKNOWN_GROUPBY_FIELD

        try:
            hash(value)
        except TypeError:
            value = "-".join(value)
        return value


class RepeatRequestGroupby(TaskingRequestGroupby):
    ROOT_GROUPBY_FIELDS: ClassVar[set[str]] = set()
    PROPERTIES_GROUPBY_FIELDS: ClassVar[set[str]] = RR_SUPPORTED_GROUPBY_FIELDS


class TaskingRequestSearchResult(SearchResult):
    entity: ClassVar[SearchEntity] = SearchEntity.TASKING_REQUEST
    grouper: ClassVar[Groupby] = TaskingRequestGroupby()

    def __repr__(self):
        return f"{self.__class__} ({len(self)} {self.entity.value}{self.multiple_suffix})"

    @property
    def tasking_request_ids(self):
        return [item["properties"]["taskingrequestId"] for item in self._features]

    @property
    def repeat_request_ids(self):
        return [item["properties"].get("repeatrequestId", "N/A") for item in self._features]

    def add(self, page: dict[str, Any], keep_duplicates: bool = False) -> int:
        self._pages.append(page)
        self._features.extend(page["results"])
        return len(page["results"])


class RepeatRequestSearchResult(SearchResult):
    entity: ClassVar[SearchEntity] = SearchEntity.REPEAT_REQUEST
    grouper: ClassVar[Groupby] = RepeatRequestGroupby()

    def __repr__(self):
        return f"{self.__class__} ({len(self)} {self.entity.value}{self.multiple_suffix})"

    @property
    def repeat_request_ids(self):
        return [item["properties"]["repeatrequestId"] for item in self._features]

    def add(self, page: dict[str, Any], keep_duplicates: bool = False) -> int:
        self._pages.append(page)
        self._features.extend(page["results"])
        return len(page["results"])


class AbstractSearch(metaclass=ABCMeta):
    @abstractmethod
    def _get_query_payload(self, kwargs) -> dict[str, Any]: ...

    @abstractmethod
    def _get_sort_payload(self, sortby): ...

    def _split_op(self, cur_field: str) -> tuple[str, str]:
        parts = cur_field.split("__")
        if len(parts) == 2:
            op = parts[1]
        else:
            op = "eq"
        return (parts[0], op)

    @abstractmethod
    def fetch_all(self) -> SearchResult: ...


class StacSearch(AbstractSearch):
    def __init__(self, session: CapellaConsoleSession, **kwargs) -> None:
        cur_kwargs = deepcopy(kwargs)
        self.session = session
        self.payload: dict[str, Any] = {}
        self.threaded = cur_kwargs.pop("threaded", False)

        sortby = cur_kwargs.pop("sortby", None)
        if sortby:
            self.payload["sortby"] = self._get_sort_payload(sortby)

        ownership_option = cur_kwargs.pop("ownership", None)
        if OwnershipOption.is_valid(ownership_option):
            self.payload["ownership"] = ownership_option

        query_payload = self._get_query_payload(cur_kwargs)
        if query_payload:
            self.payload["query"] = dict(query_payload)

        if "limit" not in self.payload:
            self.payload["limit"] = CATALOG_DEFAULT_LIMIT

        if self.payload["limit"] > CATALOG_STAC_MAX_ITEM_RETURN:
            logger.warning(
                f"Capella's STAC server can return up to {CATALOG_STAC_MAX_ITEM_RETURN} items ({self.payload['limit']} requested), limiting to that"
            )
            self.payload["limit"] = CATALOG_STAC_MAX_ITEM_RETURN

    def _get_query_payload(self, kwargs) -> defaultdict[str, dict[str, Any]]:
        query_payload: defaultdict[str, dict[str, Any]] = defaultdict(dict)

        for cur_field, value in kwargs.items():
            cur_field, op = self._split_op(cur_field)
            if cur_field not in STAC_ALL_SUPPORTED_SEARCH_FIELDS:
                logger.warning(f"filter {cur_field} not supported ... omitting")
                continue

            if op not in QUERY_OPERATORS:
                logger.warning(f"operator {op} not supported ... omitting")
                continue

            if cur_field in STAC_SUPPORTED_ROOT_FIELDS:
                self.payload[cur_field] = value
            elif cur_field in STAC_SUPPORTED_QUERY_FIELDS:
                if isinstance(value, list):
                    op = "in"

                target_field = STAC_PREFIXED_BY_QUERY_FIELDS.get(cur_field, cur_field)
                query_payload[target_field][op] = value

        return query_payload

    def _get_sort_payload(self, sortby):
        directions = {"-": "desc", "+": "asc"}
        sorts = []
        orig = sortby

        if not isinstance(orig, list):
            orig = [orig]

        for sort_arg in orig:
            field = sort_arg[1:]
            direction = sort_arg[0]
            if direction not in directions:
                direction = "+"
                field = sort_arg

            if field not in STAC_ALL_SUPPORTED_SORTBY:
                logger.warning(f"sorting by {field} not supported ... omitting")
                continue

            if field in STAC_SUPPORTED_QUERY_FIELDS or field == "datetime":
                field = f"properties.{field}"

            sorts.append({"field": field, "direction": directions[direction]})
        return sorts

    def fetch_all(self) -> StacSearchResult:
        logger.info(f"searching catalog with payload {json.dumps(self.payload)}")
        fetch = self._fetch_all_threaded if self.threaded else self._fetch_all_sync
        page_size = min(CATALOG_MAX_PAGE_SIZE, self.payload["limit"])
        return run_catalog_search_with_retry(fetch, page_size)

    def _fetch_all_sync(self, page_size: int) -> StacSearchResult:
        search_result = StacSearchResult(request_body=self.payload)
        cur_payload = deepcopy(self.payload)

        # limit page size
        cur_payload["limit"] = page_size

        page_cnt = 1
        next_href = None

        while True:
            start = len(search_result)
            end = min(start + cur_payload["limit"], self.payload["limit"])
            _log_page_query(page_cnt=page_cnt, start=start, end=end)

            # safeguard to not step over 10000
            if start + page_size > CATALOG_STAC_MAX_ITEM_RETURN:
                # translate limit/ page for last request
                missing = CATALOG_STAC_MAX_ITEM_RETURN - len(search_result)
                if not missing:
                    break

                cur_payload["limit"] = missing
                cur_payload["page"] = int(len(search_result) / missing) + 1

            page_data = _page_search(self.session, cur_payload, next_href)
            number_matched = page_data["numberMatched"]
            items_added = search_result.add(page_data)

            limit_reached = len(search_result) >= self.payload["limit"] or len(search_result) >= number_matched

            # all dupes
            size_unchanged = items_added == 0
            if limit_reached or size_unchanged:
                break

            next_href = _get_next_page_href(page_data)
            if next_href is None:
                break

            if page_cnt == 1:
                number_matched_multiple_suffix = "s" if number_matched > 1 else ""
                return_size = min(self.payload["limit"], number_matched)
                return_size_multiple_suffix = "s" if return_size > 1 else ""
                logger.info(
                    f"Matched a total of {number_matched} stac item{number_matched_multiple_suffix} - returning up to {return_size} item{return_size_multiple_suffix}"
                )

            page_cnt += 1
            cur_payload["page"] = page_cnt

        search_result._truncate()
        search_result.log_summary()
        return search_result

    def _fetch_all_threaded(self, page_size: int) -> StacSearchResult:
        search_result = StacSearchResult(request_body=self.payload)
        page_payloads = self._get_page_payloads(page_size)

        if not page_payloads:
            return search_result

        # TODO: configurable max threads
        with ThreadPoolExecutor(max_workers=len(page_payloads)) as executor:
            results = executor.map(_page_search, repeat(self.session), page_payloads)

        for page in results:
            search_result.add(page)

        search_result._truncate()
        search_result.log_summary()
        return search_result

    def _get_page_payloads(self, page_size: int) -> list[dict[str, Any]]:
        # ping for how many matches in total
        cur_payload = {**self.payload, "limit": 1}
        single_match_page = _page_search(self.session, cur_payload)
        number_matched = single_match_page["numberMatched"]

        num_pages = ceil(min(number_matched, self.payload["limit"]) / page_size)
        if num_pages == 0:
            return []

        return_size = min(self.payload["limit"], number_matched)
        number_matched_multiple_suffix = "s" if number_matched > 0 else ""
        return_size_multiple_suffix = "s" if return_size > 0 else ""
        num_pages_multiple_suffix = "s" if num_pages > 0 else ""
        logger.info(
            f"Matched a total of {number_matched} stac item{number_matched_multiple_suffix} - fetching in {num_pages} parallel request{num_pages_multiple_suffix} (page size {page_size}) - returning up to {return_size} item{return_size_multiple_suffix}"
        )

        payloads = [{**self.payload, "limit": page_size, "page": i} for i in range(1, num_pages + 1)]

        # safeguard to not step over 10000
        overflow = payloads[-1]["limit"] * payloads[-1]["page"] > CATALOG_STAC_MAX_ITEM_RETURN
        if overflow:
            offset = page_size * payloads[-2]["page"]
            missing = CATALOG_STAC_MAX_ITEM_RETURN - offset
            payloads[-1]["limit"] = missing
            payloads[-1]["page"] = int(offset / missing) + 1

        return payloads


def _log_page_query(page_cnt: int, start: int, end: int):
    if page_cnt != 1:
        logger.info(f"\tpage {page_cnt} ({start} - {end})")


def _get_next_page_href(page_data: dict[str, Any]) -> str | None:
    links = page_data.get("links", [])
    try:
        next_href: str | None = next(filter(lambda c: c["rel"] == "next", links))["href"]
    except StopIteration:
        next_href = None

    return next_href


def _page_search(session: CapellaConsoleSession, payload: dict[str, Any], next_href: str = None) -> dict[str, Any]:
    if next_href:
        # STAC API to return normalized asset hrefs, not api gateway - fixing this here ...
        url_parsed = urlparse(next_href)
        if url_parsed.netloc != urlparse(session.search_url).netloc:
            next_href = f"{session.search_url}?{url_parsed.query}"

    url = session.search_url if next_href is None else next_href
    resp = session.post(url, json=payload)

    data: dict[str, Any] = resp.json()
    return data


class AbstractQuerySanitizer(metaclass=ABCMeta):
    SUPPORTED: set[str] = set()

    @staticmethod
    def single_or_list(func: Callable[..., list[Any]]) -> Callable[..., list[Any] | Any]:
        @wraps(func)
        def wrapper(*args, **kwargs) -> list[Any] | Any:
            if not isinstance(kwargs["value"], str):
                return func(args[0], **kwargs)

            kwargs["value"] = [kwargs["value"]]
            result = func(args[0], **kwargs)
            if result is None:
                return None
            return result[0]

        return wrapper

    @classmethod
    def has_sanitizer(cls, field) -> bool:
        return field in cls.SUPPORTED

    def _sanitize_collection_type(self, field, value):
        return self._sanitize_enum(field=field, value=value, enum_cls=CollectionType)

    @single_or_list
    def _sanitize_enum(self, field, value, enum_cls):
        valid_values = [s.lower() for s in value if s.lower() in enum_cls]

        if not valid_values:
            logger.warning(
                f"No valid {field} provided ({value}). Supported: {[e.value for e in enum_cls]} ... dropping from filter"
            )
            return None

        return valid_values

    @single_or_list
    def _sanitize_uuids(self, field, value):
        value = _compact_unique(value)
        _validate_uuids(value)
        return value

    def _sanitize_status(self, field, value):
        return self._sanitize_enum(field=field, value=value, enum_cls=TaskingRequestStatus)

    def sanitize(self, field, value):
        if not self.has_sanitizer(field):
            return value

        sanitizer_rules = {
            "collection_type": self._sanitize_collection_type,
            "status": self._sanitize_status,
        }

        sanitizer_rules.update(self._get_custom_sanitizer_rules())

        return sanitizer_rules[field](field=field, value=value)

    @abstractmethod
    def _get_custom_sanitizer_rules(self): ...


class TaskingRequestQuerySanitizer(AbstractQuerySanitizer):
    SUPPORTED = {"collection_tier", "collection_type", "status", "tasking_request_id"}

    def _get_custom_sanitizer_rules(self):
        return {
            "collection_tier": self._sanitize_collection_tier,
            "tasking_request_id": self._sanitize_uuids,
        }

    def _sanitize_collection_tier(self, field, value):
        return self._sanitize_enum(field=field, value=value, enum_cls=CollectionTier)


class RepeatRequestQuerySanitizer(AbstractQuerySanitizer):
    SUPPORTED = {"collection_tier", "collection_type", "status", "repeat_request_id"}

    def _get_custom_sanitizer_rules(self):
        return {
            "collection_tier": self._sanitize_collection_tier,
            "repeat_request_id": self._sanitize_uuids,
        }

    def _sanitize_collection_tier(self, field, value):
        return self._sanitize_enum(field=field, value=value, enum_cls=RepeatCollectionTier)


def _fetch_page(params, session, search_endpoint, search_entity, search_payload, silent=False):
    resp = session.post(search_endpoint, params=params, json=search_payload)
    page = resp.json()
    if page["currentPage"] > 1 and not silent:
        logger.info(f"page {page['currentPage']} out of {page['totalPages']}: {len(page['results'])} {search_entity}")
    return page


class AbstractTaskRepeatSearch(AbstractSearch):
    SEARCH_ENTITY: SearchEntity
    SEARCH_ENDPOINT: str
    QUERY_PAYLOAD_FIELD: str
    SUPPORTED_QUERY_FIELDS: set[str]
    FILTERS_BY_QUERY_FIELDS: dict[str, str]
    QUERY_SANITIZER_CLS: type[AbstractQuerySanitizer]

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        required_class_vars = {
            "SEARCH_ENTITY",
            "SEARCH_ENDPOINT",
            "QUERY_PAYLOAD_FIELD",
            "SUPPORTED_QUERY_FIELDS",
            "FILTERS_BY_QUERY_FIELDS",
            "QUERY_SANITIZER_CLS",
        }

        missing_required = [req for req in required_class_vars if not hasattr(cls, req)]

        if missing_required:
            raise TypeError(f"{cls.__name__} must define {', '.join(missing_required)}")

    def __init__(self, session: CapellaConsoleSession, **kwargs) -> None:
        self.session = session
        self.payload: dict[str, Any] = {}
        self.page_size = kwargs.pop("page_size", None) or TR_SEARCH_DEFAULT_PAGE_SIZE
        self.threaded = kwargs.pop("threaded", True)
        self.show_progress = kwargs.pop("show_progress", False)
        # TODO: max results (limit)

        query_payload = self._get_query_payload(kwargs)
        if query_payload:
            self.payload[self.QUERY_PAYLOAD_FIELD] = dict(query_payload)

        # sortby = cur_kwargs.pop("sortby", None)
        # if sortby:
        #     self.payload["sortby"] = self._get_sort_payload(sortby)

    def _get_sort_payload(self, sortby):
        raise RuntimeError("Not implemented")

    def _get_query_payload(self, kwargs) -> dict[str, Any]:
        query_payload: dict[str, Any] = defaultdict(dict)

        if self.SEARCH_ENTITY == SearchEntity.TASKING_REQUEST:
            query_payload["includeRepeatingTasks"] = {"eq": False}

        for_org = kwargs.pop("for_org", False)
        query_payload = self._add_user_org_query(query_payload, for_org, **kwargs)

        sntzr = self.QUERY_SANITIZER_CLS()

        for cur_field, value in kwargs.items():
            cur_field, op = self._split_op(cur_field)
            if cur_field not in self.SUPPORTED_QUERY_FIELDS:
                logger.warning(f"filter {cur_field} not supported ... omitting")
                continue

            if op not in QUERY_OPERATORS:
                logger.warning(f"operator {op} not supported ... omitting")
                continue

            target_field = self.FILTERS_BY_QUERY_FIELDS.get(cur_field, cur_field)

            if sntzr.has_sanitizer(cur_field):
                value = sntzr.sanitize(field=cur_field, value=value)

                if value is None:
                    continue

            # op == in currently not supported by api
            # TODO: replace direct assignment (no operator) once in supported
            if isinstance(value, list):
                query_payload[target_field] = value
                continue

            query_payload[target_field][op] = value

        return query_payload

    def _add_user_org_query(self, query_payload, for_org, **kwargs):
        # TODO: resellerId?
        any_of = ("org_id", "user_id")

        if any(x in kwargs for x in any_of):
            return query_payload

        if not self.session.customer_id or not self.session.organization_id:
            self.session._cache_user_info()

        if for_org:
            query_payload["organizationIds"] = [self.session.organization_id]
            return query_payload

        query_payload["userId"] = self.session.customer_id
        return query_payload

    def fetch_all(self) -> TaskingRequestSearchResult | RepeatRequestSearchResult:
        search_result = self._init_search_result()
        logger.info(f"searching {self.SEARCH_ENTITY.value}s with payload {json.dumps(self.payload)}")
        first_page = _fetch_page(
            params={"page": 1, "limit": self.page_size},
            session=self.session,
            search_endpoint=self.SEARCH_ENDPOINT,
            search_entity=self.SEARCH_ENTITY,
            search_payload=self.payload,
        )

        total_pages = first_page["totalPages"]
        fetch_more = total_pages > 1

        search_result.add(first_page)
        if not fetch_more:
            print_task_search_result(search_result._features, search_entity=self.SEARCH_ENTITY.value)
            return search_result

        page_params = [{"page": i, "limit": self.page_size} for i in range(2, total_pages + 1)]

        _fetch_worker = partial(
            _fetch_page,
            session=self.session,
            search_endpoint=self.SEARCH_ENDPOINT,
            search_entity=self.SEARCH_ENTITY,
            search_payload=self.payload,
            silent=self.show_progress,
        )

        if not self.show_progress:
            if self.threaded:
                with ThreadPoolExecutor(max_workers=TR_MAX_CONCURRENCY) as executor:
                    results = executor.map(_fetch_worker, page_params)

                for page in results:
                    search_result.add(page)
            else:
                for params in page_params:
                    page = _fetch_worker(params)
                    search_result.add(page)
            print_task_search_result(search_result._features, search_entity=self.SEARCH_ENTITY.value)
            return search_result

        # with progress bar
        with Progress(
            SpinnerColumn(),
            TextColumn("[progress.description]{task.description}"),
            BarColumn(),
            TaskProgressColumn(),
        ) as progress:
            task = progress.add_task(f"[cyan]Fetching {self.SEARCH_ENTITY.value}s...", total=total_pages)
            progress.update(task, advance=1)

            if self.threaded:
                with ThreadPoolExecutor(max_workers=TR_MAX_CONCURRENCY) as executor:
                    futures = {executor.submit(_fetch_worker, params): params for params in page_params}

                    for future in as_completed(futures):
                        page = future.result()
                        search_result.add(page)
                        progress.update(task, advance=1)
            else:
                for params in page_params:
                    page = _fetch_worker(params)
                    search_result.add(page)
                    progress.update(task, advance=1)

        print_task_search_result(search_result._features, search_entity=self.SEARCH_ENTITY.value)
        return search_result

    @abstractmethod
    def _init_search_result(self) -> TaskingRequestSearchResult | RepeatRequestSearchResult: ...


class TaskingRequestSearch(AbstractTaskRepeatSearch):
    SEARCH_ENTITY = SearchEntity.TASKING_REQUEST
    SEARCH_ENDPOINT = "/tasks/search"
    QUERY_PAYLOAD_FIELD = "query"
    SUPPORTED_QUERY_FIELDS = SUPPORTED_TASKING_REQUEST_SEARCH_QUERY_FIELDS
    FILTERS_BY_QUERY_FIELDS = TR_FILTERS_BY_QUERY_FIELDS
    QUERY_SANITIZER_CLS: type[AbstractQuerySanitizer] = TaskingRequestQuerySanitizer

    def _init_search_result(self) -> TaskingRequestSearchResult:
        return TaskingRequestSearchResult(request_body=self.payload)


class RepeatRequestSearch(AbstractTaskRepeatSearch):
    SEARCH_ENTITY = SearchEntity.REPEAT_REQUEST
    SEARCH_ENDPOINT = "/repeat-requests/search"
    QUERY_PAYLOAD_FIELD = "filter"
    SUPPORTED_QUERY_FIELDS = SUPPORTED_RR_SEARCH_QUERY_FIELDS
    FILTERS_BY_QUERY_FIELDS = RR_FILTERS_BY_QUERY_FIELDS
    QUERY_SANITIZER_CLS = RepeatRequestQuerySanitizer

    def _init_search_result(self) -> RepeatRequestSearchResult:
        return RepeatRequestSearchResult(request_body=self.payload)
