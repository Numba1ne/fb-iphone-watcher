"""MarketplaceEndpoint parsing and request shaping.

Run: python -m tests.test_endpoint
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import watcher.endpoint as endpoint_mod
from tests.test_notify import base_config
from watcher.endpoint import (
    CapturedCall,
    EndpointError,
    EndpointUnavailable,
    MarketplaceEndpoint,
    decode_graphql_body,
    parse_payload,
    variables_for,
)


def check(label: str, condition: bool) -> None:
    print(f" {'PASS' if condition else 'FAIL'} {label}")
    if not condition:
        raise AssertionError(label)


def test_parse_payload() -> None:
    payload = {
        "data": {
            "search": {
                "edges": [
                    {
                        "node": {
                            "id": "photo-1",
                            "creation_time": 1_700_000_000,
                            "listing": {
                                "__typename": "GroupCommerceProductItem",
                                "id": "123",
                                "marketplace_listing_title": "iPhone 15 128GB",
                                "listing_price": {"formatted_amount": "£500", "amount": 50000},
                                "location": {
                                    "reverse_geocode": {"city": "Sunderland", "display_name": "Sunderland"}
                                },
                            },
                        }
                    }
                ]
            }
        }
    }
    cards, server = parse_payload(payload, 10)
    check("one card parsed", len(cards) == 1)
    card = cards[0]
    check("listing id comes from product item", card.id == "123")
    check("title parsed", card.title == "iPhone 15 128GB")
    check("price parsed", card.price == 500)
    check("location parsed", card.location == "Sunderland")
    check("posted epoch stored", card.posted_epoch == 1_700_000_000)


def test_variables_for() -> None:
    call = CapturedCall(
        url="https://www.facebook.com/api/graphql/",
        form={},
        headers={},
        friendly_name="CometMarketplaceSearchContentContainerQuery",
        variables={
            "buyLocation": {"latitude": 1.0, "longitude": 2.0},
            "count": 24,
            "savedSearchQuery": "iphone",
            "contextual_data": [{"name": "search_query", "value": '"old"'}],
            "params": {
                "bqf": {"query": "old"},
                "browse_request_params": {
                    "filter_price_lower_bound": 100,
                    "filter_price_upper_bound": 200,
                    "filter_radius_km": 5,
                },
            },
        },
    )
    url = (
        "https://www.facebook.com/marketplace/112404765441676/search/"
        "?query=galaxy&radiusKM=40&lat=54.9&lon=-1.3&minPrice=100&maxPrice=1700"
        "&sortBy=creation_time_descend&exact=false"
    )
    out = variables_for(call, url, limit=30)
    check("query propagated", out["savedSearchQuery"] == "galaxy")
    check("buy location updated", out["buyLocation"]["latitude"] == 54.9)
    check("price bounds converted", out["params"]["browse_request_params"]["filter_price_upper_bound"] == 170000)
    check("radius updated", out["params"]["browse_request_params"]["filter_radius_km"] == 40)


def test_decode_graphql_body() -> None:
    plain = decode_graphql_body('{"data":{"ok":true}}')
    check("plain JSON decoded", plain == {"data": {"ok": True}})

    prefixed = decode_graphql_body('for (;;);{"data":{"ok":true}}')
    check("for (;;); prefix stripped", prefixed == {"data": {"ok": True}})

    ndjson = decode_graphql_body('for (;;);{"a":1}\n{"b":2}\n')
    check("NDJSON chunks decoded", ndjson == [{"a": 1}, {"b": 2}])


async def test_capture_unavailable_cached_per_context() -> None:
    cfg = base_config(telegram=False, discord=False)
    ep = MarketplaceEndpoint(cfg)
    capture_count = 0

    class DummySession:
        def __init__(self) -> None:
            self._context = object()

    async def empty_capture(session, cfg, url):
        nonlocal capture_count
        capture_count += 1
        return []

    sess = DummySession()
    with patch.object(endpoint_mod, "capture_calls", empty_capture):
        first_err = None
        try:
            await ep.ensure(sess, "https://www.facebook.com/marketplace/x/search/?query=iphone")
        except EndpointError as exc:
            first_err = exc
        check("first empty capture raises EndpointError", first_err is not None)

        second_err = None
        try:
            await ep.ensure(sess, "https://www.facebook.com/marketplace/x/search/?query=iphone")
        except EndpointUnavailable as exc:
            second_err = exc
        check("second call on same context skips capture", second_err is not None and capture_count == 1)

        # Simulate browser restart swapping _context on the same BrowserSession.
        sess._context = object()
        try:
            await ep.ensure(sess, "https://www.facebook.com/marketplace/x/search/?query=iphone")
        except EndpointError:
            pass
        check("new browser context retries capture once", capture_count == 2)


def main() -> int:
    test_parse_payload()
    test_variables_for()
    test_decode_graphql_body()
    asyncio.run(test_capture_unavailable_cached_per_context())
    print("all endpoint checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
