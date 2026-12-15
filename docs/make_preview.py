"""Capture the actual read-only viewer. Install .[docs] and Playwright Chromium first."""
from __future__ import annotations

import argparse
from pathlib import Path
from threading import Thread

from playwright.sync_api import expect, sync_playwright

from ctxmap import ui


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path("."))
    parser.add_argument("--out", type=Path, default=Path("docs"))
    parser.add_argument("--max-nodes", type=int, default=ui.MAX_NODES)
    parser.add_argument("--spotlight", default="focus_payload")
    parser.add_argument("--channel", help="Use an installed browser, e.g. chrome")
    args = parser.parse_args()
    if not ui.db_path(args.root).is_file():
        parser.error(f"run ctxmap index --root {args.root} first")
    args.out.mkdir(parents=True, exist_ok=True)
    with ui.make_server(args.root, port=0) as server, sync_playwright() as pw:
        browser = pw.chromium.launch(channel=args.channel)
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            page = browser.new_page(viewport={"width": 1440, "height": 880}, device_scale_factor=1.5)
            page.route("**/api/graph?*", lambda route: route.continue_(
                url=f"{route.request.url}&max_nodes={args.max_nodes}"))
            page.goto(f"http://127.0.0.1:{server.server_port}/")
            expect(page.locator(".copy")).to_be_visible()
            page.screenshot(path=args.out / "preview-graph.png")
            search = page.locator("#q")
            search.fill(args.spotlight)
            search.press("Enter")
            expect(page.locator(".title")).to_have_text(args.spotlight)
            search.blur()
            page.screenshot(path=args.out / "preview-spotlight.png")
        finally:
            server.shutdown()
            browser.close()


if __name__ == "__main__":
    main()
