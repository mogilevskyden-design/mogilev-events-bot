"""On-demand screenshots of the Megamag interactive seat map."""
from __future__ import annotations

import logging
import re

import aiohttp
from playwright.async_api import async_playwright

from parsers.seats import widget_url

log = logging.getLogger(__name__)

WIDGET_RE = re.compile(
    r"(?:https?://)?(?:api|old)\.megamag\.by/(?:widget/)?seance\.php\?[^#]*?\bid=(\d+)"
)

PROXY_HOST = "https://api-megamag-by.translate.goog"
PROXY_BASE = f"{PROXY_HOST}/widget/"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                  "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122 Safari/537.36",
}


def _widget_view_urls(url: str) -> list[str]:
    """Return view URLs for a Megamag seance, proxied first when needed.

    Direct api.megamag.by is blocked from many hosting IPs, while the
    translate.goog mirror renders the same server-side seat map.
    """
    match = WIDGET_RE.search(url)
    if match:
        url = widget_url(match.group(1))
    if "api.megamag.by" not in url:
        return [url]
    proxy = url.replace("https://api.megamag.by/", f"{PROXY_HOST}/")
    separator = "&" if "?" in proxy else "?"
    proxy = f"{proxy}{separator}_x_tr_sl=ru&_x_tr_tl=en&_x_tr_hl=en"
    return [proxy, url]


def _decode(raw: bytes) -> str:
    for encoding in ("utf-8", "cp1251"):
        try:
            text = raw.decode(encoding)
        except UnicodeDecodeError:
            continue
        return text
    return raw.decode("utf-8", errors="replace")


def _prepare_widget_html(text: str) -> str:
    """Turn the fetched widget into a static page that can be shot offline.

    The hall is rendered server-side, so the browser only needs the CSS.
    Google's translation scripts and Angular's ``ng-cloak`` would hide it,
    and relative asset URLs must point at the proxy that mirrored the page.
    """
    text = re.sub(
        r"<base[^>]*>", f'<base href="{PROXY_BASE}">',
        text, count=1, flags=re.I,
    )
    text = re.sub(r"(?is)<script\b[^>]*>.*?</script>", "", text)
    text = re.sub(r"(?i)<script\b[^>]*/>", "", text)
    return text.replace("ng-cloak", "")


async def _megamag_html(url: str) -> str | None:
    match = WIDGET_RE.search(url)
    if not match:
        return None
    direct = widget_url(match.group(1))
    proxy = direct.replace("https://api.megamag.by/", f"{PROXY_HOST}/")
    proxy += "&_x_tr_sl=ru&_x_tr_tl=en&_x_tr_hl=en"

    for candidate in (proxy, direct):
        try:
            async with aiohttp.ClientSession() as http:
                async with http.get(
                    candidate, headers=HEADERS,
                    timeout=aiohttp.ClientTimeout(total=30),
                ) as response:
                    if response.status != 200:
                        continue
                    raw = await response.read()
            text = _decode(raw)
            if "hall__places-item" not in text:
                continue
            return _prepare_widget_html(text)
        except Exception as exc:
            log.debug("Не получили HTML схемы зала %s: %s", candidate, exc)
    return None


async def _render_megamag(url: str) -> bytes | None:
    """Render the server-side hall HTML locally, bypassing the blocked API."""
    html = await _megamag_html(url)
    if not html:
        return None
    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            page = await browser.new_page(viewport={"width": 1280, "height": 900})
            try:
                await page.set_content(html, wait_until="load", timeout=45000)
                await page.wait_for_selector(
                    ".hall__places-item", state="attached", timeout=15000
                )
                await page.wait_for_timeout(1200)
                hall = page.locator(".hall").first
                if await hall.count():
                    return await hall.screenshot(type="png")
                return await page.screenshot(full_page=True, type="png")
            finally:
                await browser.close()
    except Exception as exc:
        log.warning("Не отрисовали схему зала %s: %s", url, exc)
        return None


async def grab_seat_screenshot(url: str) -> bytes | None:
    """Return a PNG of the seat map, or ``None`` if it cannot be rendered."""
    if WIDGET_RE.search(url):
        return await _render_megamag(url)
    for candidate in _widget_view_urls(url):
        data = await _grab_one(candidate)
        if data:
            return data
    return None


async def _grab_one(url: str) -> bytes | None:
    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            page = await browser.new_page(
                viewport={"width": 1280, "height": 800},
                device_scale_factor=1,
            )
            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=40000)
                if "starcinema.by" in url:
                    try:
                        await page.get_by_text("Принять все", exact=False).first.click(timeout=3000)
                    except Exception:
                        pass
                    try:
                        await page.get_by_text("Выбрать сеанс", exact=False).first.click(timeout=6000)
                    except Exception:
                        pass
                    frag = url.split("#")[-1]
                    clicked = False
                    if "|" in frag:
                        wanted_date, wanted_time = frag.split("|", 1)
                        try:
                            date_node = page.get_by_text(wanted_date, exact=True).first
                            block = date_node.locator("xpath=../..")
                            await block.get_by_text(wanted_time, exact=True).first.click(timeout=6000)
                            clicked = True
                        except Exception:
                            pass
                    if not clicked:
                        for node in await page.get_by_text(re.compile(r"\d{2}:\d{2}")).all():
                            try:
                                if not await node.is_enabled():
                                    continue
                                await node.click(timeout=2000)
                                clicked = True
                                break
                            except Exception:
                                continue
                    try:
                        await page.get_by_text("Мне больше", exact=False).first.click(timeout=3000)
                    except Exception:
                        pass
                    try:
                        await page.get_by_text("Продолжить", exact=True).first.click(timeout=3000)
                    except Exception:
                        pass
                    for needle in ("Выберите места", "К оплате", "Кинозал"):
                        try:
                            await page.wait_for_selector(f"text={needle}", timeout=8000)
                            break
                        except Exception:
                            continue
                else:
                    await page.wait_for_selector("text=Выберите места", timeout=25000)
                await page.wait_for_timeout(1200)
                # Megamag lays the hall out at ~8000 px and scales it down with
                # CSS.  A full-page shot is mostly blank; the visible .hall
                # block holds the whole seat map, legend and hall name.
                try:
                    hall = page.locator(".hall").first
                    if await hall.count() and await hall.is_visible():
                        return await hall.screenshot(type="png")
                except Exception as exc:
                    log.debug("Скрин .hall не вышел, снимаем всю страницу: %s", exc)
                return await page.screenshot(full_page=True, type="png")
            finally:
                await browser.close()
    except Exception as exc:
        log.warning("Не удалось сделать скрин схемы зала %s: %s", url, exc)
        return None
