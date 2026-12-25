"""Durable single-account journal. Ambiguous create responses are never retried."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import threading
import uuid

from PIL import Image

from .cli import ProviderError
from .models import Generation, JobRequest, LimitUpdate, MODELS, provider_model
from .inputs import Inputs


class GatewayError(RuntimeError):
    def __init__(self, code, status=409):
        self.code, self.status = code, status
        super().__init__(code)


def now():
    return datetime.now(UTC).isoformat()


def valid_transaction_cursor(value):
    return (isinstance(value, str) and bool(value) and
            not any(ord(char) < 32 or ord(char) == 127 or 0xD800 <= ord(char) <= 0xDFFF for char in value) and
            len(value.encode("utf-8")) <= 2048)


class Gateway:
    def __init__(self, root: Path, cli, *, binding: str, organization: str,
                 workspace: str, credit_limit: int = 0, submission_limit: int = 0,
                 max_concurrent: int | None = None,
                 media=None, network_proxies=None):
        if (min(credit_limit, submission_limit) < 0
                or (max_concurrent is not None and max_concurrent < 0)):
            raise ValueError("invalid_limits")
        if not all((binding, organization, workspace)):
            raise ValueError("account_binding_required")
        self.accepting = True
        self.root, self.cli = root, cli
        self.binding, self.organization, self.workspace = binding, organization, workspace
        initial = LimitUpdate(binding_id=binding, revision=1, credit_limit=str(credit_limit),
                              submission_limit=submission_limit, operation_id="initial-limits")
        self.max_concurrent = max_concurrent if (max_concurrent is not None and max_concurrent > 0) else None
        self.media = media
        self.network_proxies = network_proxies
        self._lock = threading.RLock()
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.inputs = Inputs(root / "inputs")
        self.receipts = root / "create-receipts"
        self.receipts.mkdir(exist_ok=True, mode=0o700)
        with self.db() as db:
            db.execute("CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, digest TEXT NOT NULL, record TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS binding (id INTEGER PRIMARY KEY CHECK(id=1), value TEXT NOT NULL)")
            identity = json.dumps([binding, organization, workspace])
            old = db.execute("SELECT value FROM binding WHERE id=1").fetchone()
            if old and old[0] != identity:
                raise GatewayError("account_binding_changed")
            db.execute("INSERT OR IGNORE INTO binding VALUES(1, ?)", (identity,))
            db.execute("CREATE TABLE IF NOT EXISTS limits (id INTEGER PRIMARY KEY CHECK(id=1), record TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS limit_operations "
                       "(id TEXT PRIMARY KEY, digest TEXT NOT NULL, record TEXT NOT NULL)")
            # Environment limits initialize new journals only; a restart must
            # never discard a management update or reset existing reservations.
            initial_record = initial.model_dump(exclude={"operation_id"})
            initial_record.update(updated_at=now(), updated_by=None)
            db.execute("INSERT OR IGNORE INTO limits VALUES(1, ?)", (json.dumps(initial_record),))
            # Any process death after durable intent may already have spent credits.
            for row in db.execute("SELECT record FROM jobs").fetchall():
                record = json.loads(row[0])
                if record["stage"] == "collecting":
                    record.update(status="failed", stage="collection_failed", error="collection_interrupted",
                                  generation_state="completed", updated_at=now())
                    self.save(db, record)
                if record["stage"] == "submitting":
                    record.update(stage="submission_unknown", error="submission_unknown", updated_at=now())
                    self.save(db, record)
        os.chmod(root / "jobs.sqlite3", 0o600)
        from .accounts import BoundAccount
        self.channel_account = BoundAccount(self)
        if hasattr(self.cli, "proxy_resolver") and self.cli.proxy_resolver is None and getattr(self.cli, "_proxy", None) is None:
            self.cli.proxy_resolver = self.resolve_proxy_url
        if self.media is not None and hasattr(self.media, "proxy_resolver") and self.media.proxy_resolver is None and getattr(self.media, "_proxy", None) is None:
            self.media.proxy_resolver = self.resolve_proxy_url

    def list_proxies(self):
        if self.network_proxies is None:
            return {"schema_version": 1, "items": []}
        return self.network_proxies.list(self.organization)

    def validate_proxy_reference(self, reference: dict):
        from .network_proxies import proxy_reference
        ref = proxy_reference(reference)
        if ref["mode"] == "direct":
            return None
        if self.network_proxies is None:
            raise GatewayError("proxy_unavailable", 502)
        return self.network_proxies.resolve_url(self.organization, ref)

    def resolve_proxy_url(self) -> str | None:
        return self.validate_proxy_reference(self.channel_account.get().get("proxy"))

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.root / "jobs.sqlite3", timeout=120)
        try:
            db.execute("PRAGMA synchronous=FULL")
            with db:
                db.execute("BEGIN IMMEDIATE")
                yield db
        finally:
            db.close()

    @staticmethod
    def save(db, record):
        db.execute("UPDATE jobs SET record=? WHERE id=?", (json.dumps(record), record["request_id"]))

    def load(self, request_id):
        with self.db() as db:
            row = db.execute("SELECT record FROM jobs WHERE id=?", (request_id,)).fetchone()
        if not row:
            raise GatewayError("job_not_found", 404)
        return json.loads(row[0])

    @staticmethod
    def _limits(db):
        row = db.execute("SELECT record FROM limits WHERE id=1").fetchone()
        if not row:
            raise GatewayError("limits_unavailable", 503)
        return json.loads(row[0])

    def limits(self):
        with self.db() as db:
            value = self._limits(db)
            jobs = [json.loads(row[0]) for row in db.execute("SELECT record FROM jobs")]
            def total(rows):
                quotes = [job["quoted_credits"] for job in rows]
                if None in quotes:
                    return None
                return str(sum((Decimal(str(amount)) for amount in quotes), Decimal(0)))
            reserved = total(job for job in jobs if job["stage"] != "not_accepted")
            active = [job for job in jobs if job["status"] not in {"completed", "failed"}]
            value.update(submitted_count=len(jobs), reserved_credits=reserved,
                         active_count=len(active),
                         concurrency_used=sum(job["stage"] != "submission_unknown" for job in active),
                         active_reserved_credits=total(active),
                         # Legacy field now reflects account availability only.
                         budget_available=self.channel_account.read(db)['status'] == 'active',
                         enforcement='retired')
            return value

    def activity(self):
        """Installation-wide occupancy for the channel contract upgrade gate.

        Any job that has not reached a terminal status counts as in flight, so an
        unfamiliar status blocks an upgrade instead of being ignored.
        """
        with self.db() as db:
            jobs = [json.loads(row[0]) for row in db.execute("SELECT record FROM jobs")]
        active = [job for job in jobs if job.get("status") not in {"completed", "failed"}]
        return {"schema_version": 1, "scope": "installation",
                "submitted_count": len(jobs), "active_count": len(active)}

    def update_limits(self, change: LimitUpdate, *, user_id: str, organization_id: str, station_id: str):
        # The management listener supplies these identities only after checking
        # its Studio service credential. No identity comes from the request body.
        if change.binding_id != self.binding or organization_id != self.organization:
            raise GatewayError("account_access_denied", 403)
        if not user_id or not station_id or len(user_id) > 128 or len(station_id) > 128:
            raise GatewayError("account_access_denied", 403)
        actor = {"user_id": user_id, "organization_id": organization_id, "station_id": station_id}
        payload = {"change": change.model_dump(), "actor": actor}
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
        with self._lock, self.db() as db:
            prior = db.execute("SELECT digest,record FROM limit_operations WHERE id=?", (change.operation_id,)).fetchone()
            if prior:
                if prior[0] != digest:
                    raise GatewayError("idempotency_conflict")
                return json.loads(prior[1])["after"]
            before = self._limits(db)
            if change.revision != before["revision"]:
                raise GatewayError("limits_revision_conflict")
            after = change.model_dump(exclude={"operation_id"})
            after.update(revision=before["revision"] + 1, updated_at=now(), updated_by=user_id)
            audit = {"actor": actor, "before": before, "after": after}
            db.execute("UPDATE limits SET record=? WHERE id=1", (json.dumps(after),))
            db.execute("INSERT INTO limit_operations VALUES(?,?,?)", (change.operation_id, digest, json.dumps(audit)))
            return after

    def check_binding(self):
        path = self.cli.state / "binding.json"
        try:
            actual = json.loads(path.read_text(encoding="utf-8"))
            if actual.get("workspace_id") != self.workspace:
                raise ValueError
        except (OSError, ValueError, AttributeError):
            raise GatewayError("authorization_required", 503) from None
        # Verify the CLI actually selected the bound workspace, not just our metadata.
        value = self.cli.run(["workspace", "status"])
        if self.workspace == "personal":
            if value != {"context": "personal", "workspace_id": None}:
                raise GatewayError("workspace_binding_mismatch", 503)
            return
        def matches(item):
            if not isinstance(item, dict):
                return False
            return any((key in {"id", "workspace_id", "active_workspace_id"} and val == self.workspace)
                       or (isinstance(val, dict) and matches(val)) for key, val in item.items())
        if not matches(value):
            raise GatewayError("workspace_binding_mismatch", 503)

    def account(self):
        with self._lock:
            return self._account()

    def _account(self):
        self.check_binding()
        data = self.cli.run(["account", "status"])
        if isinstance(data, dict) and "credits" in data and data["credits"] is None:
            return None
        if (not isinstance(data, dict) or type(data.get("credits")) not in (int, float) or
                not math.isfinite(data["credits"]) or data["credits"] < 0):
            raise ProviderError("provider_protocol_error")
        return {"credits": data["credits"], "plan": str(data.get("subscription_plan_type", "unknown")),
                "binding_id": self.binding, "authorized": True}

    def transactions(self):
        """Recent account snapshot, never an inferred task-level charge."""
        return self.transaction_page()["items"]

    def transaction_page(self, cursor=None, page_size=20):
        """One actual provider page; local journal cursors never enter this call."""
        if (type(page_size) is not int or not 1 <= page_size <= 100 or
                cursor is not None and not valid_transaction_cursor(cursor)):
            raise GatewayError("invalid_request", 422)
        with self._lock:
            self.check_binding()
            args = ["account", "transactions", "--size", str(page_size)]
            if cursor is not None:
                args.extend(["--cursor", cursor])
            data = self.cli.run(args)
            if not isinstance(data, dict) or not isinstance(data.get("items"), list) or len(data["items"]) > page_size:
                raise ProviderError("provider_protocol_error")
            items = []
            for item in data["items"]:
                try:
                    if (not isinstance(item, dict) or type(item.get("credits")) not in (int, float)
                            or not math.isfinite(item["credits"]) or abs(item["credits"]) > 10**12
                            or not isinstance(item.get("created_at"), str) or len(item["created_at"]) > 64):
                        raise ValueError
                    created = datetime.fromisoformat(item["created_at"])
                    if created.tzinfo is None:
                        raise ValueError
                    action = item.get("action") if item.get("action") in ("grant", "spend") else "other"
                    items.append({"action": action,
                                  "direction": {"grant": "credit", "spend": "debit"}.get(action, "unknown"),
                                  "created_at": created.astimezone(UTC).isoformat(),
                                  "credits": str(Decimal(str(item["credits"]))),
                                  "source": "provider_transactions"})
                except (ValueError, TypeError, OverflowError):
                    raise ProviderError("provider_protocol_error") from None
            # Only explicitly returned pagination facts are interpreted. A short
            # page or an absent field is never evidence of the end of history.
            # The observed CLI schema names its candidate next-page token
            # `cursor`; retain compatibility with explicit `next_cursor`.
            cursors = []
            for key in ("cursor", "next_cursor"):
                if key not in data:
                    continue
                value = data[key]
                if value == "":
                    value = None
                if value is not None and not valid_transaction_cursor(value):
                    raise ProviderError("provider_protocol_error")
                cursors.append(value)
            if len(cursors) == 2 and cursors[0] != cursors[1]:
                raise ProviderError("provider_protocol_error")
            next_cursor, has_more = cursors[0] if cursors else None, data.get("has_more")
            if "has_more" in data and type(has_more) is not bool:
                raise ProviderError("provider_protocol_error")
            if has_more is False and next_cursor is not None or has_more is True and cursors and next_cursor is None:
                raise ProviderError("provider_protocol_error")
            pagination = {"status": "known" if next_cursor is not None or "has_more" in data else "unknown",
                          "next_cursor": next_cursor, "has_more": has_more}

            def field_types(values):
                # Diagnostic schema only: no unknown supplier values, prompts,
                # account identifiers or arbitrary dynamic keys are returned.
                fields = {}
                for value in values:
                    for key, entry in value.items():
                        if (not isinstance(key, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", key)
                                or re.search(r"token|secret|password|credential|authorization|email", key)):
                            continue
                        kind = ("null" if entry is None else "boolean" if type(entry) is bool else
                                "number" if type(entry) in (int, float) else "string" if isinstance(entry, str) else
                                "array" if isinstance(entry, list) else "object" if isinstance(entry, dict) else "unknown")
                        fields.setdefault(key, set()).add(kind)
                return [{"name": key, "type": "|".join(sorted(fields[key]))} for key in sorted(fields)[:32]]

            return {"items": items, "pagination": pagination,
                    "coverage": {"kind": "recent_window" if cursor is None else "provider_page", "page_size": page_size},
                    "schema": {"fields": field_types([data]), "item_fields": field_types(data["items"])}}

    def _validate_frame(self, frame, aspect_ratio):
        data = frame.content()
        try:
            with Image.open(io.BytesIO(data)) as image:
                if (image.format.lower() != frame.format or
                        getattr(image, "n_frames", 1) != 1 or image.width * image.height > 16 * 1024 * 1024):
                    raise ValueError
                width, height = image.size
                a, b = map(int, aspect_ratio.split(":"))
                if abs(width * b - height * a) > max(a, b):
                    raise ValueError
                image.verify()
        except (OSError, ValueError, Image.DecompressionBombError):
            raise GatewayError("source_integrity_failed", 400) from None
        return data

    @contextmanager
    def source(self, generation):
        if generation.source is None:
            yield None
            return
        data = self._validate_frame(generation.source, generation.aspect_ratio)
        import tempfile
        with tempfile.TemporaryDirectory(prefix="input-", dir=self.root) as directory:
            path = Path(directory) / ("frame." + generation.source.format)
            path.write_bytes(data)
            os.chmod(path, 0o600)
            yield path

    @contextmanager
    def frames(self, generation):
        if generation.source is None and generation.end_source is None:
            yield None, None
            return
        start_data = self._validate_frame(generation.source, generation.aspect_ratio) if generation.source else None
        end_data = self._validate_frame(generation.end_source, generation.aspect_ratio) if generation.end_source else None
        import tempfile
        with tempfile.TemporaryDirectory(prefix="input-", dir=self.root) as directory:
            start_path = None
            end_path = None
            if start_data is not None:
                start_path = Path(directory) / ("frame." + generation.source.format)
                start_path.write_bytes(start_data)
                os.chmod(start_path, 0o600)
            if end_data is not None:
                end_path = Path(directory) / ("end-frame." + generation.end_source.format)
                end_path.write_bytes(end_data)
                os.chmod(end_path, 0o600)
            yield start_path, end_path

    def reference_ids(self, generation):
        return [self.inputs.upload(ref, self.cli, self.workspace) for ref in generation.references]

    def quote(self, generation: Generation, path=None, media_ids=None, end_path=None):
        data = self.cli.run(generation.arguments("cost", path, media_ids, end_path))
        if isinstance(data, dict) and "credits" in data and data["credits"] is None:
            return None
        if (not isinstance(data, dict) or type(data.get("credits")) not in (int, float)
                or not math.isfinite(data["credits"]) or data["credits"] < 0):
            raise GatewayError("cost_not_allowed")
        return data["credits"]

    def effective_max_concurrent(self, db=None):
        if db is None:
            with self.db() as conn:
                account = self.channel_account.read(conn)
        else:
            account = self.channel_account.read(db)
        configured = (account.get("registration") or {}).get("video_concurrency")
        if type(configured) is int and configured > 0:
            return configured
        return self.max_concurrent if (self.max_concurrent is not None and self.max_concurrent > 0) else None

    def admission_reason(self, db, credits, balance):
        active = [json.loads(row[0]) for row in db.execute(
            "SELECT record FROM jobs WHERE json_extract(record,'$.status') NOT IN ('completed','failed')")]
        maximum = self.effective_max_concurrent(db)
        occupied = sum(job["stage"] != "submission_unknown" for job in active)
        if maximum is not None and occupied >= maximum:
            return "account_concurrency_exceeded"
        known = sum(job["quoted_credits"] for job in active if job["quoted_credits"] is not None)
        if (credits is None and known >= balance) or (credits is not None and known + credits > balance):
            return "insufficient_credits"
        return None

    def cost(self, generation):
        with self._lock:
            if self.channel_account.get()['status'] != 'active':
                raise GatewayError('account_disabled')
            account = self.account()
            with self.frames(generation) as (path, end_path):
                credits = self.quote(generation, path, self.reference_ids(generation), end_path)
            with self.db() as db:
                reason = self.admission_reason(db, credits, account["credits"])
            observed = datetime.now(UTC)
            return {"credits": credits, "can_submit": reason is None, "blocked_reason": reason,
                    "observed_at": observed.isoformat(), "expires_at": (observed + timedelta(seconds=60)).isoformat()}

    def submit(self, request: JobRequest):
        if request.binding_id != self.binding or request.organization_id != self.organization:
            raise GatewayError("account_access_denied", 403)
        # Image bytes never enter the durable journal, only their immutable digest.
        body = request.model_dump()
        if not request.generation.references:
            # Preserve existing durable request digests across this schema upgrade.
            body["generation"].pop("references", None)
        if request.generation.source:
            body["generation"]["source"].pop("content_base64")
        if request.generation.end_source is None:
            body["generation"].pop("end_source", None)
        else:
            body["generation"]["end_source"].pop("content_base64")
        digest = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
        with self._lock:
            with self.db() as db:
                old = db.execute("SELECT digest,record FROM jobs WHERE id=?", (request.request_id,)).fetchone()
                if old:
                    previous = json.loads(old[1])
                    if old[0] != digest:
                        # Only reconstruct the original digest when returning an existing record.
                        if "price_ceiling" not in previous:
                            raise GatewayError("idempotency_conflict")
                        legacy = dict(body, price_ceiling=previous["price_ceiling"])
                        if old[0] != hashlib.sha256(json.dumps(legacy, sort_keys=True).encode()).hexdigest():
                            raise GatewayError("idempotency_conflict")
                    return self.public(previous)
                if self.channel_account.read(db)['status'] != 'active':
                    raise GatewayError('account_disabled')
            account = self.account()
            with self.frames(request.generation) as (path, end_path):
                media_ids = self.reference_ids(request.generation)
                cost = self.quote(request.generation, path, media_ids, end_path)
                with self.db() as db:
                    if self.channel_account.read(db)['status'] != 'active':
                        raise GatewayError('account_disabled')
                    reason = self.admission_reason(db, cost, account["credits"])
                    if reason:
                        raise GatewayError(reason, 429 if reason == "account_concurrency_exceeded" else 409)
                    record = {**body, "status": "running", "stage": "submitting", "remote_id": None,
                              "reference_upload_ids": media_ids,
                              "quoted_credits": cost, "created_at": now(), "updated_at": now(), "error": None}
                    db.execute("INSERT INTO jobs VALUES(?,?,?)", (request.request_id, digest, json.dumps(record)))
                try:
                    response = self.cli.create(request.generation.arguments("create", path, media_ids, end_path),
                                               receipt=self.receipts / request.request_id)
                    # Fixed CLI 1.1.26 returns a list of job UUIDs for create.
                    identity = self.receipt_uuid(response)
                    record.update(remote_id=identity, stage="remote_pending")
                except (OSError, ProviderError, ValueError, TypeError):
                    record.update(stage="submission_unknown", error="submission_unknown")
                record["updated_at"] = now()
                with self.db() as db:
                    self.save(db, record)
                return self.public(record)

    @staticmethod
    def receipt_uuid(response):
        if not isinstance(response, list) or len(response) != 1 or not isinstance(response[0], str):
            raise ValueError("invalid_create_receipt")
        identity = str(uuid.UUID(response[0]))
        if identity != response[0]:
            raise ValueError("invalid_create_receipt")
        return identity

    def reconcile(self, request_id, *, remote_id, evidence, decision, actor):
        """An administrator attests the provider decision for this exact request."""
        intent = {"decision": decision, "remote_id": remote_id, "evidence": evidence}
        with self._lock, self.db() as db:
            row = db.execute("SELECT record FROM jobs WHERE id=?", (request_id,)).fetchone()
            if not row:
                raise GatewayError("job_not_found", 404)
            record = json.loads(row[0])
            prior = record.get("submission_reconciliation")
            if prior:
                if prior["intent"] != intent:
                    raise GatewayError("reconciliation_conflict")
                return prior
            if record["stage"] != "submission_unknown" or record.get("remote_id"):
                raise GatewayError("submission_not_unknown")
            if decision == "accepted":
                if db.execute("SELECT 1 FROM jobs WHERE json_extract(record,'$.remote_id')=?",
                              (remote_id,)).fetchone():
                    raise GatewayError("remote_id_already_bound")
                self.check_binding()
                data = self.cli.run(["generate", "get", remote_id])
                if (not isinstance(data, dict) or data.get("id") != remote_id
                        or data.get("job_type") != provider_model(record["generation"]["model"])):
                    raise GatewayError("remote_job_mismatch")
                params = data.get("params")
                if isinstance(params, dict) and "prompt" in params and params["prompt"] != record["generation"]["prompt"]:
                    raise GatewayError("remote_job_mismatch")
                record.update(stage="remote_pending", remote_id=remote_id, error=None)
                released = 0
            elif decision == "not_accepted":
                record.update(status="failed", stage="not_accepted", error="provider_not_accepted")
                released = record["quoted_credits"]
            else:
                raise GatewayError("invalid_decision", 422)
            receipt = {"request_id": request_id, "intent": intent, "actor": actor,
                       "released_credits": released, "resolved_at": now()}
            record.update(submission_reconciliation=receipt, updated_at=receipt["resolved_at"])
            self.save(db, record)
            return receipt

    def status(self, request_id):
        with self._lock:
            record = self.load(request_id)
            if record["stage"] == "submission_unknown":
                # Only the CLI invoked for this immutable local request writes its receipt.
                try:
                    with (self.receipts / record["request_id"]).open("rb") as stream:
                        raw = stream.read(257)
                    if len(raw) > 256:
                        return self.public(record)
                    identity = self.receipt_uuid(json.loads(raw))
                except (FileNotFoundError, ValueError, UnicodeError):
                    return self.public(record)
                self.reconcile(record["request_id"], remote_id=identity, evidence="original_cli_create_receipt",
                               decision="accepted", actor={"service": "higgsfield_gateway"})
                record = self.load(request_id)
            if record["stage"] == "collecting":
                # A journal write may have failed after the initial fetch.
                record.update(status="failed", stage="collection_failed", error="collection_interrupted",
                              generation_state="completed", updated_at=now())
                with self.db() as db:
                    self.save(db, record)
            if record["status"] in {"completed", "failed"}:
                return self.public(record)
            self.check_binding()
            data = self.cli.run(["generate", "get", record["remote_id"]])
            if not isinstance(data, dict) or data.get("id") != record["remote_id"] or data.get("job_type") != provider_model(record["generation"]["model"]):
                raise ProviderError("provider_protocol_error")
            status = data.get("status")
            if status == "completed":
                self.collect_result(record, data.get("result_url"))
            elif status in {"nsfw", "moderated"}:
                record.update(status="failed", stage="failed", error="provider_content_blocked")
            elif status in {"cancelled", "canceled"}:
                record.update(status="failed", stage="cancelled", generation_state="cancelled",
                              error="provider_cancelled")
            elif status in {"failed", "error"}:
                record.update(status="failed", stage="failed", error="provider_generation_failed")
            elif status in {"pending", "queued", "running", "processing", "in_progress", "created"}:
                record.update(stage="remote_pending")
            else:
                raise ProviderError("provider_protocol_error")
            record["updated_at"] = now()
            with self.db() as db:
                self.save(db, record)
            return self.public(record)

    def recover(self, request_id, operation_id):
        # Caller is the authenticated domain service after a user action.
        # Persist the attempt before any external call, including a status GET.
        if not isinstance(operation_id, str) or not re.fullmatch(r"[0-9a-f]{32}", operation_id):
            raise GatewayError("invalid_operation", 400)
        with self._lock:
            record = self.load(request_id)
            if not record.get("remote_id") or record["binding_id"] != self.binding:
                raise GatewayError("recovery_unavailable")
            attempts = record.setdefault("recoveries", {})
            inspecting = record["stage"] == "inspection_incomplete"
            if operation_id in attempts or (record.get("media") and not inspecting):
                return self.public(record)
            if record["stage"] not in {"media_rejected", "collection_failed", "inspection_incomplete"}:
                raise GatewayError("recovery_unavailable")
            attempt = dict(started_at=now(), previous_stage=record["stage"], previous_error=record.get("error"))
            attempts[operation_id] = attempt
            with self.db() as db:
                self.save(db, record)
            try:
                self.check_binding()
                if self.media is None:
                    raise ProviderError("media_collector_unavailable")
                url = None
                path = self.media.path(request_id)
                if not path.exists() and not path.with_suffix(".staged").exists():
                    if inspecting:
                        raise ProviderError("media_integrity_failed")
                    data = self.cli.run(["generate", "get", record["remote_id"]])
                    if (not isinstance(data, dict) or data.get("id") != record["remote_id"]
                            or data.get("job_type") != provider_model(record["generation"]["model"])
                            or data.get("status") != "completed"):
                        raise ProviderError("original_not_confirmed")
                    url = data.get("result_url")
                self.collect_result(record, url)
            except (OSError, ProviderError, GatewayError) as exc:
                code = getattr(exc, "code", "media_collection_failed")
                record.update(status="failed", stage="collection_failed", error=code)
            attempt.update(finished_at=now(), stage=record["stage"], error=record.get("error"))
            record["updated_at"] = attempt["finished_at"]
            with self.db() as db:
                self.save(db, record)
            return self.public(record)

    def collect_result(self, record, url):
        record.update(stage="collecting", generation_state="completed", updated_at=now())
        with self.db() as db:
            self.save(db, record)
        try:
            if self.media is None:
                raise ProviderError("media_collector_unavailable")
            result = self.media.collect(record["request_id"], url, record["generation"])
        except (ProviderError, OSError, ValueError, KeyError) as exc:
            code = exc.code if isinstance(exc, ProviderError) else "media_collection_failed"
            record.update(status="failed", stage="collection_failed", error=code)
            return
        record["media"] = result
        if result.get("integrity") != "passed":
            record.update(status="failed", stage="inspection_incomplete", error="media_integrity_unverified")
        elif result.get("validation") == "mismatch":
            # Preserve the legacy failure gate for clients that only check status.
            record.update(status="failed", stage="original_only", error="media_contract_mismatch")
        elif result.get("validation") == "passed":
            record.update(status="completed", stage="completed", error=None)
        else:
            record.update(status="failed", stage="inspection_incomplete", error="media_validation_pending")

    @staticmethod
    def public(record):
        keys = ("request_id", "binding_id", "status", "stage", "remote_id", "quoted_credits",
                "created_at", "updated_at", "error", "media")
        result = {key: record[key] for key in keys if key in record}
        stage = record["stage"]
        media = record.get("media") or {}
        generation = record.get("generation_state", {
            "remote_pending": "pending", "failed": "failed", "completed": "completed",
            "media_rejected": "completed", "collecting": "completed",
        }.get(stage, "unknown"))
        # The gateway holds a transfer copy. Only the domain service can attest
        # that an immutable Artifact version has been committed for this output.
        collection = ("staged" if media else "failed" if stage in {"media_rejected", "collection_failed"}
                      else "collecting" if stage == "collecting" else "pending")
        result["lifecycle"] = {
            "acceptance": "accepted" if record.get("remote_id") else
                          "rejected" if stage == "not_accepted" else "unknown",
            "generation": generation, "collection": collection,
            "integrity": media.get("integrity", "unverified"),
            "validation": media.get("validation", "pending"),
            "cancellation": "confirmed" if stage == "cancelled" else "unknown",
            "charged_credits": record.get("charged_credits"),
            "refunded_credits": record.get("refunded_credits"),
        }
        return result

    def capabilities(self):
        limits = self.limits()
        return {"binding_id": self.binding, "models": MODELS,
                "generation_enabled": limits["budget_available"],
                "readiness": "not_checked"}
