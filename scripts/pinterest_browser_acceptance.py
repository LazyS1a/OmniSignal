"""Isolated Pinterest browser acceptance; never enables production sources/plans.

fixture: real Chromium, captured/sanitized public SSR, captured image bytes,
         no external transport. Run with Docker --network none.
live: normal provider + unchanged BudgetedFetcher access rules; stop on login,
      challenge, robots or HTTP access errors. No alternate-transport retries.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from omnisignal.knowledge.design_collection import FetchError
from omnisignal.workbench.browser_collection import (
    BrowserCollectionConfig, BrowserCollectionError, PinterestBrowserProvider,
    SAFE_STATES, _PlaywrightBrowser,
)
from omnisignal.workbench.collection import BudgetedFetcher, _collection_evidence
from omnisignal.workbench.pinterest_state import extract_pin_resource
from omnisignal.workbench.source_adapters import SOURCE_CONFIGS, SourceAdapterError, project_identity
from omnisignal.workbench.store import Store

BLOCKED = {"login_required", "challenge", "access_denied", "policy_denied", "robots_denied",
           "http_401", "http_403", "http_429", "profile_busy", "profile_unmanaged"}
EXTRA_ERRORS = {"fixture_contract_failed", "acceptance_failed", "invalid_config", "document_too_large",
                "pin_resource_state_invalid", "pin_resource_identity_conflict", "pin_resource_images_missing",
                "request_blocked", "response_too_large", "not_static_image"}


class RequestBudget:
    def __init__(self, limit):
        if type(limit) is not int or not 1 <= limit <= 500:
            raise ValueError("invalid_config")
        self.limit, self.used = limit, 0

    def reserve(self):
        if self.used >= self.limit:
            return False
        self.used += 1
        return True


def output_root(directory):
    directory = Path(directory)
    if not directory.is_absolute() or directory.resolve() != directory.absolute():
        raise ValueError("invalid_config")
    # This CLI is an acceptance harness, not an ingress to the live workbench.
    if "workbench-data" in {part.casefold() for part in directory.parts}:
        raise ValueError("invalid_config")
    directory.mkdir(parents=True, exist_ok=True)
    marker = directory / ".omnisignal-isolated-acceptance.json"
    if marker.exists():
        if marker.is_symlink() or marker.stat().st_size > 128 or marker.read_text(encoding="utf-8") != '{"production":false}':
            raise ValueError("invalid_config")
    else:
        if any(directory.iterdir()):
            raise ValueError("invalid_config")
        with marker.open("x", encoding="utf-8") as stream:
            stream.write('{"production":false}')
    return directory


def _fixture_transport(config, html_file, image_file, pin_url, budget):
    if html_file.stat().st_size > 8 * 1024 * 1024 or image_file.stat().st_size > 10 * 1024 * 1024:
        raise ValueError("fixture_contract_failed")
    document, content = html_file.read_text(encoding="utf-8"), image_file.read_bytes()
    resource = extract_pin_resource(document, pin_url)
    if resource is None or len(resource["images"]) != 1:
        raise ValueError("fixture_contract_failed")
    expected = resource["images"][0]["url"]

    def factory(profile, before_request, *, headless):
        browser = _PlaywrightBrowser(profile, before_request, headless=headless)
        def fulfill(route):
            request = route.request
            if request.url == pin_url and request.method == "GET" and before_request(request.url, "document", "GET"):
                route.fulfill(status=200, content_type="text/html; charset=utf-8", body=document)
            else:
                route.abort()
        # Explicit offline fixture interception, not a live access fallback.
        browser.context.route("**/*", fulfill)
        return browser

    def image_fetcher(url):
        if url != expected:
            raise BrowserCollectionError("image_not_observed")
        if not budget.reserve():
            raise BrowserCollectionError("budget_exhausted")
        return content

    return PinterestBrowserProvider(config, budget.reserve, lambda url: True,
        browser_factory=factory, image_fetcher=image_fetcher,
        resolve_host=lambda host: ["93.184.216.34"])


def _import(store, detail, content):
    article = detail["article"]
    candidate = article["candidates"][0]
    meta = {"title": article["title"], "description": article["text"], "brand": "",
            "source_url": article["source_url"], "source_image_url": candidate["url"],
            "source_id": "pinterest", "project_id": article["project_id"],
            "collection_evidence": _collection_evidence(article, candidate)}
    first = store.import_asset(meta, content, actor="collector", deduplicate_images=True)
    replay = store.import_asset(meta, content, actor="collector", deduplicate_images=True)
    if replay["created"] or first["sha256"] != replay["sha256"]:
        raise ValueError("fixture_contract_failed")
    asset = first
    if (asset["status"] != "pending" or asset["analysis_status"] != "not_analyzed"
            or set(asset["permissions"].values()) != {"unknown"}):
        raise ValueError("fixture_contract_failed")
    return {"source_url": article["source_url"], "sha256": asset["sha256"],
            "created": first["created"], "replay_created": replay["created"],
            "width": asset["width"], "height": asset["height"],
            "status": asset["status"], "permissions": asset["permissions"],
            "identity_basis": article.get("identity_basis"), "canonical_status": article.get("canonical_status")}


def execute(args):
    started = time.monotonic()
    root = output_root(args.output_dir)
    receipt = root / (args.mode + "-receipt.json")
    if receipt.exists():
        raise ValueError("invalid_config")
    if not 1 <= len(args.pin_url) <= 2 or (args.mode == "fixture" and len(args.pin_url) != 1):
        raise ValueError("invalid_config")
    pins = [project_identity("pinterest", url)["source_url"] for url in args.pin_url]
    config = BrowserCollectionConfig(Path(args.profile_dir), listing_url=args.listing_url,
        max_scrolls=0, max_requests=args.max_requests, max_seconds=args.max_seconds)
    budget, provider = RequestBudget(args.max_requests), None
    report = {"schema_version": 1, "kind": args.mode, "status": "failed", "reason_code": None,
              "production_store_writes": False, "automatic_plans_enabled": False,
              "live_source_accepted": False, "models_called": False, "profile_copied": False,
              "actual_browser_started": False, "items": [], "requested_pins": pins,
              "fixture_network_requests": 0 if args.mode == "fixture" else None}
    try:
        if args.mode == "fixture":
            if not args.html_fixture or not args.image_fixture:
                raise ValueError("invalid_config")
            provider = _fixture_transport(config, Path(args.html_fixture), Path(args.image_fixture), pins[0], budget)
        else:
            fetcher = BudgetedFetcher(SOURCE_CONFIGS["pinterest"]["hosts"], budget.reserve)
            provider = PinterestBrowserProvider(config, budget.reserve, fetcher.before_browser_request,
                image_fetcher=lambda url: fetcher.get(url, image=True))
        provider.open()
        report["actual_browser_started"] = True
        store = Store(root / "isolated-store")
        for pin in pins:
            detail = provider.detail(pin)
            content = provider.get_image(detail["article"]["candidates"][0]["url"])
            report["items"].append(_import(store, detail, content))
        report["status"] = "ok"
        report["small_batch_passed"] = args.mode == "live"
    except (BrowserCollectionError, FetchError, SourceAdapterError, ValueError) as error:
        code = getattr(error, "code", None) or str(error)
        report["reason_code"] = code if code in SAFE_STATES | EXTRA_ERRORS else "acceptance_failed"
        report["status"] = "blocked" if code in BLOCKED else "partial" if report["items"] else "failed"
        report["small_batch_passed"] = False
    except Exception:
        report.update(reason_code="acceptance_failed", small_batch_passed=False)
    finally:
        if provider is not None:
            report["provider_state"] = provider.status()["state"]
            try:
                provider.close()
            except Exception:
                pass
        report["request_reservations"] = budget.used
        report["finished_at"] = datetime.now(timezone.utc).isoformat()
        report["duration_seconds"] = round(time.monotonic() - started, 3)
        temporary = receipt.with_suffix(".json.tmp")
        with temporary.open("x", encoding="utf-8") as stream:
            json.dump(report, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            # Atomic create-without-overwrite, including concurrent invocations.
            os.link(temporary, receipt)
        finally:
            temporary.unlink(missing_ok=True)
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("fixture", "live"), required=True)
    parser.add_argument("--profile-dir", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--listing-url", default="https://www.pinterest.com/")
    parser.add_argument("--pin-url", action="append", required=True)
    parser.add_argument("--max-requests", type=int, default=120)
    parser.add_argument("--max-seconds", type=int, default=120)
    parser.add_argument("--html-fixture", type=Path)
    parser.add_argument("--image-fixture", type=Path)
    args = parser.parse_args(argv)
    try:
        report = execute(args)
    except Exception:
        report = {"status": "failed", "reason_code": "invalid_config", "production_store_writes": False}
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["status"] == "ok" else 2


if __name__ == "__main__":
    raise SystemExit(main())
