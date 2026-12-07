from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterable
from datetime import datetime
from typing import Any

from buymafinder.core.models import Product, SizeStock, Source
from buymafinder.core.urls import normalize_url, unique_normalized_urls
from buymafinder.shops.base import ShopAdapter
from buymafinder.shops.common import ShopHTMLParser, normalize_whitespace

_LOGGER = logging.getLogger(__name__)

# labelsfashion.com is a standard Shopify storefront, structurally identical
# to thedoublef.com: every collection exposes its product list as clean JSON
# at "{collection_url}/products.json" (confirmed live), and every product
# has its own "{product_url}.json" endpoint with the full image gallery and
# variant list. Unlike thedoublef.com, that per-product JSON endpoint omits
# each variant's "available" flag (confirmed live: present on the collection
# endpoint's variants, absent here), so live stock/size data is instead read
# from the product page's own JSON-LD block, which does carry a per-variant
# schema.org Offer.availability.
_COLLECTION_PAGE_SIZE = 250

# Confirmed live: a variant's SKU is "{baseSku}-{size}" (e.g.
# "156936-EU40"), with no separator character consistent enough to split on
# generically (the base SKU itself can contain hyphens) — so the size is
# read from the JSON-LD variant's own "name" field instead, which is always
# "{product name} - {size}".
_VARIANT_NAME_SIZE = re.compile(r"\s-\s([^-]+)$")


def collection_json_url(list_url: str, page: int) -> str:
    base = list_url.rstrip("/")
    return f"{base}/products.json?limit={_COLLECTION_PAGE_SIZE}&page={page}"


# labelsfashion.com rate-limits collection-listing requests under sustained
# load (confirmed live: a batch run collecting ~12 brand collections
# back-to-back hit 429 on 4 of them, always the collection immediately
# following a source that had just finished a long run of product-detail
# page loads — the limiter's window is evidently shared across listing and
# product requests, not just repeat listing calls). A short wait-and-retry
# clears it reliably (confirmed live: the same URL succeeded on retry a few
# seconds later), so it's handled here rather than pushed onto every caller.
_RATE_LIMIT_RETRY_DELAYS_MS = (10_000, 20_000, 30_000)


def _fetch_collection_page(page: Any, url: str) -> tuple[Any, str]:
    response = page.goto(url, wait_until="domcontentloaded", timeout=60_000)
    body = page.inner_text("body")
    for delay_ms in _RATE_LIMIT_RETRY_DELAYS_MS:
        if response is not None and response.status != 429:
            break
        _LOGGER.warning("labelsfashion.com rate-limited %s; retrying in %dms", url, delay_ms)
        page.wait_for_timeout(delay_ms)
        response = page.goto(url, wait_until="domcontentloaded", timeout=60_000)
        body = page.inner_text("body")
    return response, body


def product_json_url(product_url: str) -> str:
    # Strips any query string first (e.g. the "?currency=EUR" _force_eur()
    # adds, which ends up in page.url after navigation) — appending ".json"
    # after a query string would produce a malformed path like
    # "...?currency=EUR.json" that 404s, silently degrading the image
    # gallery down to one photo per variant instead of the full set
    # (confirmed live: this exact regression happened once _force_eur() was
    # introduced).
    path = product_url.split("?", 1)[0].rstrip("/")
    return f"{path}.json"


def _force_eur(url: str) -> str:
    # labelsfashion.com's Shopify storefront auto-converts displayed prices
    # (and the JSON-LD's own priceCurrency/price fields) based on the
    # request's locale rather than staying in the shop's real EUR pricing
    # (confirmed live: the identical product page returned "priceCurrency":
    # "JPY" with a JPY-converted price under a Japanese Accept-Language,
    # vs "EUR" with the correct EUR price otherwise) — this previously went
    # unnoticed and produced a shop-wide "unsupported currency" pricing
    # failure across an entire collection run. Appending Shopify's own
    # "?currency=EUR" query param pins it to the real listed price
    # regardless of locale/session state.
    separator = "&" if "?" in url else "?"
    return f"{url}{separator}currency=EUR"


