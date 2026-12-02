"""Bounded persistent image pipeline, opt-in adapter for existing source agents.

Downloads must use caller-owned source access controls and independent clients.
The existing server owns task generations, source leases, budgets and receipts.
No model work, source discovery, lease creation or automatic source enabling.
"""
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from copy import deepcopy
import base64
import hashlib
import io
import json
import threading

from PIL import Image
from omnisignal.knowledge.resource_control import image_slot, estimate_decode_bytes, ResourceBlocked

from .collector_spool import Spool, Backpressure
from .collection_tasks import EXTERNAL_SOURCES, PLAN_SOURCES, ReceiptMismatch, identity_key
from .automatic_sources import SourceFailure


class GatewayError(ValueError):
    pass


SOURCE_FAILURE_CODES = frozenset({'source_network_error', 'source_http_error', 'access_denied',
    'image_http_403', 'image_http_404', 'image_http_410', 'source_rate_limited',
    'source_redirect_limit', 'invalid_image', 'unsupported_image', 'response_too_large',
    'invalid_image_metadata', 'identity_conflict', 'request_limit', 'robots_denied',
    'robots_unavailable', 'robots_network_error', 'browser_timeout', 'browser_network_error',
    'crawl_delay_exceeds_budget'})


def _validate_static_image(data):
    """Keep uncertain decode faults distinct from a proven animated image."""
    with Image.open(io.BytesIO(data)) as decoded:
        if (decoded.format not in {"PNG", "JPEG", "WEBP"}
                or not 32 <= decoded.width <= 16000 or not 32 <= decoded.height <= 16000
                or decoded.width * decoded.height > 40_000_000):
            raise ValueError("invalid_image")
        animated = getattr(decoded, "n_frames", 1) > 1
        decoded.verify()
    with Image.open(io.BytesIO(data)) as decoded:
        decoded.load()
    if animated:
        # Only after successful container verification and pixel decode.
        raise SourceFailure("unsupported_image")


class HTTPGateway:
    """Use an already authenticated httpx-compatible client and live lease provider.

    lease(source) returns current {run_id, lease_token}; never persisted here.
    Do not use an HTTP transport which automatically retries POST/uploads.
    """
    def __init__(self, client, lease):
        self.client, self.lease = client, lease

    def _request(self, method, path, **kwargs):
        try:
            response = self.client.request(method, "/workbench/api/local-agent/" + path, **kwargs)
            if response.status_code not in (200, 201):
                raise GatewayError("gateway_rejected")
            result = response.json()
            if not isinstance(result, dict):
                raise GatewayError("gateway_invalid_response")
            return result
        except GatewayError:
            raise
        except Exception:
            raise GatewayError("gateway_unavailable") from None

    def task(self, source, action, args):
        return self._request("POST", source + "/tasks/" + action, json={**self.lease(source), "args": args})

    def outcome(self, source, task_id):
        return self._request("GET", source + "/tasks/" + task_id, params={"run_id": self.lease(source)["run_id"]})

    def active(self, source):
        return self._request("GET", source).get("enabled") is True

    def upload(self, source, meta, data, context):
        meta = deepcopy(meta)
        meta.setdefault("collection_evidence", {}).setdefault("image_sha256", hashlib.sha256(data).hexdigest())
        return self._request("POST", source + "/assets", json={**meta, **self.lease(source),
            "task_context": context, "image_base64": base64.b64encode(data).decode("ascii")})


