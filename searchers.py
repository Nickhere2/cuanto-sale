import asyncio
import html as html_lib
import json
import re
from typing import Any, Dict, List, Optional
from urllib.parse import quote, urlparse

import httpx

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "es-AR,es;q=0.9",
}

VTEX_STORES = [
    {"name": "Carrefour", "base": "https://www.carrefour.com.ar", "shipping_note": "Envío a confirmar / Retiro gratis"},
    {"name": "Disco", "base": "https://www.disco.com.ar", "shipping_note": "Envío a confirmar / Retiro gratis"},
    {"name": "Cordiez", "base": "https://www.cordiez.com.ar", "shipping_note": "Envío Córdoba a confirmar"},
    {"name": "Jumbo", "base": "https://www.jumbo.com.ar", "shipping_note": "Envío a confirmar / Retiro gratis"},
    {"name": "Vea", "base": "https://www.vea.com.ar", "shipping_note": "Envío a confirmar / Retiro gratis"},
    {"name": "MásOnline", "base": "https://www.masonline.com.ar", "shipping_note": "Envío a confirmar / Retiro gratis"},
    {"name": "Farmacity", "base": "https://www.farmacity.com", "shipping_note": "Envío a confirmar / Retiro gratis"},
]


def _parse_price_text(text: str) -> Optional[float]:
    if not text:
        return None
    cleaned = re.sub(r"[^\d.,]", "", text)
    if not cleaned:
        return None
    if "," in cleaned and "." in cleaned:
        if cleaned.rfind(",") > cleaned.rfind("."):
            cleaned = cleaned.replace(".", "").replace(",", ".")
        else:
            cleaned = cleaned.replace(",", "")
    elif "." in cleaned:
        parts = cleaned.split(".")
        if len(parts[-1]) == 3:
            cleaned = cleaned.replace(".", "")
    elif "," in cleaned:
        parts = cleaned.split(",")
        if len(parts[-1]) == 2:
            cleaned = cleaned.replace(",", ".")
        else:
            cleaned = cleaned.replace(",", "")
    try:
        val = float(cleaned)
        return val if val > 0 else None
    except ValueError:
        return None


def _parse_shipping_text(text: str) -> tuple[Optional[float], str]:
    if not text:
        return None, "confirm"
    low = text.lower()
    if "gratis" in low or "free" in low or "sin cargo" in low:
        return 0.0, "free"
    m = re.search(r"\$\s*([\d.,]+)", text)
    if m:
        cost = _parse_price_text(m.group(1))
        if cost is not None:
            return cost, "known"
    return None, "confirm"


def _clean_product_title_for_search(raw_title: str) -> str:
    cleaned = html_lib.unescape(raw_title or "").strip()
    # Strip common store suffixes
    cleaned = re.split(r"\s*[|\-–—]\s*(?:MercadoLibre|Mercado Libre|Carrefour|Disco|Cordiez|Jumbo|Vea|MásOnline|Farmacity|Frávega|Tienda).*$", cleaned, flags=re.IGNORECASE)[0]
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    # Keep first ~8 meaningful words for broad cross-store matching
    words = cleaned.split()
    return " ".join(words[:8]) if len(words) > 8 else cleaned