def _strip_currency_param(url: str) -> str:
    from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

    parsed = urlsplit(url)
    remaining = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True) if k != "currency"]
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(remaining), ""))


def _is_products_json(json_text: str) -> bool:
    """True only for a genuine Shopify products.json body (even an empty one).

    Distinguishes "this collection page has zero products" from "the
    request failed and returned something else" (e.g. an HTML error page),
    which would otherwise both parse down to an empty product list.
    """
    try:
        data = json.loads(json_text)
    except json.JSONDecodeError:
        return False
    return isinstance(data, dict) and isinstance(data.get("products"), list)


def parse_collection_json(json_text: str) -> list[dict[str, Any]]:
    try:
        data = json.loads(json_text)
    except json.JSONDecodeError:
        return []
    products = data.get("products") if isinstance(data, dict) else None
    return [item for item in products if isinstance(item, dict)] if isinstance(products, list) else []


def product_url_for_handle(handle: str) -> str:
    return f"https://labelsfashion.com/products/{handle}"


def _find_product_group_json_ld(scripts: list[str]) -> dict[str, Any]:
    # A dedicated lookup rather than shops.common.find_product_json_ld:
    # labelsfashion.com's own product page emits a top-level "@type":
    # "ProductGroup" (with each size as its own nested "hasVariant" Product
    # sub-object), not a plain "Product" the shared helper matches.
    for script in scripts:
        try:
            data = json.loads(script)
        except json.JSONDecodeError:
            continue
        candidates = data if isinstance(data, list) else data.get("@graph", [data]) if isinstance(data, dict) else []
        for candidate in candidates:
            if isinstance(candidate, dict) and candidate.get("@type") == "ProductGroup":
                return candidate
    return {}


def parse_product_detail_html(
    html: str,
    product_url: str,
    source: Source,
    collected_at: datetime | None = None,
    *,
    target_sku: str | None = None,
    product_json_text: str | None = None,
) -> Product:
    """Build a normalized shared Product from a labelsfashion.com product page.

    ``target_sku`` is accepted for interface parity with shops that expose
    multiple priced variants per URL; every size variant here shares one
    price, so it's unused. ``product_json_text`` is the separately-fetched
    "{product_url}.json" body, used only for its complete image gallery (the
    JSON-LD block only carries one representative image per size).
    """
    del target_sku
    parser = ShopHTMLParser()
    parser.feed(html)
    json_group = _find_product_group_json_ld(parser.scripts)

    title = normalize_whitespace(str(json_group.get("name", "")) or parser.metadata.get("og:title", ""))
    brand_value = json_group.get("brand")
    brand = normalize_whitespace(
        brand_value.get("name", "") if isinstance(brand_value, dict) else str(brand_value or "")
    )
    description = _description_from_html(json_group.get("description", ""), _materials_from_html(html))

    variants = json_group.get("hasVariant", [])
    if not isinstance(variants, list):
        variants = []
    sizes, in_stock, currency, price = _variant_details(variants, title)

    sku = _group_sku(json_group, variants)
    image_urls = _image_urls(json_group, variants, product_json_text)

    return Product(
        shop_code=source.shop_code,
        shop_name=source.shop_name,
        target=source.target,
        category=source.category,
        brand=brand,
        name=title,
        product_url=normalize_url(product_url),
        currency=currency,
        regular_price=price,
        sale_price=None,
        sku=sku,
        color=_color_from_html(html),
        sizes=sizes,
        description=description,
        image_urls=image_urls,
        in_stock=in_stock,
        collected_at=collected_at or datetime.now(),
    )