class CollectorPipeline:
    def __init__(self, spool: Spool, gateway, download_chunks, *, downloads=1, uploads=1,
                 per_source=1, queue_size=8, validate_image=None, allow_registration=True):
        if not (1 <= downloads <= 4 and 1 <= uploads <= 2 and 1 <= per_source <= 2 and 1 <= queue_size <= 20):
            raise ValueError("invalid_pipeline_limits")
        self.spool, self.gateway, self.download = spool, gateway, download_chunks
        self.downloads, self.uploads, self.per_source, self.queue_size = downloads, uploads, per_source, queue_size
        self.validate_image = validate_image
        self.allow_registration = allow_registration
        self.decode_lock = threading.Lock()
        self.stop = threading.Event()

    def enqueue(self, source, *, meta, image_identity, identity_version="v1", content_version="unversioned", image_candidate=None):
        supported = getattr(self.gateway, "supported_sources", EXTERNAL_SOURCES)
        if not isinstance(supported, frozenset) or not supported <= EXTERNAL_SOURCES | PLAN_SOURCES:
            raise ValueError("invalid_pipeline_gateway_sources")
        if source not in supported or meta.get("source_id") != source:
            raise ValueError("unsupported_pipeline_source")
        if image_candidate is None:
            if source == "huaban":
                raise ValueError("huaban_observed_image_candidate_required")
            image_candidate = {"url": meta.get("source_image_url"),
                               "basis": meta.get("collection_evidence", {}).get("basis")}
        allowed = {"url", "basis", "declared_width", "declared_height", "declared_type"}
        if (not isinstance(image_candidate, dict) or set(image_candidate) - allowed
                or image_candidate.get("url") != meta.get("source_image_url")
                or not isinstance(image_candidate.get("url"), str)
                or image_candidate.get("basis") != meta.get("collection_evidence", {}).get("basis")
                or image_candidate.get("basis") not in {"project-detail", "project-cover", "listing-preview", "official-api"}):
            raise ValueError("image_candidate_metadata_mismatch")
        for key in ("declared_width", "declared_height"):
            # Validate observed metadata here, not the download/decode budget.
            # Oversized but well-formed declarations must become durable
            # pre-upload refusals instead of blocking the whole source.
            if key in image_candidate and (type(image_candidate[key]) is not int or not 32 <= image_candidate[key] <= 100000):
                raise ValueError("invalid_observed_image_dimensions")
        if ("declared_type" in image_candidate and image_candidate["declared_type"] not in {"image/png", "image/jpeg", "image/webp"}):
            raise ValueError("invalid_observed_image_type")
        if source == "huaban" and (not allowed <= set(image_candidate) or image_candidate["basis"] != "project-detail"):
            raise ValueError("huaban_observed_image_candidate_required")
        candidate = {"meta": deepcopy(meta), "image_identity": image_identity, "image_candidate": deepcopy(image_candidate),
                     "identity_version": identity_version, "content_version": content_version}
        # Avoid persisting accidental credentials in caller metadata.
        forbidden = {"task_context", "run_id", "lease_token", "token", "password", "cookie", "authorization"}
        if any(key.lower() in forbidden for key in meta):
            raise ValueError("candidate_contains_credentials")
        args = self._registration_args(candidate)
        if source in EXTERNAL_SOURCES:
            row = self.spool.stage_registration(identity_key(source, **args), source, candidate)
            if row["state"] == "registering":
                row = self._register_intent(row)
            return row["task_id"]
        # PlanExecutor already journals the candidate inside its plan/run transaction.
        task = self.gateway.task(source, "register", args)
        self.spool.enqueue(task["id"], source, candidate)
        return task["id"]

    @staticmethod
    def _registration_args(candidate):
        return {"project_id": candidate["meta"]["project_id"], "image_identity": candidate["image_identity"],
                "identity_version": candidate["identity_version"], "content_version": candidate["content_version"]}

    def _register_intent(self, row):
        source = row["source"]
        if not self.allow_registration or not self._allowed(source):
            raise GatewayError("registration_paused")
        args = self._registration_args(json.loads(row["candidate"]))
        key = identity_key(source, **args)
        if row["task_id"] != "register:" + key:
            raise GatewayError("registration_identity_mismatch")
        task = self.gateway.task(source, "register", args)
        task_id = task.get("id")
        if (task.get("identity_key") != key or task.get("source_id") != source
                or not isinstance(task_id, str) or len(task_id) != 32 or any(c not in "0123456789abcdef" for c in task_id)):
            raise GatewayError("registration_identity_mismatch")
        return self.spool.bind_registration(row["task_id"], task_id)

    def pause(self):
        self.stop.set()

    def _allowed(self, source):
        return not self.stop.is_set() and self.gateway.active(source)

    def _checkpoint(self, source, context, stage, **kwargs):
        return self.gateway.task(source, "checkpoint", {"context": context, "stage": stage, **kwargs})

    def _prepare(self, row):
        source, task_id = row["source"], row["task_id"]
        context = None
        try:
            if row["state"] == "registering":
                row = self._register_intent(row)
                task_id = row["task_id"]
            outcome = self.gateway.outcome(source, task_id)
            if self.spool.confirm_import(row, outcome) is not None:
                return None
            if row["state"] == "unknown" and row["error"] == "receipt_mismatch":
                # A contradictory acknowledgement cannot authorize another upload.
                # Keep querying this task until a matching receipt or operator review.
                return None
            if not self._allowed(source):
                return None
            if outcome["status"] in {"uploading", "reconciling"}:
                # No context is recovered from disk. The server may require expiry.
                outcome = self.gateway.task(source, "reconcile", {"task_id": task_id, "expected_generation": outcome["generation"]})
                if self.spool.confirm_import(row, outcome) is not None:
                    return None
                if outcome["status"] != "ready":
                    return None
            if outcome["status"] in {"failed", "cancelled"}:
                self.spool.update(task_id, state="blocked", error="server_terminal")
                return None
            data = self.spool.cached(row)
            if data is None:
                self.spool.reserve(task_id)
            try:
                context = self.gateway.task(source, "claim", {"task_id": task_id, "expected_generation": outcome["generation"]})
            except Exception:
                self.spool.release(task_id)
                raise
            self._checkpoint(source, context, "downloading")
            candidate = json.loads(row["candidate"])
            if data is None:
                def guarded_chunks():
                    if not self._allowed(source):
                        raise GatewayError("paused")
                    for chunk in self.download(candidate):
                        if not self._allowed(source):
                            raise GatewayError("paused")
                        yield chunk
                data = self.spool.write(task_id, guarded_chunks())
            self._checkpoint(source, context, "validating")
            # All cloud PlanGateway jobs share Store.root, not one lock per
            # plan spool. External executors reserve on their own local host.
            resource_root = getattr(getattr(self.gateway, 'store', None), 'root', self.spool.root.parent)
            with Image.open(io.BytesIO(data)) as header:
                if (not 32 <= header.width <= 16000 or not 32 <= header.height <= 16000
                        or header.width * header.height > 40_000_000):
                    raise ValueError('invalid_image')
                required = estimate_decode_bytes(header.width, header.height)
            with image_slot(resource_root, 'collection', required_bytes=required, wait_seconds=2), self.decode_lock:
                _validate_static_image(data)
                if self.validate_image is not None:
                    self.validate_image(data)
            self._checkpoint(source, context, "staged", image_sha=hashlib.sha256(data).hexdigest(), byte_count=len(data))
            self.spool.update(task_id, state="staged")
            return row, context
        except ReceiptMismatch:
            return None  # The spool persisted the hold before raising.
        except ResourceBlocked:
            # Bytes already persisted by Spool.write remain reusable. This is
            # admission backpressure, never a permanent image-quality failure.
            self.spool.update(task_id, state='pending', error='resource_blocked')
        except Backpressure as exc:
            reason = str(exc)
            if reason in {"disk_backpressure", "spool_capacity"}:
                self.spool.update(task_id, error=reason)
                return reason
            self.spool.update(task_id, error="backpressure")
        except GatewayError:
            if row["error"] != "receipt_mismatch":
                self.spool.update(task_id, error="waiting_server")
        except SourceFailure as exc:
            code = str(exc)
            # Only a known pre-upload transport failure can wait for ordinary
            # lease expiry/reclaim. Never reopen terminal or unknown uploads.
            # Generation is monotone, so this is a conservative three-attempt
            # ceiling even if a prior reconcile has consumed a generation.
            recoverable = code == 'source_network_error' and context is not None and context['generation'] < 3
            self.spool.update(task_id, state="pending" if recoverable else "blocked",
                              error=code if code in SOURCE_FAILURE_CODES else "source_access_or_validation_failure")
            if context is not None and not recoverable:
                try:
                    self._checkpoint(source, context, "failed")
                except GatewayError:
                    pass
        except (ValueError, OSError, Image.DecompressionBombError):
            self.spool.update(task_id, state="blocked", error="invalid_spool_or_image")
            if context is not None:
                try:
                    self._checkpoint(source, context, "failed")
                except GatewayError:
                    pass
        finally:
            self.spool.release(task_id)
        return None

    def _upload(self, row, context):
        source, task_id = row["source"], row["task_id"]
        try:
            if not self._allowed(source):
                return
            # Refresh the durable digest/size after the download stage.
            current = next(r for r in self.spool.rows() if r["task_id"] == task_id)
            data = self.spool.cached(current)
            if data is None:
                raise ValueError("missing_spool")
            self.spool.update(task_id, state="uploading")
            self._checkpoint(source, context, "uploading")
            self.gateway.upload(source, json.loads(row["candidate"])["meta"], data, context)
            # Even an upload HTTP success is not used as a substitute for receipt.
            outcome = self.gateway.outcome(source, task_id)
            if self.spool.confirm_import(current, outcome) is None:
                raise GatewayError("receipt_unknown")
        except ReceiptMismatch:
            return None  # The spool persisted the hold before raising.
        except GatewayError:
            self.spool.update(task_id, state="unknown", error="upload_outcome_unknown")
            # Never retransmit here, including HTTP rejection or query failure.
            try:
                self._checkpoint(source, context, "reconciling")
            except GatewayError:
                pass
        except (ValueError, OSError):
            self.spool.update(task_id, state="blocked", error="invalid_spool")

    def run_once(self, *, sources=None, max_tasks=20, deferred_tasks=()):
        """One bounded snapshot drain; no busy retry, discovery or scheduling loop."""
        if type(max_tasks) is not int or not 1 <= max_tasks <= 20:
            raise ValueError("invalid_drain_limit")
        with self.spool.runner(), ThreadPoolExecutor(self.downloads) as download_pool, ThreadPoolExecutor(self.uploads) as upload_pool:
            queues = defaultdict(deque)
            for row in self.spool.rows():
                if row["state"] == "registering" and not self.allow_registration:
                    continue
                if row["task_id"] not in deferred_tasks and (sources is None or row["source"] in sources):
                    queues[row["source"]].append(row)
            sources = deque(queues)
            active, uploading, ready = {}, set(), deque()
            counts = defaultdict(int)
            wait_reason = None
            admitted = 0
            while sources or active or uploading or ready:
                for future in list(uploading):
                    if future.done():
                        future.result(); uploading.remove(future)
                for future, source in list(active.items()):
                    if future.done():
                        result = future.result(); del active[future]; counts[source] -= 1
                        if isinstance(result, str):
                            if wait_reason != "disk_backpressure":
                                wait_reason = result
                        elif result is not None:
                            ready.append(result)
                while ready and len(uploading) < self.uploads:
                    uploading.add(upload_pool.submit(self._upload, *ready.popleft()))
                # Admission includes in-flight downloads plus completed queue.
                for _ in range(len(sources) * self.per_source):
                    if not sources:
                        break
                    if len(active) >= self.downloads or len(ready) + len(active) >= self.queue_size:
                        break
                    source = sources.popleft()
                    if (not self.stop.is_set() and admitted < max_tasks and len(active) < self.downloads
                            and len(ready) + len(active) < self.queue_size
                            and counts[source] < self.per_source):
                        row = queues[source].popleft()
                        active[download_pool.submit(self._prepare, row)] = source
                        counts[source] += 1
                        admitted += 1
                    if queues[source] and not self.stop.is_set() and admitted < max_tasks:
                        sources.append(source)
                if active or uploading:
                    wait(set(active) | uploading, return_when=FIRST_COMPLETED)
                elif not ready:
                    break
        return {"remaining": len(self.spool.rows()), "states": self.spool.counts(), "paused": self.stop.is_set(),
                "wait_reason": wait_reason}