async def extract_product_from_url(url: str) -> Dict[str, Any]:
    """Fetch a product page URL and extract its title + reference price."""
    title = ""
    ref_price: Optional[float] = None
    domain = urlparse(url).netloc.replace("www.", "")

    async with httpx.AsyncClient(follow_redirects=True) as client:
        try:
            r = await client.get(url, headers=DEFAULT_HEADERS, timeout=10.0)
            body = r.text if r.status_code == 200 else ""
        except Exception:
            body = ""

    if body:
        og_t = re.search(r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']+)["\']', body, re.I)
        if not og_t:
            og_t = re.search(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:title["\']', body, re.I)
        if og_t:
            title = og_t.group(1)
        else:
            t_tag = re.search(r"<title[^>]*>(.*?)</title>", body, re.I | re.S)
            if t_tag:
                title = t_tag.group(1)

        # Try meta price or JSON-LD price
        og_p = re.search(r'<meta[^>]+property=["\'](?:product:price:amount|og:price:amount)["\'][^>]+content=["\']([^"\']+)["\']', body, re.I)
        if og_p:
            ref_price = _parse_price_text(og_p.group(1))
        if ref_price is None:
            ld_p = re.search(r'"price"\s*:\s*"?([\d.,]+)"?', body)
            if ld_p:
                ref_price = _parse_price_text(ld_p.group(1))

    # Fallback with Playwright if page blocked raw HTTP (e.g. MercadoLibre)
    if not title or len(title.strip()) < 4:
        try:
            from playwright.async_api import async_playwright  # type: ignore

            async with async_playwright() as p:
                browser = await p.chromium.launch(headless=True)
                page = await browser.new_page(user_agent=DEFAULT_HEADERS["User-Agent"], locale="es-AR")
                await page.goto(url, wait_until="domcontentloaded", timeout=12000)
                await page.wait_for_timeout(1000)
                data = await page.evaluate(
                    """() => {
                        const h1 = document.querySelector('h1');
                        const pr = document.querySelector('.andes-money-amount__fraction, [itemprop="price"]');
                        return {
                            title: (h1 ? h1.innerText : document.title) || '',
                            price: pr ? (pr.getAttribute('content') || pr.innerText) : ''
                        };
                    }"""
                )
                await browser.close()
                if data.get("title"):
                    title = data["title"]
                if not ref_price and data.get("price"):
                    ref_price = _parse_price_text(data["price"])
        except Exception:
            pass

    clean_query = _clean_product_title_for_search(title) or domain
    return {
        "source_url": url,
        "source_store": domain,
        "raw_title": html_lib.unescape(title).strip(),
        "clean_query": clean_query,
        "ref_price": ref_price,
    }


async def search_vtex_store(
    client: httpx.AsyncClient,
    store_cfg: Dict[str, str],
    query: str,
    limit: int = 6,
) -> List[Dict[str, Any]]:
    q_enc = quote(query.strip())
    url = f"{store_cfg['base']}/api/catalog_system/pub/products/search/{q_enc}?_from=0&_to={limit - 1}"
    results: List[Dict[str, Any]] = []
    try:
        resp = await client.get(url, headers=DEFAULT_HEADERS, timeout=10.0)
        if resp.status_code not in (200, 206):
            return []
        data = resp.json()
        if not isinstance(data, list):
            return []
        for prod in data:
            items = prod.get("items") or []
            if not items:
                continue
            item = items[0]
            sellers = item.get("sellers") or []
            if not sellers:
                continue
            offer = sellers[0].get("commertialOffer") or {}
            price = float(offer.get("Price") or 0)
            list_price = float(offer.get("ListPrice") or 0)
            available = bool(offer.get("IsAvailable", True))
            if price <= 0 or not available:
                continue

            promo_badge = None
            teasers = offer.get("PromotionTeasers") or []
            if teasers and isinstance(teasers, list):
                promo_badge = teasers[0].get("Name")
            elif list_price > price * 1.03:
                disc = round(((list_price - price) / list_price) * 100)
                promo_badge = f"-{disc}% OFF"

            images = item.get("images") or []
            img_url = images[0].get("imageUrl") if images else None
            link = prod.get("link") or ""
            if link and not link.startswith("http"):
                link = store_cfg["base"] + link
            results.append(
                {
                    "title": prod.get("productName") or item.get("nameComplete") or query,
                    "price": price,
                    "list_price": list_price if list_price > price else None,
                    "promo_badge": promo_badge,
                    "shipping_cost": None,
                    "shipping_status": "confirm",
                    "shipping_text": store_cfg["shipping_note"],
                    "store": store_cfg["name"],
                    "store_type": "Conocida",
                    "url": link,
                    "image": img_url,
                }
            )
    except Exception:
        return []
    return results


async def search_frioteka(
    client: httpx.AsyncClient,
    query: str,
    limit: int = 6,
) -> List[Dict[str, Any]]:
    url = f"https://frioteka.com.ar/?s={quote(query.strip())}&post_type=product"
    results: List[Dict[str, Any]] = []
    try:
        resp = await client.get(url, headers=DEFAULT_HEADERS, timeout=10.0)
        if resp.status_code != 200:
            return []
        blocks = re.findall(r'<li[^>]+class="[^"]*product[^"]*"[^>]*>(.*?)</li>', resp.text, re.S | re.I)
        for blk in blocks[:limit]:
            link_m = re.search(r'<a[^>]+href="([^"]+)"[^>]*>', blk, re.I)
            title_m = re.search(r'<h2[^>]*>(.*?)</h2>', blk, re.S | re.I)
            price_m = re.search(r'<span[^>]*class="[^"]*woocommerce-Price-amount[^"]*"[^>]*>(.*?)</span>', blk, re.S | re.I)
            img_m = re.search(r'<img[^>]+src="([^"]+)"', blk, re.I)
            if not (link_m and title_m and price_m):
                continue
            title = html_lib.unescape(re.sub(r"<[^>]+>", "", title_m.group(1))).strip()
            price_raw = html_lib.unescape(re.sub(r"<[^>]+>", "", price_m.group(1))).strip()
            price = _parse_price_text(price_raw)
            if not title or not price:
                continue
            results.append(
                {
                    "title": title,
                    "price": price,
                    "list_price": None,
                    "promo_badge": None,
                    "shipping_cost": None,
                    "shipping_status": "confirm",
                    "shipping_text": "Envío Córdoba a confirmar",
                    "store": "Frioteka",
                    "store_type": "Conocida",
                    "url": link_m.group(1),
                    "image": img_m.group(1) if img_m else None,
                }
            )
    except Exception:
        return []
    return results


async def search_serper_shopping(
    client: httpx.AsyncClient,
    query: str,
    serper_api_key: str,
    limit: int = 15,
) -> List[Dict[str, Any]]:
    if not serper_api_key:
        return []
    results: List[Dict[str, Any]] = []
    try:
        resp = await client.post(
            "https://google.serper.dev/shopping",
            headers={"X-API-KEY": serper_api_key, "Content-Type": "application/json"},
            json={"q": query, "gl": "ar", "hl": "es", "num": limit},
            timeout=12.0,
        )
        if resp.status_code != 200:
            return []
        data = resp.json()
        known_names = (
            "mercadolibre", "mercado libre", "carrefour", "disco", "cordiez",
            "jumbo", "vea", "masonline", "changomas", "farmacity", "fravega", "musimundo", "frioteka",
        )
        for item in data.get("shopping", []):
            price = _parse_price_text(str(item.get("price", "")))
            if not price:
                continue
            delivery = str(item.get("delivery") or "")
            ship_cost, ship_status = _parse_shipping_text(delivery)
            source = str(item.get("source") or "Web Externa")
            is_known = any(k in source.lower() for k in known_names)
            results.append(
                {
                    "title": str(item.get("title") or query),
                    "price": price,
                    "list_price": None,
                    "promo_badge": None,
                    "shipping_cost": ship_cost,
                    "shipping_status": ship_status,
                    "shipping_text": delivery or "Envío a confirmar",
                    "store": source,
                    "store_type": "Conocida" if is_known else "Web Externa",
                    "url": str(item.get("link") or ""),
                    "image": item.get("imageUrl"),
                }
            )
    except Exception:
        return []
    return results


async def search_mercadolibre_playwright(query: str, limit: int = 8) -> List[Dict[str, Any]]:
    results: List[Dict[str, Any]] = []
    try:
        from playwright.async_api import async_playwright  # type: ignore

        slug = quote(query.strip().replace(" ", "-"))
        url = f"https://listado.mercadolibre.com.ar/{slug}_OrderId_PRICE_NoIndex_True"

        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            context = await browser.new_context(
                user_agent=DEFAULT_HEADERS["User-Agent"],
                locale="es-AR",
            )
            page = await context.new_page()
            await page.goto(url, wait_until="domcontentloaded", timeout=12000)
            await page.wait_for_timeout(1200)

            cards = await page.eval_on_selector_all(
                "li.ui-search-layout__item, div.poly-card",
                """(els) => els.slice(0, 10).map(el => {
                    const titleEl = el.querySelector('a.poly-component__title, h2.ui-search-item__title, a.ui-search-link');
                    const priceEl = el.querySelector('.andes-money-amount__fraction');
                    const shipEl = el.querySelector('.poly-component__shipping, .ui-search-item__shipping');
                    const imgEl = el.querySelector('img');
                    return {
                        title: titleEl ? titleEl.innerText.trim() : '',
                        url: titleEl && titleEl.href ? titleEl.href : '',
                        priceText: priceEl ? priceEl.innerText.trim() : '',
                        shipText: shipEl ? shipEl.innerText.trim() : '',
                        image: imgEl ? (imgEl.getAttribute('data-src') || imgEl.src || '') : ''
                    };
                })""",
            )
            await browser.close()

            seen_urls = set()
            for c in cards:
                if not c.get("title") or not c.get("priceText") or not c.get("url"):
                    continue
                if c["url"] in seen_urls:
                    continue
                seen_urls.add(c["url"])
                price = _parse_price_text(c["priceText"])
                if not price:
                    continue
                ship_text = c.get("shipText") or ""
                ship_cost, ship_status = _parse_shipping_text(ship_text)
                results.append(
                    {
                        "title": c["title"],
                        "price": price,
                        "list_price": None,
                        "promo_badge": None,
                        "shipping_cost": ship_cost,
                        "shipping_status": ship_status,
                        "shipping_text": ship_text or "Envío ML a confirmar",
                        "store": "MercadoLibre",
                        "store_type": "Conocida",
                        "url": c["url"],
                        "image": c.get("image") or None,
                    }
                )
                if len(results) >= limit:
                    break
    except Exception:
        return []
    return results


async def run_all_searches(
    query: str,
    scope: str = "all",
    serper_api_key: Optional[str] = None,
    include_ml_browser: bool = True,
) -> List[Dict[str, Any]]:
    async with httpx.AsyncClient(follow_redirects=True) as client:
        tasks = [search_vtex_store(client, cfg, query) for cfg in VTEX_STORES]
        tasks.append(search_frioteka(client, query))
        if scope == "all" and serper_api_key:
            tasks.append(search_serper_shopping(client, query, serper_api_key))
        if include_ml_browser:
            tasks.append(search_mercadolibre_playwright(query))

        batches = await asyncio.gather(*tasks, return_exceptions=True)

    merged: List[Dict[str, Any]] = []
    seen = set()
    for batch in batches:
        if isinstance(batch, Exception) or not isinstance(batch, list):
            continue
        for item in batch:
            key = (item["store"].lower(), item["title"].lower()[:60], item["price"])
            if key in seen:
                continue
            seen.add(key)
            merged.append(item)
    return merged
