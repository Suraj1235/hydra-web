"""Open each WebVoyager site's search page in a plain headless Chromium and report bot walls.

    python -m benchmarks.external.precheck --out DIR

No agent and no model: this backs the list of sites left out in subsets.py.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path

from playwright.async_api import async_playwright

PAGES = {
    "Allrecipes": "https://www.allrecipes.com/search?q=lasagna",
    "Amazon": "https://www.amazon.com/s?k=usb+cable",
    "Apple": "https://www.apple.com/us/search/iphone",
    "ArXiv": "https://arxiv.org/search/?query=quantum&searchtype=all",
    "BBC News": "https://www.bbc.co.uk/search?q=climate",
    "Booking": "https://www.booking.com/searchresults.html?ss=Paris",
    "Cambridge Dictionary": "https://dictionary.cambridge.org/dictionary/english/serendipity",
    "Coursera": "https://www.coursera.org/search?query=python",
    "ESPN": "https://www.espn.com/nba/standings",
    "GitHub": "https://github.com/search?q=browser&type=repositories",
    "Google Flights": "https://www.google.com/travel/flights?q=flights+from+boston+to+london",
    "Google Map": "https://www.google.com/maps/search/coffee+in+boston",
    "Google Search": "https://www.google.com/search?q=python",
    "Huggingface": "https://huggingface.co/models?search=bert",
    "Wolfram Alpha": "https://www.wolframalpha.com/input?i=2%2B2",
    "AssistantBench start (Bing)": "https://www.bing.com/search?q=weather+in+boston",
}


async def check(out: Path) -> None:
    out.mkdir(parents=True, exist_ok=True)
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        for site, url in PAGES.items():
            page = await browser.new_page(viewport={"width": 1280, "height": 800})
            row: dict[str, object] = {"site": site, "url": url}
            try:
                response = await page.goto(url, timeout=45_000, wait_until="domcontentloaded")
                await page.wait_for_timeout(8_000)
                body = " ".join((await page.inner_text("body")).split())
                row.update(status=response.status if response else None, chars=len(body), starts=body[:160])
                await page.screenshot(path=str(out / f"{site.split(' (')[0].replace(' ', '_')}.png"))
            except Exception as error:  # noqa: BLE001 - reported, the next site still runs
                row.update(error=f"{type(error).__name__}: {error}"[:200])
            await page.close()
            line = json.dumps(row)
            print(line[:250])
            with (out / "precheck.jsonl").open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        await browser.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    asyncio.run(check(parser.parse_args().out))


if __name__ == "__main__":
    main()
