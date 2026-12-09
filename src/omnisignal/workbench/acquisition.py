"""Bounded daily acquisition policy and same-source, persistent archive discovery."""
from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
import json
import math
import os
import re
from urllib.parse import urljoin, urlsplit, urlunsplit, parse_qs

from lxml import html


def daily_target():
    raw = os.getenv("OMNISIGNAL_WORKBENCH_COLLECTION_DAILY_IMAGES", "0")
    if not raw.isdigit() or not 0 <= int(raw) <= 2000:
        raise ValueError("invalid_collection_daily_target")
    return int(raw)


def progress(store):
    with store.db() as db:
        return progress_in_transaction(store, db)


LOCAL_COLLECTION_SOURCES = frozenset({"huaban", "zcool", "behance"})


def progress_in_transaction(store, db):
    # This is new distinct image content acquired by the collector, not HTTP
    # requests, manual uploads, analysis attempts, or newly published web pages.
    local = datetime.fromtimestamp(store.clock(), timezone(timedelta(hours=8)))
    start = datetime.combine(local.date(), time(), local.tzinfo).astimezone(timezone.utc)
    end = start + timedelta(days=1)
    rows = db.execute("""WITH first_content AS (
            SELECT id,document,created_at,ROW_NUMBER() OVER (
                PARTITION BY json_extract(document,'$.sha256')
                ORDER BY julianday(created_at),id) AS content_order FROM assets
            WHERE json_extract(document,'$.sha256') IS NOT NULL)
            SELECT json_extract(a.document,'$.sha256') AS sha,
            json_extract(a.document,'$.source_id') AS source FROM first_content a
            WHERE a.content_order=1
            AND julianday(a.created_at)>=julianday(?) AND julianday(a.created_at)<julianday(?)
            AND (EXISTS(SELECT 1 FROM audit x WHERE x.entity=a.id AND x.actor='collector' AND x.action='import')
                 OR json_extract(a.document,'$.source_id') IN ('huaban','zcool','behance'))
            """, (start.isoformat(), end.isoformat())).fetchall()
    per_source = {}
    for row in rows:
        per_source.setdefault(row["source"], set()).add(row["sha"])
    actual = len({row["sha"] for row in rows})
    target = daily_target()
    return {"date": local.date().isoformat(), "timezone": "Asia/Shanghai", "target": target,
            "new_unique_images": actual, "remaining": max(0, target-actual) if target else None,
            "by_source": {key: len(values) for key, values in per_source.items()},
            "basis": "new_to_library_distinct_content", "newly_published_on_source": None}


SOURCE_QUOTA_ENV = "OMNISIGNAL_WORKBENCH_COLLECTION_SOURCE_QUOTAS"
RESERVATION_ENV = "OMNISIGNAL_WORKBENCH_COLLECTION_RESERVATIONS"
FAIR_CURSOR_KEY = "collection.scheduler-fair.v1"


def source_quotas(*, target=None):
    """Explicit source caps; absent preserves the legacy global-only policy.

    A global target of zero retains its legacy meaning (no global limit), but
    explicit source caps remain finite and unlisted sources get zero. Unused
    or unallocated shares never move to another source automatically.
    """
    raw = os.getenv(SOURCE_QUOTA_ENV)
    if raw is None:
        return None
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError("invalid_collection_source_quotas")
            result[key] = value
        return result
    try:
        if len(raw) > 16000:
            raise ValueError()
        value = json.loads(raw, object_pairs_hook=pairs)
        maximum = daily_target() if target is None else target
        if (not isinstance(value, dict) or len(value) > 64
                or any(not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", key)
                       or type(limit) is not int or not 0 <= limit <= 2000
                       for key, limit in value.items())
                or sum(value.values()) > (maximum or 2000)):
            raise ValueError()
        return value
    except (ValueError, TypeError, RecursionError):
        raise ValueError("invalid_collection_source_quotas") from None


