from __future__ import annotations

import logging
import re
from collections.abc import Iterable
from datetime import datetime
from typing import Any
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

from buymafinder.core.debug import save_empty_category_evidence
from buymafinder.core.models import Product, SizeStock, Source
from buymafinder.core.urls import normalize_url, unique_normalized_urls
from buymafinder.shops.base import ShopAdapter
from buymafinder.shops.common import (
    ShopHTMLParser,
    find_product_json_ld,
    normalize_whitespace,
)

_LOGGER = logging.getLogger(__name__)

PRODUCT_PATH = re.compile(r"\.html$")

# ln-cc.com runs on Salesforce Commerce Cloud (PWA Kit React storefront).
# Every listing/brand page is server-rendered with real <a href="....html">
# product links on first load, then paginates further items in by rewriting
# the URL's own "page" query parameter as the shopper scrolls (confirmed
# live: scrolling a Balenciaga men's page changed location.href from
# ".../balenciaga/" to ".../balenciaga/?page=2" and the DOM gained the next
# batch of product links) — so pagination here is driven the same way,
# without needing to simulate a real scroll gesture.
_PAGE_SIZE_HINT = 24

# Confirmed live: the same product tile's <a> is emitted twice in the SSR
# HTML, and one of the two copies has some of its Japanese path segments
# replaced with the UTF-8 mojibake/replacement-character sequence (garbled
# multi-byte encoding, not a real distinct product). The clean copy is
# always present alongside it, so the broken one is simply dropped rather
# than trusted as a second product.
_MOJIBAKE_MARKER = "�"

# A product's own URL always ends "...-{brand}{styleNumber}{colorCode}.html"
# (e.g. "...-bal0163029gry.html"); used to dedupe the above SSR duplicates
# and any further duplicates across paginated batches by identity rather
# than by exact URL string (which can differ by nothing more than the
# mojibake corruption above).
_SKU_TOKEN = re.compile(r"([a-z0-9]{6,})\.html$")

# Confirmed live: clicking the "選択 サイズ" (select size) button opens a
# flyout populated with one <li class="size-selector__item"> per size,
# rendered on demand (not present in the initial page HTML at all) — so
# collect_product_detail() must click through Playwright rather than being
# parseable from page.content() alone, unlike every other field here.
_SIZE_SELECTOR_BUTTON_TEXT = "選択 サイズ"
_SIZE_NOTIFY_SUFFIX = "通知を受け取る"


def parse_product_links(html: str, base_url: str) -> list[str]:
    parser = ShopHTMLParser()
    parser.feed(html)
    clean_links = [href for href in parser.links if PRODUCT_PATH.search(href) and _MOJIBAKE_MARKER not in href]
    absolute = [urljoin(base_url, href) for href in clean_links]
    return _dedupe_by_sku_token(absolute)


def _dedupe_by_sku_token(urls: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for url in urls:
        match = _SKU_TOKEN.search(url.lower())
        token = match.group(1) if match else url
        if token in seen:
            continue
        seen.add(token)
        result.append(url)
    return result


def page_url(list_url: str, page_number: int) -> str:
    parsed = urlsplit(list_url)
    query = [(key, value) for key, value in parse_qsl(parsed.query, keep_blank_values=True) if key != "page"]
    if page_number > 1:
        query.append(("page", str(page_number)))
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(query), ""))


def parse_product_detail_html(
    html: str,
    product_url: str,
    source: Source,
    collected_at: datetime | None = None,
    *,
    target_sku: str | None = None,
    sizes: list[SizeStock] | None = None,
) -> Product:
    """Build a normalized shared Product from an ln-cc.com product page.

    ``target_sku`` is accepted for interface parity with shops that expose
    multiple priced variants per URL; ln-cc.com has one product+color per
    URL, so it's unused. ``sizes`` is collected separately via Playwright
    (see module docstring) since it isn't present in the static HTML.
    """
    del target_sku
    parser = ShopHTMLParser()
    parser.feed(html)
    json_product = find_product_json_ld(parser.scripts)
    product_url = normalize_url(parser.metadata.get("canonical", product_url))

    title = normalize_whitespace(str(json_product.get("name", "")) or parser.metadata.get("og:title", ""))
    brand_value = json_product.get("brand")
    brand = normalize_whitespace(
        brand_value.get("name", "") if isinstance(brand_value, dict) else str(brand_value or "")
    )
    sku = normalize_whitespace(str(json_product.get("sku", "")))
    color = normalize_whitespace(str(json_product.get("color", "")))
    description = _description(json_product)

    offers = json_product.get("offers", {})
    if isinstance(offers, list):
        offers = offers[0] if offers else {}
    currency, price = _price(offers if isinstance(offers, dict) else {})
    availability = str(offers.get("availability", "")).lower() if isinstance(offers, dict) else ""

    image_urls = _image_urls(html, json_product, product_url, sku)
    resolved_sizes = sizes or []
    in_stock = any(item.in_stock for item in resolved_sizes) if resolved_sizes else (
        "outofstock" not in availability if availability else None
    )

    return Product(
        shop_code=source.shop_code,
        shop_name=source.shop_name,
        target=source.target,
        category=source.category,
        brand=brand,
        name=title,
        product_url=product_url,
        currency=currency,
        regular_price=price,
        sale_price=None,
        sku=sku,
        color=color,
        sizes=resolved_sizes,
        description=description,
        image_urls=image_urls,
        in_stock=in_stock,
        collected_at=collected_at or datetime.now(),
    )


