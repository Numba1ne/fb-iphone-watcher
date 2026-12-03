"""Drives the real parser against a synthetic Marketplace-shaped page.

Facebook's actual markup uses hashed class names, so this fixture deliberately
mimics the *structure* (anchor wrapper -> image alt -> price -> location) with
arbitrary class names. If parsing passes here but fails live, the fixture is
out of date; if it fails here, the parser is broken.

Run:  python tests/test_parsing.py
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from playwright.async_api import async_playwright  # noqa: E402

from watcher.marketplace import (  # noqa: E402
    parse_cards,
    parse_creation_times,
    stamp_created,
)
from watcher.models import Listing  # noqa: E402

CARD = """
<a href="/marketplace/item/{id}/?ref=search&tracking=abc">
  <div class="x1lliihq">
    <div class="x9f619"><img alt="{alt}" src="x.png" /></div>
    <div class="x78zum5">
      <span class="x193iq5w">£{price}</span>
      <span class="x1q0g3np">{location}</span>
    </div>
  </div>
</a>
"""


def page_html() -> str:
    cards = "".join(
        CARD.format(**kwargs)
        for kwargs in [
            dict(id="111", alt="iPhone 13 128GB Blue", price="280", location="Croydon, London"),
            dict(id="222", alt="Photo of item", price="1,200", location="Romford, London"),
            # Same id as #111: must be deduped even with a different ref param.
            dict(id="111", alt="iPhone 13 128GB Blue", price="280", location="Croydon"),
            dict(id="333", alt="iPhone 14 Pro for parts", price="150", location="Epsom"),
            # Same-line shape: price and location in ONE span, no separator.
            dict(id="444", alt="iPhone 15 256GB", price="900", location="Sutton, London"),
        ]
    )
    cards += """
<a href="/marketplace/item/555/">
  <div><img alt="iPhone 12 mini" src="x.png" />
    <span>£320 · Dartford, London</span></div>
</a>
<a href="/marketplace/item/666/">
  <div><img alt="iPhone 16 Pro in Brighton and Hove" src="x.png" />
    <span>Just listed</span>
    <span>£400</span>
    <span>iPhone 16 Pro</span>
    <span>Brighton and Hove</span></div>
</a>"""
    return f"<html><body><div role='main'>{cards}</div></body></html>"


async def main() -> int:
    failures = []

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        page = await browser.new_page()
        await page.set_content(page_html())

        listings, unparsed = await parse_cards(page, limit=30)
        await browser.close()

    by_id = {x.id: x for x in listings}

    def check(label: str, condition: bool) -> None:
        print(f"  {'PASS ' if condition else 'FAIL '} {label}")
        if not condition:
            failures.append(label)

    check(f"parsed 6 unique cards (got {len(listings)})", len(listings) == 6)
    check(f"unparsed count is 0 (got {unparsed})", unparsed == 0)
    check("duplicate id deduped", len([x for x in listings if x.id == "111"]) == 1)

    first = by_id.get("111")
    check("title from image alt", first is not None and first.title == "iPhone 13 128GB Blue")
    check("price parsed", first is not None and first.price == 280)
    check("location parsed", first is not None and first.location == "Croydon, London")
    check(
        "url rebuilt without tracking params",
        first is not None and first.url == "https://www.facebook.com/marketplace/item/111",
    )

    second = by_id.get("222")
    check("title fallback when alt is a placeholder", second is not None and "£" not in second.title)
    check("thousands separator handled", second is not None and second.price == 1200)
    check("location parsed when same span", second is not None and second.location == "Romford, London")

    dotted = by_id.get("555")
    check("dot-separated same-span location", dotted is not None and dotted.location == "Dartford, London")
    check("dot-separated price", dotted is not None and dotted.price == 320)

    # The live card shape: badge, price, title, location.
    real = by_id.get("666")
    check("real card: location is the area", real is not None and real.location == "Brighton and Hove")
    check("real card: title drops the area suffix", real is not None and real.title == "iPhone 16 Pro")
    check("real card: price parsed", real is not None and real.price == 400)

    # The page's own JSON dates each card. This is the only source of an exact
    # age now, so the shape it is read from is worth pinning down.
    page_json = (
        '{"listing":{"__typename":"GroupCommerceProductItem","id":"2164263900835174",'
        '"primary_listing_photo":{"__typename":"CatalogMarketplaceEnhancementTransformedImage",'
        '"image":{"uri":"https://example/x.jpg"},"id":"999"},'
        '"creation_time":1794216182,"__isMarketplaceListingRenderable":"x"}'
        '{"listing_price":{"amount":"160"}}'
        '"creation_time":1794212181,"server_time":1794217246'
    )
    posted, server = parse_creation_times(page_json)
    check("a card's timestamp is read from the page", posted.get("2164263900835174") == 1794216182)
    check("the photo id is not mistaken for the listing", "999" not in posted)
    check("Facebook's server clock is read too", server == 1794217246)

    _, fallback_server = parse_creation_times('{"timeOfResponseStart":1796301999}')
    check("fallback server clock reads timeOfResponseStart", fallback_server == 1796301999)

    posted, server = parse_creation_times("<html>nothing here</html>")
    check("a page with no timestamps yields none", posted == {} and server is None)

    now = 1794217246
    fresh = Listing.from_card("2164263900835174", "iPhone 13", 160, "Newcastle").with_created(1794216182, now_epoch=now)
    check("an exact timestamp gives an exact age", fresh.minutes_old(now_epoch=now) == 17)
    check("the wording matches that age", fresh.listed_text == "17 minutes ago")
    check("the absolute moment is stored", (fresh.listed_at or "").startswith("2026-11-09T"))

    never = Listing.from_card("1", "iPhone", 100, "London")
    check("a card with no timestamp has an unknown age", never.minutes_old(now_epoch=now) is None)
    check("a future timestamp clamps to zero rather than going negative",
          never.with_created(now + 500, now_epoch=now).minutes_old(now_epoch=now) == 0)

    stamped = stamp_created([never, fresh], posted={} | {"1": now - 90}, now_epoch=now)
    check("stamping only touches cards the page dated",
          stamped[0].posted_epoch == now - 90 and stamped[1].posted_epoch == 1794216182)

    print()
    if failures:
        print(f"{len(failures)} check(s) failed")
        return 1
    print("all parsing checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
