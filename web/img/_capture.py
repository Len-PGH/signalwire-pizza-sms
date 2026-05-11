"""One-off Playwright script: capture the Gino's admin panel.

Run inside the official Playwright Python image, with the output dir
mounted at /out:

    docker run --rm \
      -v $(pwd):/work -w /work \
      mcr.microsoft.com/playwright/python:v1.49.0-noble \
      python3 _capture.py

Each screenshot is saved as a PNG into the same directory as this script.
"""
import os
import asyncio
from pathlib import Path

from playwright.async_api import async_playwright

URL  = os.environ.get("ADMIN_URL", "https://pizza-sms.example.com/admin")
USER = os.environ.get("ADMIN_USER", "admin")
PASS = os.environ.get("ADMIN_PASSWORD", "")  # required; export before running
OUT  = Path(__file__).parent.parent

VIEWPORT = {"width": 1100, "height": 900}


async def shoot(page, name):
    target = OUT / f"admin-{name}.png"
    await page.screenshot(path=str(target), full_page=True)
    print(f"wrote {target.name} ({target.stat().st_size} b)")


async def main():
    async with async_playwright() as p:
        browser = await p.chromium.launch()
        ctx = await browser.new_context(
            viewport=VIEWPORT,
            http_credentials={"username": USER, "password": PASS},
            color_scheme="dark",
        )
        page = await ctx.new_page()
        await page.goto(URL, wait_until="networkidle")

        # ---- Menu tab (default)
        await page.wait_for_selector("#menu-table tbody tr")
        await shoot(page, "menu")

        # ---- Promo codes tab
        await page.click('button[data-tab="promos"]')
        await page.wait_for_selector("#promo-table tbody tr", timeout=5000)
        await shoot(page, "promos")

        # ---- Templates tab
        await page.click('button[data-tab="templates"]')
        await page.wait_for_selector("#templates-list textarea", timeout=5000)
        await shoot(page, "templates")

        # ---- Settings tab
        await page.click('button[data-tab="settings"]')
        await page.wait_for_selector("#settings-list input", timeout=5000)
        await shoot(page, "settings")

        # ---- Pricing-rules modal (open from the first menu row)
        await page.click('button[data-tab="menu"]')
        await page.wait_for_selector("#menu-table tbody tr")
        # The "Rules" button is the 2nd btn in each row's actions cell.
        await page.evaluate("""
            const tr = document.querySelector('#menu-table tbody tr');
            const buttons = tr.querySelectorAll('button.btn');
            // [Save, Rules, Del]
            buttons[1].click();
        """)
        await page.wait_for_selector("#rules-modal.show", timeout=5000)
        # Give the modal a moment to render its rows
        await page.wait_for_timeout(400)
        await shoot(page, "rules-modal")

        await browser.close()


if __name__ == "__main__":
    asyncio.run(main())