class LNCCAdapter(ShopAdapter):
    """Collect ln-cc.com (Salesforce Commerce Cloud) products."""

    code = "lncc"

    NAVIGATION_TIMEOUT_MS = 60_000
    PRODUCT_GRID_TIMEOUT_MS = 20_000
    SIZE_FLYOUT_TIMEOUT_MS = 8_000

    def __init__(self, max_pages_per_source: int = 10, max_links_per_source: int | None = None) -> None:
        if max_pages_per_source < 1:
            raise ValueError("Maximum pages per source must be at least one.")
        if max_links_per_source is not None and max_links_per_source < 1:
            raise ValueError("Maximum links per source must be at least one when set.")
        self.max_pages_per_source = max_pages_per_source
        self.max_links_per_source = max_links_per_source

    def collect_product_links(self, source: Source, browser: Any) -> Iterable[str]:
        page = browser.new_page()
        try:
            all_links: list[str] = []
            seen_tokens: set[str] = set()
            for page_number in range(1, self.max_pages_per_source + 1):
                url = page_url(source.list_url, page_number)
                page.goto(url, wait_until="domcontentloaded", timeout=self.NAVIGATION_TIMEOUT_MS)
                try:
                    page.locator("a[href$='.html']").first.wait_for(
                        state="attached", timeout=self.PRODUCT_GRID_TIMEOUT_MS
                    )
                except Exception:
                    if page_number == 1:
                        raise
                    break
                batch = parse_product_links(page.content(), page.url)
                new_links = []
                for link in batch:
                    match = _SKU_TOKEN.search(link.lower())
                    token = match.group(1) if match else link
                    if token in seen_tokens:
                        continue
                    seen_tokens.add(token)
                    new_links.append(link)
                if not new_links:
                    break
                all_links.extend(new_links)
                if self.max_links_per_source is not None and len(all_links) >= self.max_links_per_source:
                    break
                if len(batch) < _PAGE_SIZE_HINT:
                    break
            links = unique_normalized_urls(all_links)
            if self.max_links_per_source is not None:
                links = links[: self.max_links_per_source]
            if not links:
                save_empty_category_evidence(page, source)
            return links
        finally:
            page.close()

    def collect_product_detail(self, product_url: str, source: Source, browser: Any) -> Product:
        page = browser.new_page()
        try:
            page.goto(product_url, wait_until="domcontentloaded", timeout=self.NAVIGATION_TIMEOUT_MS)
            page.locator("body").wait_for(state="attached", timeout=20_000)
            sizes = self._collect_sizes(page)
            html = page.content()
            return parse_product_detail_html(html, page.url, source, sizes=sizes)
        finally:
            page.close()

    def _collect_sizes(self, page: Any) -> list[SizeStock]:
        button = page.get_by_role("button", name=_SIZE_SELECTOR_BUTTON_TEXT, exact=True)
        if button.count() == 0:
            # Some accessories (e.g. a keychain) have no size variation at
            # all and never render this button.
            return []
        try:
            button.first.click(timeout=5_000)
            items = page.locator("li.size-selector__item")
            items.first.wait_for(state="visible", timeout=self.SIZE_FLYOUT_TIMEOUT_MS)
        except Exception:
            _LOGGER.warning("Size selector did not open: %s", page.url)
            return []
        sizes: list[SizeStock] = []
        seen: set[str] = set()
        for index in range(items.count()):
            item = items.nth(index)
            raw_text = normalize_whitespace(item.inner_text())
            if not raw_text:
                continue
            # Confirmed live: an out-of-stock size renders its own "back in
            # stock" request link inside the same list item, appending
            # "通知を受け取る" ("get notified") straight onto the size text
            # (e.g. "IT - 36 通知を受け取る") — there is no disabled
            # attribute or class-name signal at all for this state (checked
            # live: button.disabled/aria-disabled/class were unset on every
            # size regardless of stock), so this text suffix is the only
            # actual stock signal this widget exposes.
            unavailable = _SIZE_NOTIFY_SUFFIX in raw_text
            text = normalize_whitespace(raw_text.replace(_SIZE_NOTIFY_SUFFIX, ""))
            if not text or text in seen:
                continue
            seen.add(text)
            sizes.append(SizeStock(size=text, in_stock=not unavailable))
        return sizes