def drain_source_candidates(spool, client, source, lease, candidates, reader_factory, *, max_images=20):
    """Opt-in single-source adapter; existing discovery/cursor stays with executor.

    candidates: iterable of {meta, image_identity}, where meta is the normal
    upload metadata *without* lease/base64 fields. reader_factory(source) must
    return a context manager with image({url,basis}) and shared source request
    admission/throttling. This helper deliberately defaults to one download.
    Advance legacy cursor only from confirmed task receipts, never this count.
    """
    if type(max_images) is not int or not 1 <= max_images <= 20:
        raise ValueError("invalid_source_batch_limit")
    def chunks(candidate):
        meta = candidate["meta"]
        with reader_factory(source) as reader:
            yield reader.image(deepcopy(candidate["image_candidate"]))
    gateway = HTTPGateway(client, lambda requested: {key: lease[key] for key in ("run_id", "lease_token")}
                          if requested == source else (_ for _ in ()).throw(GatewayError("source_lease_unavailable")))
    pipeline = CollectorPipeline(spool, gateway, chunks)
    from itertools import islice
    admitted = 0
    for candidate in islice(candidates, max_images):
        pipeline.enqueue(source, meta=candidate["meta"], image_identity=candidate["image_identity"],
                         identity_version=candidate.get("identity_version", "v1"),
                         content_version=candidate.get("content_version", "unversioned"),
                         image_candidate=candidate.get("image_candidate"))
        admitted += 1
    return {**pipeline.run_once(sources={source}, max_tasks=max_images), "registered_candidates": admitted}