class LabelsFashionAdapter(ShopAdapter):
    """Collect labelsfashion.com products via its Shopify collection/product JSON."""

    code = "labelsfashion"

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
            links: list[str] = []
            for page_number in range(1, self.max_pages_per_source + 1):
                url = collection_json_url(source.list_url, page_number)
                response, body = _fetch_collection_page(page, url)
                # Same reasoning as thedoublef.py: a failed request can
                # render an HTML error page that parses down to the same
                # empty list a genuinely-exhausted last page would, so it's
                # only distinguished by checking the response shape
                # explicitly. Only the first page raises; a later page
                # failing just stops the source rather than losing what was
                # already collected.
                ok_status = response is not None and response.ok
                valid_json = _is_products_json(body)
                if page_number == 1 and not (ok_status and valid_json):
                    raise RuntimeError(
                        f"labelsfashion.com collection request did not return valid product JSON: {url} "
                        f"(status={response.status if response else 'no response'})"
                    )
                if not (ok_status and valid_json):
                    break
                items = parse_collection_json(body)
                links.extend(product_url_for_handle(item["handle"]) for item in items if item.get("handle"))
                if self.max_links_per_source is not None and len(links) >= self.max_links_per_source:
                    break
                if len(items) < _COLLECTION_PAGE_SIZE:
                    break
            links = unique_normalized_urls(links)
            if self.max_links_per_source is not None:
                links = links[: self.max_links_per_source]
            return links
        finally:
            page.close()

    def collect_product_detail(self, product_url: str, source: Source, browser: Any) -> Product:
        page = browser.new_page()
        try:
            page.goto(_force_eur(product_url), wait_until="domcontentloaded", timeout=60_000)
            page.locator("body").wait_for(state="attached", timeout=20_000)
            html = page.content()
            # page.url carries the "?currency=EUR" query param this method
            # added; stripped back out before it leaks into the product's
            # stored canonical product_url (and from there into duplicate-
            # detection identity checks against future re-scrapes that
            # don't happen to add the same query string). Any other query
            # param Shopify's own redirect might add (e.g. "variant=...")
            # is left untouched.
            final_url = _strip_currency_param(page.url)

            # Cheap follow-up JSON request on the same page/tab for the full
            # image gallery (see module docstring); a missing/broken
            # response here degrades gracefully to the JSON-LD's one image
            # per variant rather than failing the whole product.
            product_json_text: str | None = None
            try:
                json_response = page.goto(
                    product_json_url(final_url), wait_until="domcontentloaded", timeout=30_000
                )
                if json_response is not None and json_response.ok:
                    body = page.inner_text("body")
                    if _is_valid_product_json(body):
                        product_json_text = body
            except Exception:
                _LOGGER.warning("Could not fetch product JSON for image gallery: %s", final_url)

            return parse_product_detail_html(
                html, final_url, source, product_json_text=product_json_text
            )
        finally:
            page.close()


def _is_valid_product_json(json_text: str) -> bool:
    try:
        data = json.loads(json_text)
    except json.JSONDecodeError:
        return False
    return isinstance(data, dict) and isinstance(data.get("product"), dict)


def _description_from_html(raw_description: str, materials: str = "") -> str:
    # labelsfashion.com's JSON-LD "description" is the product's body_html
    # with tags stripped server-side already (confirmed live: plain text,
    # paragraphs separated by blank lines, one feature per line) — no
    # secondary HTML parsing needed here, just normalizing it into the same
    # "leading sentence• bullet• bullet" shape _clean_source_description()
    # already expects from thedoublef.com, so the existing translation
    # dictionaries apply equally to this shop's data.
    lines = [line.strip() for line in raw_description.splitlines() if line.strip()]
    if materials:
        lines.extend(materials.splitlines())
    if not lines:
        return ""
    leading, bullets = lines[0], lines[1:]
    return "• ".join([leading, *bullets]) if bullets else leading


# The JSON-LD "description" never carries the page's own "Materials:" line
# (confirmed live: a Stone Island down jacket's JSON-LD description ends at
# the feature bullets, while the rendered page separately shows "Padding:
# 80% Duck Down, 20% Feather" via a `metafield-multi_line_text_field` span)
# — that composition breakdown is a Japanese legal-labeling requirement for
# down products (家庭用品品質表示法) that a buyer flagged missing from a
# drafted listing, so it's scraped here from the raw product-page HTML
# instead and appended as extra description lines.
_MATERIALS_SPAN_PATTERN = re.compile(
    r"<strong>\s*Materials:\s*</strong>\s*<span[^>]*>(.*?)</span>", re.IGNORECASE | re.DOTALL
)