def _price(offers: dict[str, Any]) -> tuple[str, Any]:
    from decimal import Decimal, InvalidOperation

    currency = str(offers.get("priceCurrency") or "JPY")
    raw_price = offers.get("price")
    if raw_price in (None, ""):
        return currency, None
    try:
        return currency, Decimal(str(raw_price))
    except InvalidOperation:
        return currency, None


# The JSON-LD "description" is server-rendered Japanese HTML, shaped
# "<p>leading sentence</p><ul><li>bullet</li>...</ul>" (confirmed live) —
# converted here into the same "leading• bullet• bullet" plain-text
# convention the rest of the pipeline already expects from every other shop.
_DESCRIPTION_PARAGRAPH = re.compile(r"<p[^>]*>(.*?)</p>", re.IGNORECASE | re.DOTALL)
_DESCRIPTION_LIST_ITEM = re.compile(r"<li[^>]*>(.*?)</li>", re.IGNORECASE | re.DOTALL)
_TAG = re.compile(r"<[^>]+>")


def _strip_tags(fragment: str) -> str:
    import html as html_module

    return normalize_whitespace(html_module.unescape(_TAG.sub("", fragment)))


def _description(json_product: dict[str, Any]) -> str:
    raw = str(json_product.get("description", ""))
    if not raw:
        return ""
    paragraphs = [_strip_tags(match) for match in _DESCRIPTION_PARAGRAPH.findall(raw)]
    leading = " ".join(part for part in paragraphs if part)
    bullets = [_strip_tags(match) for match in _DESCRIPTION_LIST_ITEM.findall(raw)]
    bullets = [bullet for bullet in bullets if bullet]
    lines = [line for line in [leading, *bullets] if line]
    if lines:
        return "• ".join(lines)
    return _strip_tags(raw)


def _image_urls(html: str, json_product: dict[str, Any], product_url: str, sku: str) -> list[str]:
    # JSON-LD's own "image" field carries only a single representative photo
    # (confirmed live); the full gallery instead lives in <img> tags whose
    # src follows ".../images/zoom/{sku}_{NN}.jpg" for every angle. Filtered
    # by the product's own SKU (lowercased, matching the URL's own casing)
    # so an unrelated "recommended products" carousel elsewhere on the page
    # can't leak in, mirroring antonia.py's identical safeguard.
    sku_token = sku.lower().replace(" ", "")
    # The SKU itself has no separator ("bal0163029gry"), but image filenames
    # insert an underscore between the style number and trailing color code
    # ("bal0163029_gry_00.jpg", confirmed live) — split at the SKU's last
    # digit so that boundary becomes an optional "_" in the match pattern.
    split = re.match(r"^(.*\d)([a-z]+)$", sku_token)
    sku_pattern = f"{re.escape(split.group(1))}_?{re.escape(split.group(2))}" if split else re.escape(sku_token)
    gallery_pattern = re.compile(
        rf'(?:src|data-src)="([^"]*images/zoom/{sku_pattern}_\d+[^"]*\.jpg[^"]*)"',
        re.IGNORECASE,
    )
    # The DOM <img> src carries a thumbnail-sizing query string (e.g.
    # "?sw=375&sh=516"); stripped so the stored URL points at the same
    # full-resolution original the JSON-LD's single "image" field uses.
    urls = (
        [urljoin(product_url, match.split("?", 1)[0]) for match in gallery_pattern.findall(html)]
        if sku_token
        else []
    )
    if not urls:
        image_data = json_product.get("image", [])
        fallback = image_data if isinstance(image_data, list) else [image_data] if image_data else []
        urls = [urljoin(product_url, str(url)) for url in fallback if url]
    return unique_normalized_urls(urls)