def _source_budget(totals, source_id, quotas):
    used = totals["by_source"].get(source_id, 0)
    target = quotas.get(source_id, 0) if quotas is not None else None
    source_remaining = max(0, target - used) if target is not None else None
    limits = [n for n in (totals["remaining"], source_remaining) if n is not None]
    return {"source_id": source_id, "date": totals["date"], "timezone": "Asia/Shanghai",
            "global_target": totals["target"], "global_remaining": totals["remaining"],
            "source_target": target, "source_used": used, "source_remaining": source_remaining,
            "allowed_remaining": min(limits) if limits else None,
            "quota_configured": quotas is not None,
            "configured_source_total": sum(quotas.values()) if quotas is not None else None,
            "unallocated_target": max(0, totals["target"] - sum(quotas.values())) if quotas is not None and totals["target"] else None,
            "basis": totals["basis"], "redistribution": "none"}


def source_budget(store, source_id, *, totals=None):
    """Read-only allowance, not a reservation. Recheck before each image import.

    The caller must retain the collector's existing single-worker serialization;
    taking a snapshot here does not make concurrent import transactions atomic.
    """
    totals = progress(store) if totals is None else totals
    budget = _source_budget(totals, source_id, source_quotas(target=totals["target"]))
    return _reserved_budget(budget, totals, store.clock())


def _reserved_budget(budget, totals, now):
    """Reserve opportunities until a daily cutoff; never raise any hard cap.

    This is recomputed from the same content ledger inside each import's write
    transaction. It does not spend quota, reserve a task, or enable a source.
    """
    raw = os.getenv(RESERVATION_ENV)
    if raw is None:
        return budget
    try:
        def unique(pairs):
            result = {}
            for key, value in pairs:
                if key in result:
                    raise ValueError()
                result[key] = value
            return result
        if len(raw) > 16000:
            raise ValueError()
        policy = json.loads(raw, object_pairs_hook=unique)
        if not isinstance(policy, dict) or set(policy) != {"shares", "release_hour"}:
            raise ValueError()
        shares, hour = policy["shares"], policy["release_hour"]
        if (not isinstance(shares, dict) or not 1 <= len(shares) <= 64
                or type(hour) is not int or not 1 <= hour <= 23
                or any(not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", key)
                       or type(value) is not int or not 1 <= value <= 2000
                       for key, value in shares.items())
                or not totals["target"] or sum(shares.values()) > totals["target"]):
            raise ValueError()
        release = datetime.fromisoformat(totals["date"]).replace(
            hour=hour, tzinfo=timezone(timedelta(hours=8)))
    except (ValueError, TypeError, RecursionError):
        raise ValueError("invalid_collection_reservations") from None
    active = now < release.timestamp()
    others = sum(max(0, count - totals["by_source"].get(source, 0))
                 for source, count in shares.items() if source != budget["source_id"]) if active else 0
    remaining = max(0, totals["remaining"] - others)
    allowed = min(budget["allowed_remaining"], remaining)
    return {**budget, "allowed_remaining": allowed,
            "reservation_active": active, "reserved_for_other_sources": others,
            "own_reserved_target": shares.get(budget["source_id"], 0),
            "reservation_release_at": release.isoformat(),
            "reservation_waiting": active and allowed == 0 and budget["allowed_remaining"] > 0,
            "redistribution": "daily_cutoff"}


def _fair_cursor(db):
    row = db.execute("SELECT value FROM meta WHERE key=?", (FAIR_CURSOR_KEY,)).fetchone()
    try:
        state = json.loads(row[0]) if row else {"schema_version": 1, "last_source": None, "last_plan_by_source": {}}
        if (not isinstance(state, dict) or set(state) != {"schema_version", "last_source", "last_plan_by_source"}
                or type(state["schema_version"]) is not int or state["schema_version"] != 1
                or state["last_source"] is not None and not isinstance(state["last_source"], str)
                or not isinstance(state["last_plan_by_source"], dict) or len(state["last_plan_by_source"]) > 128
                or any(not isinstance(k, str) or not isinstance(v, str) for k, v in state["last_plan_by_source"].items())):
            raise ValueError()
        return state
    except (ValueError, TypeError, RecursionError):
        raise ValueError("invalid_collection_fair_cursor") from None


