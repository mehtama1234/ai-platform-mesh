"""Durable multi-tenant trace, hop-span, and flywheel ledger store (SQLite default + Postgres ready)."""

from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from platform_mesh.config import TenantPolicy
from platform_mesh.finops import DEFAULT_MAX_TOKENS_PER_DAY, DEFAULT_MONTHLY_BUDGET_USD

VERIFIED_ANSWER_OUTCOMES: frozenset[str] = frozenset(
    {"GROUNDED", "COMPLETED", "CLINICAL_QUEUED", "CLINICAL_ESCALATED"}
)

REVIEW_ROLES: tuple[dict[str, str], ...] = (
    {
        "role_id": "security_reviewer",
        "role_label": "Security Reviewer",
        "checks": "Confirms personal details were scrubbed and no prompt trickery slipped through.",
        "code": "SEC-DLP-01",
    },
    {
        "role_id": "clinical_lead",
        "role_label": "Clinical / Domain Lead",
        "checks": "Verifies medical facts, vital signs, and care plan before release.",
        "code": "CLIN-MD-02",
    },
    {
        "role_id": "compliance_officer",
        "role_label": "Compliance Officer",
        "checks": "Confirms the tamper-evident audit chain is intact and ready for inspection.",
        "code": "CFR11-QA-03",
    },
)

REVIEW_ROLES_BY_ID: dict[str, dict[str, str]] = {r["role_id"]: r for r in REVIEW_ROLES}


