"""On-demand screenshots of the Megamag interactive seat map."""
from __future__ import annotations

import io
import logging
import re

from PIL import Image
from playwright.async_api import async_playwright

log = logging.getLogger(__name__)


def combine_images(first: bytes, second: bytes, width: int = 1000) -> bytes:
    """Stack the poster above the seat map — one image, one Telegram message."""
    images = [Image.open(io.BytesIO(data)).convert("RGB") for data in (first, second)]
    fitted = []
    for img in images:
        height = max(1, int(img.height * width / img.width))
        fitted.append(img.resize((width, height), Image.Resampling.LANCZOS))
    gap = 12
    canvas = Image.new(
        "RGB", (width, sum(i.height for i in fitted) + gap), (255, 255, 255),
    )
    y = 0
    for img in fitted:
        canvas.paste(img, (0, y))
        y += img.height + gap
    buf = io.BytesIO()
    canvas.save(buf, "JPEG", quality=88)
    return buf.getvalue()


async def grab_seat_screenshot(url: str) -> bytes | None:
    """Open the seat widget in headless Chromium and return a PNG screenshot."""
    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            page = await browser.new_page(
                viewport={"width": 1280, "height": 800},
                device_scale_factor=1,
            )
            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=30000)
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
                return await page.screenshot(full_page=True, type="png")
            finally:
                await browser.close()
    except Exception as exc:
        log.warning("Не удалось сделать скрин схемы зала %s: %s", url, exc)
        return None