def _after(values, previous):
    ordered = sorted(values)
    return [v for v in ordered if previous is None or v > previous] + [v for v in ordered if previous is not None and v <= previous]


def fair_due_plans(store, plans, *, readiness=None):
    """Read-only round-robin view; paused/unready/capped plans take no turn.

    Plans within the same source also rotate, sharing that source's quota.
    Persist a turn only after a successful claim with record_plan_turn().
    """
    if readiness is None:
        from .source_readiness import source_readiness
        readiness = source_readiness
    totals = progress(store)
    quotas = source_quotas(target=totals["target"])
    with store.db() as db:
        state = _fair_cursor(db)
    groups = {}
    for plan in plans:
        if (not plan.get("enabled") or plan.get("active_run") or plan["next_run"] > store.clock()
                or readiness(plan["source_id"]).get("state") != "ready"
                or _reserved_budget(_source_budget(totals, plan["source_id"], quotas), totals, store.clock())["allowed_remaining"] == 0):
            continue
        groups.setdefault(plan["source_id"], {})[plan["id"]] = plan
    sources = _after(groups, state["last_source"])
    queues = {source: _after(groups[source], state["last_plan_by_source"].get(source)) for source in sources}
    result = []
    for index in range(max((len(queue) for queue in queues.values()), default=0)):
        for source in sources:
            if index < len(queues[source]):
                result.append(groups[source][queues[source][index]])
    return result


