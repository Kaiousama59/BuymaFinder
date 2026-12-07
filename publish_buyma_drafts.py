from __future__ import annotations

import argparse
import logging
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

from buymafinder.services.buyma_draft_filler import BuymaDraftError, list_buyma_draft_source_urls, publish_buyma_draft
from buymafinder.services.listing_batch import (
    discover_batch_items,
    discover_queued_batch_items,
    load_completed_keys,
    save_completed_keys,
)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Publish already-saved BUYMA drafts, making them live, public, purchasable listings."
    )
    parser.add_argument("package_root", type=Path, help="Folder containing prepared listing package folders")
    parser.add_argument(
        "--publish",
        action="store_true",
        help="Required safety flag: this command makes listings publicly live, unlike fill_buyma_drafts.py",
    )
    parser.add_argument("--limit", type=int, default=5, help="Maximum drafts to publish in this run (default: 5)")
    parser.add_argument("--profile", type=Path, default=Path("data/buyma_browser"))
    parser.add_argument("--progress", type=Path, default=Path("data/buyma_publish_progress.json"))
    parser.add_argument("--queue", type=Path, help="Prepared package queue; limits publishing to just these packages")
    parser.add_argument("--delay-seconds", type=float, default=3.0, help="Pause between publishes (default: 3)")
    args = parser.parse_args()
    if not args.publish:
        parser.error("--publish is required; this command makes listings live and public")
    if args.limit <= 0:
        parser.error("--limit must be greater than zero")
    if args.delay_seconds < 0:
        parser.error("--delay-seconds cannot be negative")

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    items = discover_queued_batch_items(args.queue) if args.queue else discover_batch_items(args.package_root)
    completed = load_completed_keys(args.progress)
    pending = [item for item in items if item.key not in completed][: args.limit]
    if not pending:
        print("No pending listing packages were found.")
        return 0

    args.profile.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        context = playwright.chromium.launch_persistent_context(
            str(args.profile), channel="chrome", headless=False, viewport={"width": 1440, "height": 1000}
        )
        page = context.pages[0] if context.pages else context.new_page()
        try:
            # source_url -> draft_id, built once up front from BUYMA's own
            # live draft list rather than trusted from any local file —
            # publish_buyma_draft() needs the real draft_id BUYMA assigned
            # when the draft was saved, which never lives in listing_data.json.
            logging.info("Fetching live BUYMA draft list to map source URLs to draft IDs...")
            draft_ids_by_url = {url: draft_id for draft_id, url in list_buyma_draft_source_urls(page).items()}
            logging.info("Found %d live drafts.", len(draft_ids_by_url))

            for index, item in enumerate(pending, start=1):
                draft_id = draft_ids_by_url.get(item.source_url)
                if draft_id is None:
                    logging.warning(
                        "Skipping %s: no matching BUYMA draft found for %s (already published, or not yet drafted?)",
                        item.package_folder,
                        item.source_url,
                    )
                    completed.add(item.key)
                    save_completed_keys(args.progress, completed)
                    continue
                logging.info(
                    "Publishing BUYMA draft %d/%d: %s %s (draft id %s)",
                    index,
                    len(pending),
                    item.brand,
                    item.sku,
                    draft_id,
                )
                try:
                    publish_buyma_draft(page, draft_id)
                except BuymaDraftError as error:
                    logging.error("Failed to publish %s: %s", item.package_folder, error)
                    raise
                else:
                    logging.info("Draft published and progress recorded: %s", item.package_folder)
                completed.add(item.key)
                save_completed_keys(args.progress, completed)
                if index < len(pending):
                    time.sleep(args.delay_seconds)
        except Exception:
            debug = Path("debug")
            debug.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(debug / "buyma_publish_failure.png"), full_page=True)
            (debug / "buyma_publish_failure.html").write_text(page.content(), encoding="utf-8")
            logging.exception("BUYMA publish batch stopped safely; completed publishes remain recorded")
            raise
        finally:
            context.close()
    print(f"Published up to {len(pending)} BUYMA drafts (see log for any skipped).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