def _materials_from_html(html: str) -> str:
    match = _MATERIALS_SPAN_PATTERN.search(html)
    if not match:
        return ""
    import html as html_module

    raw = re.sub(r"<br\s*/?>", "\n", match.group(1))
    raw = re.sub(r"<[^>]+>", "", raw)
    lines = [normalize_whitespace(html_module.unescape(line)) for line in raw.splitlines()]
    return "\n".join(line for line in lines if line)


# Sits in the same <rte-formatter> paragraph as "Materials:" (see above),
# right after it: "...</span><br/><strong>Color:</strong> BLACK</p>". This
# is the shop's own authoritative stated color and was previously left
# uncaptured entirely — Product.color stayed "" for every labelsfashion.com
# item — so classify_color() had nothing but the source name/description to
# scan, and fell through to 色指定なし whenever neither happened to mention
# a color word (confirmed live: a "Trousers" item with a color-free
# description was left unspecified despite the page's own text stating
# "Color: BLACK").
_COLOR_STRONG_PATTERN = re.compile(r"<strong>\s*Color:\s*</strong>\s*([^<]+)", re.IGNORECASE)


def _color_from_html(html: str) -> str:
    match = _COLOR_STRONG_PATTERN.search(html)
    if not match:
        return ""
    import html as html_module

    return normalize_whitespace(html_module.unescape(match.group(1)))


def _variant_details(
    variants: list[dict[str, Any]], product_title: str
) -> tuple[list[SizeStock], bool | None, str, Any]:
    from decimal import Decimal, InvalidOperation

    sizes: list[SizeStock] = []
    seen: set[str] = set()
    currency = ""
    price: Decimal | None = None
    for variant in variants:
        if not isinstance(variant, dict):
            continue
        name = normalize_whitespace(str(variant.get("name", "")))
        match = _VARIANT_NAME_SIZE.search(name)
        size = match.group(1).strip() if match else name.removeprefix(product_title).strip(" -")
        if not size or size in seen:
            continue
        seen.add(size)
        offer = variant.get("offers", {})
        if not isinstance(offer, dict):
            offer = {}
        availability = str(offer.get("availability", "")).lower()
        sizes.append(SizeStock(size=size, in_stock="outofstock" not in availability))
        if not currency:
            currency = str(offer.get("priceCurrency") or "")
        if price is None and offer.get("price") not in (None, ""):
            try:
                price = Decimal(str(offer["price"]))
            except InvalidOperation:
                pass
    in_stock = any(item.in_stock for item in sizes) if sizes else None
    return sizes, in_stock, currency or "EUR", price


def _group_sku(json_group: dict[str, Any], variants: list[dict[str, Any]]) -> str:
    group_id = str(json_group.get("productGroupID", ""))
    if group_id:
        return group_id
    # Falls back to the first variant's own SKU with its trailing size
    # segment removed, mirroring thedoublef.py's approach, in case a future
    # page is ever missing productGroupID.
    for variant in variants:
        if not isinstance(variant, dict):
            continue
        sku = normalize_whitespace(str(variant.get("sku", "")))
        if sku:
            return re.sub(r"-[^-]+$", "", sku)
    return ""


def _image_urls(
    json_group: dict[str, Any], variants: list[dict[str, Any]], product_json_text: str | None
) -> list[str]:
    if product_json_text:
        try:
            data = json.loads(product_json_text)
        except json.JSONDecodeError:
            data = {}
        product = data.get("product", {}) if isinstance(data, dict) else {}
        images = product.get("images", []) if isinstance(product, dict) else []
        urls = [img.get("src", "") for img in images if isinstance(img, dict) and img.get("src")]
        urls = unique_normalized_urls(url for url in urls if url)
        if urls:
            return urls
    # Fallback: one image per size variant from the JSON-LD block itself
    # (all identical in practice, since this site has no color variants),
    # used only if the product JSON request above failed outright.
    fallback = []
    for variant in variants:
        if isinstance(variant, dict) and variant.get("image"):
            fallback.append(str(variant["image"]))
    return unique_normalized_urls(fallback)