def record_plan_turn(store, plan):
    """Persist successful claim order, never spend image quota merely by polling."""
    with store.db() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT document,active_run FROM plans WHERE id=?", (plan["id"],)).fetchone()
        if not row or not row["active_run"] or json.loads(row["document"])["source_id"] != plan["source_id"]:
            raise ValueError("collection_turn_requires_claimed_plan")
        state = _fair_cursor(db)
        state["last_source"] = plan["source_id"]
        state["last_plan_by_source"][plan["source_id"]] = plan["id"]
        db.execute("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                   (FAIR_CURSOR_KEY, json.dumps(state, separators=(",", ":"))))


def listing_links(site, document, base):
    """Accept only pagination links actually advertised in the fetched HTML."""
    page = html.fromstring(document)
    links = []
    expected_host = urlsplit(base).hostname
    for anchor in page.xpath("//a[@href]"):
        try:
            url = urljoin(base, anchor.get("href"))
            p = urlsplit(url)
            safe = p.scheme == "https" and p.hostname == expected_host and not p.username and not p.password and p.port in (None, 443)
        except ValueError:
            safe = False
        if not safe:
            continue
        allowed = False
        if site == "potw":
            allowed = bool(re.fullmatch(r"/packages/page/[1-9][0-9]{0,4}/?", p.path)) and not p.query
        elif site == "bpando":
            allowed = bool(re.fullmatch(r"/page/[1-9][0-9]{0,4}/?", p.path)) and not p.query
        elif site == "adsofbrands" and p.path == "/en/ads":
            query = parse_qs(p.query)
            allowed = set(query) <= {"media", "page"} and query.get("media") == ["4"] and len(query.get("page", [])) == 1 and bool(re.fullmatch(r"[1-9][0-9]{0,4}", query["page"][0]))
        elif site == "itsnicethat" and p.path == "/graphic-design":
            query = parse_qs(p.query)
            allowed = set(query) == {"page"} and len(query["page"]) == 1 and bool(re.fullmatch(r"[1-9][0-9]{0,4}", query["page"][0]))
        if allowed:
            clean = urlunsplit((p.scheme, p.netloc, p.path, p.query, ""))
            if clean not in links:
                links.append(clean)
    return links[:100]


class ArchiveCursor:
    """Advance a page only after all its candidates have been considered.

    Root is checked on every run for fresh projects. Interrupted or bounded
    runs retain the current archive page; normal per-project dedup skips work.
    """
    def __init__(self, store, site, base):
        self.store, self.site, self.base = store, site, base
        self.key = "collection.archive.v1:" + site
        with store.db() as db:
            row = db.execute("SELECT value FROM meta WHERE key=?", (self.key,)).fetchone()
        self.state = json.loads(row[0]) if row else {"pending": [], "done": [], "checked_at": {}}
        if not isinstance(self.state, dict) or set(self.state) not in ({"pending", "done"}, {"pending", "done", "checked_at"}) or any(not isinstance(self.state[k], list) or len(self.state[k]) > 2000 or any(not isinstance(x,str) for x in self.state[k]) for k in ("pending", "done")):
            raise ValueError("invalid_archive_cursor")
        # Existing cursors migrate without forgetting progress or replaying all
        # completed pages at once. Every completed page becomes due in a week.
        self.state.setdefault("checked_at", {url: self.store.clock() for url in self.state["done"]})
        checked = self.state["checked_at"]
        if not isinstance(checked, dict) or len(checked) > 2000 or set(checked) - set(self.state["done"]) or any(type(value) not in (int, float) or not math.isfinite(value) or value < 0 for value in checked.values()):
            raise ValueError("invalid_archive_cursor")
        self._refreshed = False

    def save(self):
        with self.store.db() as db:
            db.execute("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                       (self.key, json.dumps(self.state, separators=(",", ":"))))

    def observe(self, document, base):
        advertised = listing_links(self.site, document, base)
        for url in advertised:
            if url not in self.state["done"] and url not in self.state["pending"] and len(self.state["pending"])+len(self.state["done"]) < 2000:
                self.state["pending"].append(url)
        # Numeric pages move when new articles arrive. Reconsider at most one
        # completed page per run: root-advertised pages after a day, other pages
        # after a week, oldest first. Retain the first pending page (which might
        # contain an interrupted project) ahead of this bounded refresh.
        if base == self.base and not self._refreshed:
            now = self.store.clock()
            due = [url for url in self.state["done"]
                   if now - self.state["checked_at"].get(url, now) >= (86400 if url in advertised else 7 * 86400)]
            if due:
                url = min(due, key=lambda value: (self.state["checked_at"].get(value, now), value))
                self.state["done"].remove(url)
                self.state["checked_at"].pop(url, None)
                self.state["pending"].insert(min(1, len(self.state["pending"])), url)
            self._refreshed = True
        self.save()

    def next(self, excluding=()):
        return next((url for url in self.state["pending"] if url not in excluding), None)

    def defer(self, url):
        # A page with temporarily failed projects remains pending. Rotate it
        # only after considering its candidates, so another pending page gets
        # a turn without losing interrupted, not-yet-considered work.
        if url in self.state["pending"]:
            self.state["pending"].remove(url)
            self.state["pending"].append(url)
            self.save()

    def complete(self, url):
        if url in self.state["pending"]:
            self.state["pending"].remove(url)
            self.state["done"].append(url)
            self.state["checked_at"][url] = self.store.clock()
            self.save()


class ProjectProgress:
    """A duplicate image is still considered; partial projects stay resumable."""
    def __init__(self, store, site, project_id):
        self.store = store
        self.key = "collection.project.v1:" + project_id
        with store.db() as db:
            row = db.execute("SELECT value FROM meta WHERE key=?", (self.key,)).fetchone()
            legacy = [r[0] for r in db.execute("SELECT json_extract(document,'$.source_image_url') FROM assets WHERE json_extract(document,'$.source_id')=? AND json_extract(document,'$.project_id')=?", (site, project_id))]
        self.state = json.loads(row[0]) if row else {"complete": False, "valid": list(dict.fromkeys(x for x in legacy if x))[:3], "rejected": []}
        if not isinstance(self.state, dict) or set(self.state) != {"complete", "valid", "rejected"} or type(self.state["complete"]) is not bool or any(not isinstance(self.state[k], list) or len(self.state[k]) > 100 or any(not isinstance(x,str) for x in self.state[k]) for k in ("valid","rejected")):
            raise ValueError("invalid_project_progress")
        if len(self.state["valid"]) >= 3:
            self.state["complete"] = True

    @property
    def complete(self):
        return self.state["complete"]

    @property
    def valid_count(self):
        return len(self.state["valid"])

    def considered(self, url):
        return url in self.state["valid"] or url in self.state["rejected"]

    def save(self):
        with self.store.db() as db:
            db.execute("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (self.key, json.dumps(self.state, separators=(",", ":"))))

    def record(self, url, valid):
        key = "valid" if valid else "rejected"
        if url not in self.state[key]:
            self.state[key].append(url)
        if self.valid_count >= 3:
            self.state["complete"] = True
        self.save()

    def finish(self):
        self.state["complete"] = True
        self.save()

    def retry_images(self):
        # A previous all-invalid response might have been temporary. Only a
        # due failed project retries these URLs, using the normal HTTP budget.
        self.state["rejected"] = []
        self.save()


class ProjectRetry:
    """Bounded revisit of parse failures, never a permanent completion mark.

    This applies only to source collection. Model jobs and their no-automatic-
    retry contract are unrelated. FetchError (robots, pause, HTTP rejection,
    budget) does not enter this receipt.
    """
    REASONS = frozenset({
        "article_parse", "asset_ingest", "no_usable_images", "identity_conflict",
        "outside_ad_project_scope", "ad_project_structure_changed", "ad_project_non_static_media", "ad_project_text_missing",
        "ad_project_text_out_of_bounds", "unsupported_ad_media_type", "ad_project_images_missing",
        "outside_project_scope", "project_structure_changed", "project_title_missing",
        "project_title_out_of_bounds", "project_text_out_of_bounds", "project_images_missing",
    })

    def __init__(self, store, project_id):
        self.store = store
        self.key = "collection.project-retry.v1:" + project_id
        with store.db() as db:
            row = db.execute("SELECT value FROM meta WHERE key=?", (self.key,)).fetchone()
        self.state = json.loads(row[0]) if row else None
        value = self.state
        if value is not None and (not isinstance(value, dict) or set(value) != {"failures", "reason_code", "last_attempt_at", "next_attempt_at"}
                or type(value["failures"]) is not int or not 1 <= value["failures"] <= 1000
                or not isinstance(value["reason_code"], str) or value["reason_code"] not in self.REASONS
                or any(type(value[k]) not in (int, float) or not math.isfinite(value[k]) or value[k] < 0 for k in ("last_attempt_at", "next_attempt_at"))
                or not 0 < value["next_attempt_at"] - value["last_attempt_at"] <= 7 * 86400):
            raise ValueError("invalid_project_retry")

    @property
    def deferred(self):
        return bool(self.state and self.store.clock() < self.state["next_attempt_at"])

    def fail(self, reason):
        if reason not in self.REASONS:
            raise ValueError("invalid_project_retry_reason")
        # v1 ledgers have a closed vocabulary. The run diagnostic records the
        # specific conflict; earlier readers must still accept the backoff.
        if reason == "identity_conflict":
            reason = "article_parse"
        failures = min(1000, self.state["failures"] + 1 if self.state else 1)
        now = self.store.clock()
        self.state = {"failures": failures, "reason_code": reason, "last_attempt_at": now,
                      "next_attempt_at": now + min(7, 2 ** min(failures - 1, 3)) * 86400}
        with self.store.db() as db:
            db.execute("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                       (self.key, json.dumps(self.state, separators=(",", ":"))))

    def clear(self):
        if self.state is not None:
            with self.store.db() as db:
                db.execute("DELETE FROM meta WHERE key=?", (self.key,))
            self.state = None