class MeshStore:
    """Applies migrations/001_init.sql and persists tenant-isolated traces, spans, and flywheel runs."""

    def __init__(
        self,
        database_url: str = "sqlite:///platform_mesh.sqlite",
        migrations_dir: str | Path | None = None,
    ) -> None:
        self.database_url = database_url
        self._is_postgres = database_url.startswith("postgresql://") or database_url.startswith(
            "postgres://"
        )
        self._lock = threading.Lock()
        self._migrations_dir = (
            Path(migrations_dir)
            if migrations_dir
            else Path(__file__).resolve().parents[2] / "migrations"
        )
        self._conn: Any = None
        self._sqlite_path: str | None = None
        self._init_connection()
        self._apply_migrations()

    def _init_connection(self) -> None:
        if self._is_postgres:
            try:
                import psycopg  # type: ignore[import-not-found]
            except ImportError as exc:
                raise RuntimeError(
                    "PostgreSQL DATABASE_URL configured but 'psycopg' is not installed. "
                    "Install with: pip install 'ai-platform-mesh[postgres]'"
                ) from exc
            self._conn = psycopg.connect(self.database_url, autocommit=True)
            return

        if self.database_url.startswith("sqlite:///"):
            raw_path = self.database_url[len("sqlite:///") :]
        elif self.database_url.startswith("sqlite://"):
            raw_path = self.database_url[len("sqlite://") :]
        else:
            raw_path = self.database_url

        if raw_path != ":memory:":
            Path(raw_path).parent.mkdir(parents=True, exist_ok=True)
        self._sqlite_path = raw_path
        self._conn = sqlite3.connect(raw_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA synchronous=NORMAL;")

    def _apply_migrations(self) -> None:
        sql_file = self._migrations_dir / "001_init.sql"
        if not sql_file.exists():
            raise FileNotFoundError(f"Migration file missing: {sql_file}")
        sql = sql_file.read_text(encoding="utf-8")
        with self._lock:
            if self._is_postgres:
                with self._conn.cursor() as cur:
                    cur.execute(sql)
            else:
                self._conn.executescript(sql)
                self._conn.commit()

    def _placeholder(self) -> str:
        return "%s" if self._is_postgres else "?"

    def seed_tenants(self, tenants: dict[str, TenantPolicy]) -> None:
        now = datetime.now(UTC).isoformat()
        ph = self._placeholder()
        sql = (
            f"INSERT INTO tenants (tenant_id, display_name, tier, rate_limit_rpm, api_key_hash, created_at) "
            f"VALUES ({ph}, {ph}, {ph}, {ph}, {ph}, {ph}) "
            f"ON CONFLICT (tenant_id) DO UPDATE SET "
            f"display_name = excluded.display_name, tier = excluded.tier, "
            f"rate_limit_rpm = excluded.rate_limit_rpm, api_key_hash = excluded.api_key_hash"
        )
        with self._lock:
            cur = self._conn.cursor()
            for t in tenants.values():
                key_hash = hashlib.sha256(t.api_key.encode("utf-8")).hexdigest()
                cur.execute(
                    sql,
                    (t.tenant_id, t.display_name, t.tier, t.rate_limit_rpm, key_hash, now),
                )
            if not self._is_postgres:
                self._conn.commit()

    def record_trace(
        self,
        *,
        trace_id: str,
        request_id: str,
        tenant_id: str,
        workflow: str,
        outcome: str,
        status_code: int,
        total_latency_ms: float,
        firewall_decision: str | None,
        inferlens_backend: str | None,
        failover_triggered: bool,
        rag_abstained: bool,
        citation_count: int,
        clinical_case_id: str | None,
        phi_redactions: int,
        summary: dict[str, Any],
        spans: list[dict[str, Any]],
    ) -> None:
        now = datetime.now(UTC).isoformat()
        ph = self._placeholder()
        trace_sql = (
            f"INSERT INTO mesh_traces ("
            f"trace_id, request_id, tenant_id, workflow, outcome, status_code, total_latency_ms, "
            f"firewall_decision, inferlens_backend, failover_triggered, rag_abstained, "
            f"citation_count, clinical_case_id, phi_redactions, created_at, summary_json"
            f") VALUES ({', '.join([ph] * 16)})"
        )
        span_sql = (
            f"INSERT INTO hop_spans ("
            f"span_id, trace_id, parent_span_id, tenant_id, hop_name, service_url, "
            f"status_code, outcome, latency_ms, started_at, metadata_json"
            f") VALUES ({', '.join([ph] * 11)})"
        )
        with self._lock:
            cur = self._conn.cursor()
            cur.execute(
                trace_sql,
                (
                    trace_id,
                    request_id,
                    tenant_id,
                    workflow,
                    outcome,
                    status_code,
                    round(total_latency_ms, 3),
                    firewall_decision,
                    inferlens_backend,
                    1 if failover_triggered else 0,
                    1 if rag_abstained else 0,
                    citation_count,
                    clinical_case_id,
                    phi_redactions,
                    now,
                    json.dumps(summary, default=str),
                ),
            )
            for sp in spans:
                cur.execute(
                    span_sql,
                    (
                        sp["span_id"],
                        trace_id,
                        sp.get("parent_span_id"),
                        tenant_id,
                        sp["hop_name"],
                        sp["service_url"],
                        sp["status_code"],
                        sp["outcome"],
                        round(float(sp["latency_ms"]), 3),
                        sp["started_at"],
                        json.dumps(sp.get("metadata", {}), default=str),
                    ),
                )
            if not self._is_postgres:
                self._conn.commit()

    def list_traces(self, tenant_id: str, limit: int = 25) -> list[dict[str, Any]]:
        ph = self._placeholder()
        trace_sql = (
            f"SELECT trace_id, request_id, tenant_id, workflow, outcome, status_code, "
            f"total_latency_ms, firewall_decision, inferlens_backend, failover_triggered, "
            f"rag_abstained, citation_count, clinical_case_id, phi_redactions, created_at, summary_json "
            f"FROM mesh_traces WHERE tenant_id = {ph} ORDER BY created_at DESC LIMIT {ph}"
        )
        span_sql = (
            f"SELECT span_id, trace_id, parent_span_id, hop_name, service_url, "
            f"status_code, outcome, latency_ms, started_at, metadata_json "
            f"FROM hop_spans WHERE trace_id = {ph} ORDER BY started_at ASC"
        )
        with self._lock:
            cur = self._conn.cursor()
            cur.execute(trace_sql, (tenant_id, limit))
            rows = cur.fetchall()
            results: list[dict[str, Any]] = []
            for row in rows:
                item = dict(row) if not self._is_postgres else self._row_to_dict(cur, row)
                item["failover_triggered"] = bool(item["failover_triggered"])
                item["rag_abstained"] = bool(item["rag_abstained"])
                item["summary"] = json.loads(item.pop("summary_json"))
                cur.execute(span_sql, (item["trace_id"],))
                span_rows = cur.fetchall()
                spans = []
                for srow in span_rows:
                    sd = dict(srow) if not self._is_postgres else self._row_to_dict(cur, srow)
                    sd["metadata"] = json.loads(sd.pop("metadata_json"))
                    spans.append(sd)
                item["spans"] = spans
                results.append(item)
            return results

    def get_trace(self, tenant_id: str, trace_id: str) -> dict[str, Any] | None:
        ph = self._placeholder()
        trace_sql = (
            f"SELECT trace_id, request_id, tenant_id, workflow, outcome, status_code, "
            f"total_latency_ms, firewall_decision, inferlens_backend, failover_triggered, "
            f"rag_abstained, citation_count, clinical_case_id, phi_redactions, created_at, summary_json "
            f"FROM mesh_traces WHERE tenant_id = {ph} AND trace_id = {ph} LIMIT 1"
        )
        span_sql = (
            f"SELECT span_id, trace_id, parent_span_id, hop_name, service_url, "
            f"status_code, outcome, latency_ms, started_at, metadata_json "
            f"FROM hop_spans WHERE trace_id = {ph} ORDER BY started_at ASC"
        )
        with self._lock:
            cur = self._conn.cursor()
            cur.execute(trace_sql, (tenant_id, trace_id))
            row = cur.fetchone()
            if row is None:
                return None
            item = dict(row) if not self._is_postgres else self._row_to_dict(cur, row)
            item["failover_triggered"] = bool(item["failover_triggered"])
            item["rag_abstained"] = bool(item["rag_abstained"])
            item["summary"] = json.loads(item.pop("summary_json"))
            cur.execute(span_sql, (item["trace_id"],))
            span_rows = cur.fetchall()
            spans = []
            for srow in span_rows:
                sd = dict(srow) if not self._is_postgres else self._row_to_dict(cur, srow)
                sd["metadata"] = json.loads(sd.pop("metadata_json"))
                spans.append(sd)
            item["spans"] = spans
            return item

    def record_flywheel_run(self, record: dict[str, Any]) -> None:
        now = datetime.now(UTC).isoformat()
        ph = self._placeholder()
        sql = (
            f"INSERT INTO flywheel_runs ("
            f"run_id, tenant_id, trace_id, source_cases_count, train_records_count, "
            f"cleaned_records_count, duplicate_rate, leakage_rate, uncleaned_win_rate, "
            f"cleaned_win_rate, win_rate_delta, best_beta, kl_divergence, "
            f"ledger_entry_id, ledger_entry_hash, created_at, payload_json"
            f") VALUES ({', '.join([ph] * 17)})"
        )
        with self._lock:
            cur = self._conn.cursor()
            cur.execute(
                sql,
                (
                    record["run_id"],
                    record["tenant_id"],
                    record["trace_id"],
                    record["source_cases_count"],
                    record["train_records_count"],
                    record["cleaned_records_count"],
                    record["duplicate_rate"],
                    record["leakage_rate"],
                    record["uncleaned_win_rate"],
                    record["cleaned_win_rate"],
                    record["win_rate_delta"],
                    record["best_beta"],
                    record["kl_divergence"],
                    record.get("ledger_entry_id"),
                    record.get("ledger_entry_hash"),
                    now,
                    json.dumps(record, default=str),
                ),
            )
            if not self._is_postgres:
                self._conn.commit()

    def list_flywheel_runs(self, tenant_id: str, limit: int = 20) -> list[dict[str, Any]]:
        ph = self._placeholder()
        sql = (
            f"SELECT run_id, tenant_id, trace_id, source_cases_count, train_records_count, "
            f"cleaned_records_count, duplicate_rate, leakage_rate, uncleaned_win_rate, "
            f"cleaned_win_rate, win_rate_delta, best_beta, kl_divergence, "
            f"ledger_entry_id, ledger_entry_hash, created_at "
            f"FROM flywheel_runs WHERE tenant_id = {ph} ORDER BY created_at DESC LIMIT {ph}"
        )
        with self._lock:
            cur = self._conn.cursor()
            cur.execute(sql, (tenant_id, limit))
            rows = cur.fetchall()
            return [
                dict(r) if not self._is_postgres else self._row_to_dict(cur, r) for r in rows
            ]

    def get_role_signoffs(self, case_id: str) -> dict[str, Any]:
        ph = self._placeholder()
        sql = (
            f"SELECT case_id, role_id, role_label, tenant_id, status, signer_name, "
            f"decision, rationale, signed_at, signature_digest "
            f"FROM role_signoffs WHERE case_id = {ph}"
        )
        with self._lock:
            cur = self._conn.cursor()
            cur.execute(sql, (case_id,))
            rows = cur.fetchall()
            signed_by_role: dict[str, dict[str, Any]] = {}
            for row in rows:
                item = dict(row) if not self._is_postgres else self._row_to_dict(cur, row)
                signed_by_role[item["role_id"]] = item

        roles: list[dict[str, Any]] = []
        signed_count = 0
        for spec in REVIEW_ROLES:
            rid = spec["role_id"]
            rec = signed_by_role.get(rid)
            if rec is not None and rec.get("status") == "SIGNED":
                signed_count += 1
                roles.append(
                    {
                        "role_id": rid,
                        "role_label": spec["role_label"],
                        "checks": spec["checks"],
                        "code": spec["code"],
                        "status": "SIGNED",
                        "signer_name": rec["signer_name"],
                        "decision": rec["decision"],
                        "rationale": rec["rationale"],
                        "signed_at": rec["signed_at"],
                        "signature_digest": rec["signature_digest"],
                    }
                )
            else:
                roles.append(
                    {
                        "role_id": rid,
                        "role_label": spec["role_label"],
                        "checks": spec["checks"],
                        "code": spec["code"],
                        "status": "WAITING",
                        "signer_name": None,
                        "decision": None,
                        "rationale": None,
                        "signed_at": None,
                        "signature_digest": None,
                    }
                )
        return {
            "case_id": case_id,
            "signed_count": signed_count,
            "total_roles": len(REVIEW_ROLES),
            "ready_for_release": signed_count == len(REVIEW_ROLES),
            "roles": roles,
        }

    def record_role_signoff(
        self,
        *,
        case_id: str,
        role_id: str,
        tenant_id: str,
        signer_name: str,
        decision: str,
        rationale: str,
        signature_digest: str,
        signed_at: str | None = None,
    ) -> dict[str, Any]:
        spec = REVIEW_ROLES_BY_ID.get(role_id)
        if spec is None:
            raise ValueError(f"Unknown review role: {role_id}")
        now = signed_at or datetime.now(UTC).isoformat()
        ph = self._placeholder()
        sql = (
            f"INSERT INTO role_signoffs ("
            f"case_id, role_id, role_label, tenant_id, status, signer_name, "
            f"decision, rationale, signed_at, signature_digest"
            f") VALUES ({', '.join([ph] * 10)}) "
            f"ON CONFLICT (case_id, role_id) DO UPDATE SET "
            f"tenant_id = excluded.tenant_id, status = excluded.status, "
            f"signer_name = excluded.signer_name, decision = excluded.decision, "
            f"rationale = excluded.rationale, signed_at = excluded.signed_at, "
            f"signature_digest = excluded.signature_digest"
        )
        with self._lock:
            cur = self._conn.cursor()
            cur.execute(
                sql,
                (
                    case_id,
                    role_id,
                    spec["role_label"],
                    tenant_id,
                    "SIGNED",
                    signer_name,
                    decision,
                    rationale,
                    now,
                    signature_digest,
                ),
            )
            if not self._is_postgres:
                self._conn.commit()
        return self.get_role_signoffs(case_id)

    def record_eval_run(self, scorecard: dict[str, Any]) -> None:
        now = str(scorecard.get("timestamp_utc") or datetime.now(UTC).isoformat())
        metrics = scorecard.get("metrics") or {}
        ph = self._placeholder()
        sql = (
            f"INSERT INTO eval_runs ("
            f"run_id, tenant_id, gate_verdict, total_probes, passed_probes, failed_probes, "
            f"security_block_rate, phi_leak_count, grounded_citation_rate, "
            f"abstention_accuracy, p95_latency_ms, scorecard_sha256, created_at, scorecard_json"
            f") VALUES ({', '.join([ph] * 14)})"
        )
        with self._lock:
            cur = self._conn.cursor()
            cur.execute(
                sql,
                (
                    scorecard["run_id"],
                    scorecard["tenant_id"],
                    scorecard["gate_verdict"],
                    int(scorecard["total_probes"]),
                    int(scorecard["passed_probes"]),
                    int(scorecard["failed_probes"]),
                    float(metrics.get("security_block_rate", 0.0)),
                    int(metrics.get("phi_leak_count", 0)),
                    float(metrics.get("grounded_citation_rate", 0.0)),
                    float(metrics.get("abstention_accuracy", 0.0)),
                    float(metrics.get("p95_latency_ms", 0.0)),
                    scorecard["scorecard_sha256"],
                    now,
                    json.dumps(scorecard, default=str),
                ),
            )
            if not self._is_postgres:
                self._conn.commit()

    def list_eval_runs(self, tenant_id: str, limit: int = 20) -> list[dict[str, Any]]:
        ph = self._placeholder()
        sql = (
            f"SELECT run_id, tenant_id, gate_verdict, total_probes, passed_probes, failed_probes, "
            f"security_block_rate, phi_leak_count, grounded_citation_rate, "
            f"abstention_accuracy, p95_latency_ms, scorecard_sha256, created_at "
            f"FROM eval_runs WHERE tenant_id = {ph} ORDER BY created_at DESC LIMIT {ph}"
        )
        with self._lock:
            cur = self._conn.cursor()
            cur.execute(sql, (tenant_id, limit))
            rows = cur.fetchall()
            return [
                dict(r) if not self._is_postgres else self._row_to_dict(cur, r) for r in rows
            ]

    def get_eval_run(self, tenant_id: str, run_id: str) -> dict[str, Any] | None:
        ph = self._placeholder()
        sql = (
            f"SELECT scorecard_json FROM eval_runs "
            f"WHERE tenant_id = {ph} AND run_id = {ph} LIMIT 1"
        )
        with self._lock:
            cur = self._conn.cursor()
            cur.execute(sql, (tenant_id, run_id))
            row = cur.fetchone()
            if row is None:
                return None
            raw = row["scorecard_json"] if not self._is_postgres else row[0]
            return json.loads(raw)

    @staticmethod
    def _canonical_sha256(payload: Any) -> str:
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode(
            "utf-8"
        )
        return hashlib.sha256(encoded).hexdigest()

    def record_policy_version(
        self,
        *,
        tenant_id: str,
        policy: dict[str, Any],
        author: str = "operator",
        rationale: str = "Policy update",
    ) -> dict[str, Any]:
        now = datetime.now(UTC).isoformat()
        ph = self._placeholder()
        clean_policy = dict(policy)
        policy_json = json.dumps(clean_policy, sort_keys=True, separators=(",", ":"), default=str)
        policy_sha256 = self._canonical_sha256(clean_policy)

        with self._lock:
            cur = self._conn.cursor()
            cur.execute(
                f"SELECT COALESCE(MAX(version_num), 0) FROM policy_versions WHERE tenant_id = {ph}",
                (tenant_id,),
            )
            row = cur.fetchone()
            max_ver = int(row[0] if row is not None else 0)
            next_ver = max_ver + 1
            policy_id = f"pol_{tenant_id}_v{next_ver}"

            cur.execute(
                f"UPDATE policy_versions SET is_active = 0 WHERE tenant_id = {ph}",
                (tenant_id,),
            )
            cur.execute(
                f"INSERT INTO policy_versions ("
                f"version_num, policy_id, tenant_id, author, rationale, "
                f"policy_json, policy_sha256, is_active, created_at"
                f") VALUES ({', '.join([ph] * 9)})",
                (
                    next_ver,
                    policy_id,
                    tenant_id,
                    author,
                    rationale,
                    policy_json,
                    policy_sha256,
                    1,
                    now,
                ),
            )
            if not self._is_postgres:
                self._conn.commit()

        return {
            "version_num": next_ver,
            "policy_id": policy_id,
            "tenant_id": tenant_id,
            "author": author,
            "rationale": rationale,
            "policy": clean_policy,
            "policy_sha256": policy_sha256,
            "is_active": True,
            "created_at": now,
        }

    def ensure_baseline_policy(
        self,
        *,
        tenant_id: str,
        default_policy: dict[str, Any],
    ) -> dict[str, Any]:
        existing = self.list_policy_versions(tenant_id, limit=1)
        if existing:
            for item in existing:
                if item.get("is_active"):
                    return item
            return existing[0]
        return self.record_policy_version(
            tenant_id=tenant_id,
            policy=default_policy,
            author="system",
            rationale="Initial baseline mesh policy (v1)",
        )

    def list_policy_versions(self, tenant_id: str, limit: int = 50) -> list[dict[str, Any]]:
        ph = self._placeholder()
        sql = (
            f"SELECT version_num, policy_id, tenant_id, author, rationale, "
            f"policy_json, policy_sha256, is_active, created_at "
            f"FROM policy_versions WHERE tenant_id = {ph} "
            f"ORDER BY version_num DESC LIMIT {ph}"
        )
        with self._lock:
            cur = self._conn.cursor()
            cur.execute(sql, (tenant_id, limit))
            rows = cur.fetchall()
            results: list[dict[str, Any]] = []
            for r in rows:
                item = dict(r) if not self._is_postgres else self._row_to_dict(cur, r)
                item["is_active"] = bool(item["is_active"])
                item["policy"] = json.loads(item.pop("policy_json"))
                results.append(item)
            return results

    def get_policy_version(self, tenant_id: str, version_num: int) -> dict[str, Any] | None:
        ph = self._placeholder()
        sql = (
            f"SELECT version_num, policy_id, tenant_id, author, rationale, "
            f"policy_json, policy_sha256, is_active, created_at "
            f"FROM policy_versions WHERE tenant_id = {ph} AND version_num = {ph} LIMIT 1"
        )
        with self._lock:
            cur = self._conn.cursor()
            cur.execute(sql, (tenant_id, int(version_num)))
            row = cur.fetchone()
            if row is None:
                return None
            item = dict(row) if not self._is_postgres else self._row_to_dict(cur, row)
            item["is_active"] = bool(item["is_active"])
            item["policy"] = json.loads(item.pop("policy_json"))
            return item

    def rollback_policy_version(
        self,
        *,
        tenant_id: str,
        version_num: int,
        author: str = "operator",
        rationale: str = "",
    ) -> dict[str, Any]:
        target = self.get_policy_version(tenant_id, version_num)
        if target is None:
            raise KeyError(f"Policy version v{version_num} not found for tenant '{tenant_id}'.")
        reason = rationale.strip() if rationale else f"Rollback to rule v{version_num}"
        new_ver = self.record_policy_version(
            tenant_id=tenant_id,
            policy=dict(target["policy"]),
            author=author or "operator",
            rationale=reason,
        )
        new_ver["rolled_back_from_version"] = int(version_num)
        return new_ver

    def record_replay_run(
        self,
        *,
        replay_id: str,
        tenant_id: str,
        baseline_version: int,
        candidate_policy: dict[str, Any],
        report: dict[str, Any],
        report_sha256: str,
    ) -> None:
        now = str(report.get("timestamp_utc") or datetime.now(UTC).isoformat())
        ph = self._placeholder()
        sql = (
            f"INSERT INTO replay_runs ("
            f"replay_id, tenant_id, baseline_version, candidate_policy_json, "
            f"report_json, report_sha256, created_at"
            f") VALUES ({', '.join([ph] * 7)})"
        )
        with self._lock:
            cur = self._conn.cursor()
            cur.execute(
                sql,
                (
                    replay_id,
                    tenant_id,
                    int(baseline_version),
                    json.dumps(candidate_policy, sort_keys=True, default=str),
                    json.dumps(report, default=str),
                    report_sha256,
                    now,
                ),
            )
            if not self._is_postgres:
                self._conn.commit()

    def list_replay_runs(self, tenant_id: str, limit: int = 20) -> list[dict[str, Any]]:
        ph = self._placeholder()
        sql = (
            f"SELECT replay_id, tenant_id, baseline_version, candidate_policy_json, "
            f"report_json, report_sha256, created_at "
            f"FROM replay_runs WHERE tenant_id = {ph} ORDER BY created_at DESC LIMIT {ph}"
        )
        with self._lock:
            cur = self._conn.cursor()
            cur.execute(sql, (tenant_id, limit))
            rows = cur.fetchall()
            results: list[dict[str, Any]] = []
            for r in rows:
                item = dict(r) if not self._is_postgres else self._row_to_dict(cur, r)
                cand = json.loads(item.pop("candidate_policy_json"))
                rep = json.loads(item.pop("report_json"))
                summary = rep.get("summary") or {}
                item["candidate_policy"] = cand
                item["trace_source"] = rep.get("trace_source")
                item["total_replayed"] = summary.get("total_replayed", 0)
                item["unchanged_count"] = summary.get("unchanged_count", 0)
                item["flipped_count"] = summary.get("flipped_count", 0)
                item["recommendation"] = summary.get("recommendation")
                item["report"] = rep
                results.append(item)
            return results

    def get_tenant_budget(self, tenant_id: str) -> dict[str, Any]:
        ph = self._placeholder()
        sql = (
            f"SELECT tenant_id, monthly_budget_usd, max_tokens_per_day, hard_enforce, updated_at "
            f"FROM tenant_budgets WHERE tenant_id = {ph} LIMIT 1"
        )
        with self._lock:
            cur = self._conn.cursor()
            cur.execute(sql, (tenant_id,))
            row = cur.fetchone()
            if row is None:
                return {
                    "tenant_id": tenant_id,
                    "monthly_budget_usd": float(DEFAULT_MONTHLY_BUDGET_USD),
                    "max_tokens_per_day": int(DEFAULT_MAX_TOKENS_PER_DAY),
                    "hard_enforce": False,
                    "updated_at": None,
                }
            item = dict(row) if not self._is_postgres else self._row_to_dict(cur, row)
            item["monthly_budget_usd"] = round(float(item["monthly_budget_usd"]), 6)
            item["max_tokens_per_day"] = int(item["max_tokens_per_day"])
            item["hard_enforce"] = bool(item["hard_enforce"])
            return item

    def set_tenant_budget(
        self,
        *,
        tenant_id: str,
        monthly_budget_usd: float,
        max_tokens_per_day: int = 0,
        hard_enforce: bool = False,
    ) -> dict[str, Any]:
        now = datetime.now(UTC).isoformat()
        ph = self._placeholder()
        budget_val = round(max(0.0, float(monthly_budget_usd)), 6)
        max_tok_val = max(0, int(max_tokens_per_day))
        enforce_int = 1 if hard_enforce else 0
        sql = (
            f"INSERT INTO tenant_budgets ("
            f"tenant_id, monthly_budget_usd, max_tokens_per_day, hard_enforce, updated_at"
            f") VALUES ({', '.join([ph] * 5)}) "
            f"ON CONFLICT (tenant_id) DO UPDATE SET "
            f"monthly_budget_usd = excluded.monthly_budget_usd, "
            f"max_tokens_per_day = excluded.max_tokens_per_day, "
            f"hard_enforce = excluded.hard_enforce, "
            f"updated_at = excluded.updated_at"
        )
        with self._lock:
            cur = self._conn.cursor()
            cur.execute(sql, (tenant_id, budget_val, max_tok_val, enforce_int, now))
            if not self._is_postgres:
                self._conn.commit()
        return {
            "tenant_id": tenant_id,
            "monthly_budget_usd": budget_val,
            "max_tokens_per_day": max_tok_val,
            "hard_enforce": bool(hard_enforce),
            "updated_at": now,
        }

    def record_usage_entry(
        self,
        *,
        trace_id: str,
        tenant_id: str,
        model_source: str,
        outcome: str,
        prompt_tokens: int,
        completion_tokens: int,
        total_tokens: int,
        estimated_usd: float,
        created_at: str | None = None,
    ) -> dict[str, Any]:
        entry_id = f"usg_{secrets.token_hex(8)}"
        now = created_at or datetime.now(UTC).isoformat()
        ph = self._placeholder()
        p_tok = max(0, int(prompt_tokens))
        c_tok = max(0, int(completion_tokens))
        t_tok = max(0, int(total_tokens))
        usd = round(max(0.0, float(estimated_usd)), 8)
        sql = (
            f"INSERT INTO usage_ledger ("
            f"id, trace_id, tenant_id, model_source, outcome, "
            f"prompt_tokens, completion_tokens, total_tokens, estimated_usd, created_at"
            f") VALUES ({', '.join([ph] * 10)})"
        )
        with self._lock:
            cur = self._conn.cursor()
            cur.execute(
                sql,
                (
                    entry_id,
                    trace_id,
                    tenant_id,
                    model_source,
                    outcome,
                    p_tok,
                    c_tok,
                    t_tok,
                    usd,
                    now,
                ),
            )
            if not self._is_postgres:
                self._conn.commit()
        return {
            "id": entry_id,
            "trace_id": trace_id,
            "tenant_id": tenant_id,
            "model_source": model_source,
            "outcome": outcome,
            "prompt_tokens": p_tok,
            "completion_tokens": c_tok,
            "total_tokens": t_tok,
            "estimated_usd": usd,
            "created_at": now,
        }

    def list_usage_entries(self, tenant_id: str, limit: int = 1000) -> list[dict[str, Any]]:
        ph = self._placeholder()
        sql = (
            f"SELECT id, trace_id, tenant_id, model_source, outcome, "
            f"prompt_tokens, completion_tokens, total_tokens, estimated_usd, created_at "
            f"FROM usage_ledger WHERE tenant_id = {ph} ORDER BY created_at DESC LIMIT {ph}"
        )
        with self._lock:
            cur = self._conn.cursor()
            cur.execute(sql, (tenant_id, limit))
            rows = cur.fetchall()
            results: list[dict[str, Any]] = []
            for r in rows:
                item = dict(r) if not self._is_postgres else self._row_to_dict(cur, r)
                item["timestamp"] = item["created_at"]
                item["prompt_tokens"] = int(item["prompt_tokens"])
                item["completion_tokens"] = int(item["completion_tokens"])
                item["total_tokens"] = int(item["total_tokens"])
                item["estimated_usd"] = round(float(item["estimated_usd"]), 8)
                results.append(item)
            return results

    def get_finops_summary(self, tenant_id: str, recent_limit: int = 20) -> dict[str, Any]:
        budget = self.get_tenant_budget(tenant_id)
        entries = self.list_usage_entries(tenant_id, limit=5000)

        total_requests = len(entries)
        verified_answers = 0
        total_tokens = 0
        total_spend_usd = 0.0
        by_model: dict[str, dict[str, Any]] = {}

        for row in entries:
            if row["outcome"] in VERIFIED_ANSWER_OUTCOMES:
                verified_answers += 1
            total_tokens += row["total_tokens"]
            total_spend_usd += row["estimated_usd"]
            ms = row["model_source"]
            bucket = by_model.setdefault(
                ms,
                {
                    "requests": 0,
                    "prompt_tokens": 0,
                    "completion_tokens": 0,
                    "total_tokens": 0,
                    "estimated_usd": 0.0,
                },
            )
            bucket["requests"] += 1
            bucket["prompt_tokens"] += row["prompt_tokens"]
            bucket["completion_tokens"] += row["completion_tokens"]
            bucket["total_tokens"] += row["total_tokens"]
            bucket["estimated_usd"] = round(bucket["estimated_usd"] + row["estimated_usd"], 8)

        total_spend_usd = round(total_spend_usd, 8)
        cost_per_verified = (
            round(total_spend_usd / verified_answers, 8) if verified_answers > 0 else 0.0
        )
        budget_usd = float(budget["monthly_budget_usd"])
        max_tokens_per_day = int(budget["max_tokens_per_day"])
        budget_remaining_usd = round(max(0.0, budget_usd - total_spend_usd), 8)

        spend_util_pct = (
            (total_spend_usd / budget_usd) * 100.0
            if budget_usd > 0
            else (100.0 if total_spend_usd > 0 else 0.0)
        )
        token_util_pct = (
            (total_tokens / max_tokens_per_day) * 100.0 if max_tokens_per_day > 0 else 0.0
        )
        utilization_pct = round(max(spend_util_pct, token_util_pct), 2)
        at_or_over_cap = (
            (budget_usd > 0 and total_spend_usd >= budget_usd)
            or (max_tokens_per_day > 0 and total_tokens >= max_tokens_per_day)
            or (budget_usd == 0.0 and bool(budget["hard_enforce"]))
        )

        return {
            "tenant_id": tenant_id,
            "total_requests": total_requests,
            "verified_answers": verified_answers,
            "total_tokens": total_tokens,
            "total_spend_usd": total_spend_usd,
            "cost_per_verified_answer_usd": cost_per_verified,
            "budget_usd": budget_usd,
            "max_tokens_per_day": max_tokens_per_day,
            "budget_remaining_usd": budget_remaining_usd,
            "budget_utilization_pct": utilization_pct,
            "hard_enforce": bool(budget["hard_enforce"]),
            "at_or_over_cap": at_or_over_cap,
            "updated_at": budget["updated_at"],
            "by_model_source": by_model,
            "recent_entries": entries[:recent_limit],
        }

    @staticmethod
    def _row_to_dict(cur: Any, row: tuple[Any, ...]) -> dict[str, Any]:
        cols = [d[0] for d in cur.description]
        return dict(zip(cols, row, strict=False))

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None
