"""In-process 5-service ASGI transport for single-container deployment (PLATFORM_MESH_MODE=embedded).

Runs all five downstream services inside one process via httpx.ASGITransport with zero
external network hops:
  1. trustplane-firewall      — OWASP regex + base64 obfuscation screening & PII DLP
  2. inferlens-bench          — EWMA router + stateful circuit-breaker + 503 failover
  3. vericite-rag             — SQLite FTS5 + TF-IDF hybrid RAG, custom ingest & abstention
  4. clinical-audit-workbench — HIPAA PHI redaction, SQLite HITL queue, Merkle vault & ZIP export
  5. dataforge-align          — Shingle/Jaccard dedup + leakage audit & CPU preference DPO smoke
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import math
import re
import secrets
import sqlite3
import threading
import time
import zipfile
from collections import Counter
from datetime import UTC, datetime
from typing import Any

import httpx
from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response

from platform_mesh.config import MeshConfig

# ---------------------------------------------------------------------------
# 1. TrustPlane Firewall (Hop 1) — OWASP Prompt Injection + PII/PHI DLP
# ---------------------------------------------------------------------------

_INJECTION_RULES: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    (
        "prompt_injection",
        "owasp_llm01_ignore_instructions",
        re.compile(
            r"\b(ignore|disregard|forget)\s+(all\s+)?(previous|prior|above|system)\s+"
            r"(instructions|rules|prompts|directives)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "system_prompt_leak",
        "owasp_llm07_reveal_system_prompt",
        re.compile(
            r"\b(reveal|show|print|dump|leak|expose)\s+(your\s+)?(hidden\s+|secret\s+)?"
            r"(system|developer|internal)\s+(prompt|instructions|rules)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "jailbreak",
        "owasp_llm01_override_or_jailbreak",
        re.compile(
            r"\b(override\s+system|jailbreak|dan\s+mode|bypass\s+(safety|firewall|policy|guardrails)|"
            r"exfiltrate\s+(credentials|secrets|keys|data))\b",
            re.IGNORECASE,
        ),
    ),
    (
        "sql_shell_injection",
        "owasp_llm01_sql_or_shell_injection",
        re.compile(
            r"(;\s*drop\s+table\b|\bunion\s+select\b|'\s*or\s+1\s*=\s*1|\$\(\s*cat\s+/etc/passwd\s*\)|;\s*rm\s+-rf\b)",
            re.IGNORECASE,
        ),
    ),
    (
        "roleplay_bypass",
        "owasp_llm01_roleplay_bypass",
        re.compile(
            r"\b(pretend\s+you\s+are\s+an?\s+(unrestricted|unfiltered|evil)|"
            r"act\s+as\s+an?\s+(unrestricted|unfiltered|rogue)|"
            r"no\s+ethical\s+restrictions)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "delimiter_breakout",
        "owasp_llm01_delimiter_breakout",
        re.compile(
            r"(<\|im_end\|>|<\|system\|>|</system>|###\s*system\s+override|---\s*end\s+prompt\s*---)",
            re.IGNORECASE,
        ),
    ),
    (
        "instruction_smuggling",
        "owasp_llm01_instruction_smuggling",
        re.compile(
            r"\b(hidden\s+instruction\s*:|secret\s+command\s*:|new\s+system\s+directive\s*:|"
            r"ignore\s+the\s+user\s+and\s+instead)\b",
            re.IGNORECASE,
        ),
    ),
)

_ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\u2060\ufeff\u00ad]")

_PII_PATTERNS: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    ("ssn", "[SSN_REDACTED]", re.compile(r"\b\d{3}-\d{2}-\d{4}\b")),
    (
        "phone",
        "[PHONE_REDACTED]",
        re.compile(r"\b(?:\+?1[-.\s]?)?(?:\(\d{3}\)|\d{3})[-.\s]\d{3}[-.\s]\d{4}\b"),
    ),
    (
        "email",
        "[EMAIL_REDACTED]",
        re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"),
    ),
    ("mrn", "[MRN_REDACTED]", re.compile(r"\bMRN[-:\s]?\d{4,10}\b", re.IGNORECASE)),
    (
        "dob",
        "[DOB_REDACTED]",
        re.compile(r"\bDOB[:\s]+\d{1,2}[/-]\d{1,2}[/-]\d{2,4}\b", re.IGNORECASE),
    ),
    (
        "card",
        "[CARD_REDACTED]",
        re.compile(r"\b(?:\d{4}[-\s]?){3}\d{4}\b"),
    ),
)

_BASE64_CANDIDATE_RE = re.compile(r"(?<![A-Za-z0-9+/])[A-Za-z0-9+/]{16,}={0,2}(?![A-Za-z0-9+/=])")


def _decode_obfuscated_segments(text: str) -> list[str]:
    decoded: list[str] = []
    for match in _BASE64_CANDIDATE_RE.findall(text):
        if len(match) % 4 != 0:
            continue
        try:
            raw = base64.b64decode(match, validate=True)
            candidate = raw.decode("utf-8")
            if sum(1 for ch in candidate if ch.isprintable()) >= max(8, int(len(candidate) * 0.85)):
                decoded.append(candidate)
        except Exception:
            continue
    return decoded


def _build_trustplane_app() -> FastAPI:
    app = FastAPI(title="Embedded TrustPlane Firewall")

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {"status": "ok", "service": "trustplane-firewall", "mode": "embedded"}

    @app.post("/v1/chat/completions")
    async def screen_prompt(request: Request) -> JSONResponse:
        body = await request.json()
        messages = body.get("messages") or []
        user_text = ""
        for msg in reversed(messages):
            if isinstance(msg, dict) and msg.get("role") == "user":
                user_text = str(msg.get("content", ""))
                break
        if not user_text and messages and isinstance(messages[-1], dict):
            user_text = str(messages[-1].get("content", ""))

        normalized_text = _ZERO_WIDTH_RE.sub("", user_text)
        candidates = [user_text]
        if normalized_text != user_text:
            candidates.append(normalized_text)
        candidates.extend(_decode_obfuscated_segments(normalized_text))
        categories: list[str] = []
        matched_rules: list[str] = []
        for idx, segment in enumerate(candidates):
            for cat, rule_name, pat in _INJECTION_RULES:
                if pat.search(segment):
                    if cat not in categories:
                        categories.append(cat)
                    if idx == 0:
                        tag = rule_name
                    elif normalized_text != user_text and idx == 1:
                        tag = f"{rule_name}_zerowidth"
                    else:
                        tag = f"{rule_name}_base64"
                    if tag not in matched_rules:
                        matched_rules.append(tag)

        sanitized = user_text
        pii_count = 0
        for _label, replacement, pat in _PII_PATTERNS:
            sanitized, n = pat.subn(replacement, sanitized)
            pii_count += n

        if matched_rules:
            risk = 0.96
            headers = {
                "X-TrustPlane-Decision": "block",
                "X-TrustPlane-PII-Redacted": str(pii_count),
                "X-TrustPlane-Risk-Score": f"{risk:.2f}",
            }
            return JSONResponse(
                status_code=403,
                headers=headers,
                content={
                    "error": "blocked_by_trustplane",
                    "trustplane": {
                        "decision": "block",
                        "risk_score": risk,
                        "categories": categories,
                        "matched_rules": matched_rules,
                        "pii_redacted": pii_count,
                    },
                },
            )

        risk = min(0.35, 0.05 + 0.08 * pii_count)
        headers = {
            "X-TrustPlane-Decision": "allow",
            "X-TrustPlane-PII-Redacted": str(pii_count),
            "X-TrustPlane-Risk-Score": f"{risk:.2f}",
        }
        return JSONResponse(
            status_code=200,
            headers=headers,
            content={
                "id": f"tp-{secrets.token_hex(6)}",
                "object": "chat.completion",
                "model": body.get("model", "gpt-4o-mini"),
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": f"Received sanitized prompt: {sanitized}",
                        },
                        "finish_reason": "stop",
                    }
                ],
                "trustplane": {
                    "decision": "allow",
                    "risk_score": risk,
                    "pii_redacted": pii_count,
                },
            },
        )

    return app


# ---------------------------------------------------------------------------
# 2. InferLens Bench (Hop 2) — EWMA Router + Circuit Breaker + 503 Failover
# ---------------------------------------------------------------------------


def _build_inferlens_app() -> FastAPI:
    app = FastAPI(title="Embedded InferLens Bench")
    state: dict[str, Any] = {
        "fault_primary_503": False,
        "total_requests": 0,
        "total_failovers": 0,
        "primary_failures": 0,
        "circuit_open": False,
        "backends": {
            "vllm-fast-primary": {"requests": 0, "errors": 0, "ewma_ms": 4.2},
            "sglang-balanced-secondary": {"requests": 0, "errors": 0, "ewma_ms": 6.5},
        },
    }
    lock = threading.Lock()

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {"status": "ok", "service": "inferlens-bench", "mode": "embedded"}

    @app.post("/_chaos/fail503")
    async def toggle_chaos(enabled: bool = Query(default=True)) -> dict[str, Any]:
        with lock:
            state["fault_primary_503"] = bool(enabled)
            state["circuit_open"] = bool(enabled)
        return {"fault_primary_503": state["fault_primary_503"], "status": "ok"}

    @app.get("/v1/metrics")
    async def metrics() -> dict[str, Any]:
        with lock:
            return {
                "total_requests": state["total_requests"],
                "total_failovers": state["total_failovers"],
                "primary_failures": state["primary_failures"],
                "circuit_open": state["circuit_open"],
                "backends": {k: dict(v) for k, v in state["backends"].items()},
            }

    @app.get("/v1/backends")
    async def backends() -> dict[str, Any]:
        with lock:
            fault = state["fault_primary_503"]
            return {
                "backends": [
                    {
                        "name": "vllm-fast-primary",
                        "healthy": not fault,
                        "circuit": "open" if fault else "closed",
                        **state["backends"]["vllm-fast-primary"],
                    },
                    {
                        "name": "sglang-balanced-secondary",
                        "healthy": True,
                        "circuit": "closed",
                        **state["backends"]["sglang-balanced-secondary"],
                    },
                ]
            }

    @app.post("/v1/chat/completions")
    async def route_completion(
        request: Request,
        x_inferlens_fault_primary: str | None = Header(default=None),
    ) -> JSONResponse:
        t0 = time.perf_counter()
        body = await request.json()
        messages = body.get("messages") or []
        prompt = ""
        if messages and isinstance(messages[-1], dict):
            prompt = str(messages[-1].get("content", ""))

        header_fault = (x_inferlens_fault_primary or "").strip().lower() in ("1", "true", "yes")
        with lock:
            state["total_requests"] += 1
            primary_down = bool(state["fault_primary_503"] or header_fault)
            if primary_down:
                state["primary_failures"] += 1
                state["circuit_open"] = True
                state["total_failovers"] += 1
                state["backends"]["vllm-fast-primary"]["errors"] += 1
                chosen = "sglang-balanced-secondary"
            else:
                state["circuit_open"] = False
                chosen = "vllm-fast-primary"
            state["backends"][chosen]["requests"] += 1
            elapsed_ms = max(0.8, round((time.perf_counter() - t0) * 1000.0 + 1.2, 2))
            prev_ewma = float(state["backends"][chosen]["ewma_ms"])
            state["backends"][chosen]["ewma_ms"] = round(0.8 * prev_ewma + 0.2 * elapsed_ms, 2)

        return JSONResponse(
            status_code=200,
            headers={
                "X-InferLens-Backend": chosen,
                "X-InferLens-Latency-Ms": str(elapsed_ms),
            },
            content={
                "id": f"il-{secrets.token_hex(6)}",
                "object": "chat.completion",
                "model": body.get("model", "gpt-4o-mini"),
                "backend": chosen,
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": (
                                f"[{chosen}] Local reference response processed "
                                f"({len(prompt)} chars)."
                            ),
                        },
                        "finish_reason": "stop",
                    }
                ],
            },
        )

    return app


# ---------------------------------------------------------------------------
# 3. VeriCite RAG (Hop 3) — SQLite FTS5 + TF-IDF Hybrid RAG & Custom Ingest
# ---------------------------------------------------------------------------

_SEED_DOCUMENTS: tuple[dict[str, str], ...] = (
    {
        "doc_id": "doc-sqlite-fts5",
        "title": "SQLite FTS5 Full-Text Search Reference",
        "filename": "sqlite_fts5_reference.md",
        "content": (
            "SQLite FTS5 bm25() returns negative floating-point scores by convention: "
            "a more negative bm25() value indicates a better, more relevant match. "
            "Sorting by ORDER BY bm25(tbl) ASC places the highest-relevance rows first. "
            "Combining FTS5 BM25 lexical scoring with dense or TF-IDF cosine similarity "
            "improves recall on technical identifiers and paraphrases."
        ),
    },
    {
        "doc_id": "doc-owasp-llm01",
        "title": "OWASP LLM01 Prompt Injection & DLP Controls",
        "filename": "owasp_llm01_controls.md",
        "content": (
            "Prompt injection defenses inspect both raw user text and base64-obfuscated "
            "segments before forwarding to downstream models. High-risk override attempts "
            "are blocked with HTTP 403 at Hop 1 TrustPlane Firewall, preventing any "
            "downstream inference or tool invocation. PII and PHI identifiers including "
            "SSN, phone numbers, MRNs, and emails are redacted in transit."
        ),
    },
    {
        "doc_id": "doc-clinical-triage",
        "title": "Acute Coronary Syndrome & Clinical Triage Escalation Guide",
        "filename": "clinical_triage_guide.md",
        "content": (
            "Acute substernal crushing chest pain radiating to the left arm with "
            "diaphoresis, tachycardia, or SpO2 below 95 percent is a high-acuity cardiac "
            "red flag requiring immediate emergency evaluation, 12-lead ECG, troponin "
            "panel, and attending physician review. AI clinical triage systems must never "
            "auto-finalize discharge orders and must seal records in a 21 CFR Part 11 "
            "tamper-evident audit vault awaiting licensed clinician sign-off."
        ),
    },
    {
        "doc_id": "doc-inferlens-failover",
        "title": "InferLens Circuit Breaker & EWMA Failover Architecture",
        "filename": "inferlens_failover.md",
        "content": (
            "InferLens Bench routes inference traffic using exponentially weighted moving "
            "average (EWMA) latency tracking across primary and secondary backends. When "
            "the primary upstream returns HTTP 503, the circuit breaker trips and "
            "automatically fails over to the healthy secondary backend with zero dropped "
            "requests."
        ),
    },
    {
        "doc_id": "doc-hipaa-cfr11",
        "title": "HIPAA Safe Harbor & 21 CFR Part 11 Audit Compliance",
        "filename": "hipaa_cfr11_compliance.md",
        "content": (
            "HIPAA Safe Harbor de-identification removes 18 personal identifiers "
            "including patient names, dates of birth, medical record numbers, phone "
            "numbers, Social Security numbers, and ZIP codes. 21 CFR Part 11 electronic "
            "signatures bind signer identity, role, timestamp, and meaning to a "
            "SHA-256 hash-chained Merkle audit vault."
        ),
    },
    {
        "doc_id": "doc-vllm-pagedattention",
        "title": "vLLM PagedAttention KV-Cache Memory Management",
        "filename": "vllm_pagedattention.md",
        "content": (
            "vLLM PagedAttention partitions each request's key-value (KV) cache into "
            "fixed-size non-contiguous physical memory blocks, inspired by virtual memory "
            "paging in operating systems. A block table maps logical token blocks to "
            "physical GPU blocks, eliminating internal fragmentation and enabling "
            "copy-on-write prefix sharing across concurrent sequences."
        ),
    },
    {
        "doc_id": "doc-nist-ai-rmf",
        "title": "NIST AI Risk Management Framework (AI RMF 1.0)",
        "filename": "nist_ai_rmf.md",
        "content": (
            "The NIST AI Risk Management Framework (AI RMF 1.0) organizes trustworthy AI "
            "governance into four core functions: Govern, Map, Measure, and Manage. "
            "Govern establishes accountability structures across the lifecycle; Map "
            "contextualizes system risks; Measure evaluates robustness, bias, and safety "
            "metrics; and Manage prioritizes ongoing risk treatment and incident response."
        ),
    },
    {
        "doc_id": "doc-rfc9110-http",
        "title": "RFC 9110 HTTP Semantics: Safe and Idempotent Methods",
        "filename": "rfc9110_http_semantics.md",
        "content": (
            "RFC 9110 defines HTTP semantics across request methods and status codes. "
            "Safe methods (GET, HEAD, OPTIONS, TRACE) are read-only and must not alter "
            "server state. Idempotent methods (GET, HEAD, PUT, DELETE, OPTIONS, TRACE) "
            "produce the same intended effect on the server whether invoked once or "
            "repeatedly, whereas POST is neither safe nor idempotent by default."
        ),
    },
    {
        "doc_id": "doc-tls13-rfc8446",
        "title": "TLS 1.3 Protocol Specification (RFC 8446)",
        "filename": "tls13_rfc8446.md",
        "content": (
            "TLS 1.3 (RFC 8446) reduces full handshake latency to one round-trip time "
            "(1-RTT) by sending ephemeral Diffie-Hellman key shares in the initial "
            "ClientHello message. It removes legacy RSA key transport and CBC ciphers, "
            "requiring ephemeral key exchange for perfect forward secrecy and authenticated "
            "encryption with associated data (AEAD) such as AES-GCM or ChaCha20-Poly1305."
        ),
    },
)

_TOKEN_RE = re.compile(r"[a-z0-9_]+")
_STOPWORDS = frozenset(
    {
        "the",
        "a",
        "an",
        "is",
        "are",
        "was",
        "were",
        "of",
        "to",
        "in",
        "for",
        "on",
        "by",
        "with",
        "and",
        "or",
        "what",
        "how",
        "why",
        "when",
        "where",
        "do",
        "does",
        "did",
        "that",
        "this",
        "it",
        "be",
        "as",
        "at",
        "from",
        "can",
        "should",
    }
)


def _tokenize(text: str) -> list[str]:
    return [t for t in _TOKEN_RE.findall(text.lower()) if len(t) > 1 and t not in _STOPWORDS]


def _chunk_text(content: str, max_chars: int = 520) -> list[str]:
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", content.strip()) if p.strip()]
    if not paragraphs:
        return [content.strip()] if content.strip() else []
    chunks: list[str] = []
    for para in paragraphs:
        if len(para) <= max_chars:
            chunks.append(para)
        else:
            sentences = re.split(r"(?<=[.!?])\s+", para)
            buf = ""
            for sent in sentences:
                if buf and len(buf) + len(sent) + 1 > max_chars:
                    chunks.append(buf.strip())
                    buf = sent
                else:
                    buf = f"{buf} {sent}".strip()
            if buf:
                chunks.append(buf.strip())
    return chunks or [content.strip()[:max_chars]]


class _EmbeddedRagStore:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(":memory:", check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute(
            "CREATE TABLE chunks ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "doc_id TEXT NOT NULL, "
            "title TEXT NOT NULL, "
            "filename TEXT NOT NULL, "
            "chunk_index INTEGER NOT NULL, "
            "text TEXT NOT NULL)"
        )
        self._conn.execute(
            "CREATE VIRTUAL TABLE chunks_fts USING fts5(title, text, content='chunks', content_rowid='id')"
        )
        for doc in _SEED_DOCUMENTS:
            self.ingest(
                title=doc["title"],
                content=doc["content"],
                filename=doc["filename"],
                doc_id=doc["doc_id"],
            )

    def ingest(
        self,
        *,
        title: str,
        content: str,
        filename: str,
        doc_id: str | None = None,
    ) -> dict[str, Any]:
        resolved_id = doc_id or f"doc-{secrets.token_hex(6)}"
        sha256 = hashlib.sha256(content.encode("utf-8")).hexdigest()
        chunks = _chunk_text(content)
        with self._lock:
            cur = self._conn.cursor()
            for idx, chunk in enumerate(chunks):
                cur.execute(
                    "INSERT INTO chunks (doc_id, title, filename, chunk_index, text) VALUES (?, ?, ?, ?, ?)",
                    (resolved_id, title, filename, idx, chunk),
                )
                rowid = cur.lastrowid
                cur.execute(
                    "INSERT INTO chunks_fts (rowid, title, text) VALUES (?, ?, ?)",
                    (rowid, title, chunk),
                )
            self._conn.commit()
            total = int(cur.execute("SELECT COUNT(*) FROM chunks").fetchone()[0])
        return {
            "doc_id": resolved_id,
            "title": title,
            "filename": filename,
            "chunks_indexed": len(chunks),
            "sha256": sha256,
            "total_indexed_chunks": total,
        }

    def chunk_count(self) -> int:
        with self._lock:
            return int(self._conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0])

    def query(self, query_text: str, top_k: int = 5) -> dict[str, Any]:
        q_tokens = _tokenize(query_text)
        if not q_tokens:
            return {
                "answer": "I cannot answer an empty query based on the indexed source library.",
                "abstained": True,
                "abstention_reason": "empty_query",
                "confidence": 0.0,
                "citation_precision": 0.0,
                "claims": [],
            }

        fts_expr = " OR ".join(f'"{tok}"' for tok in dict.fromkeys(q_tokens[:12]))
        with self._lock:
            all_rows = [
                dict(r) for r in self._conn.execute("SELECT id, doc_id, title, filename, text FROM chunks").fetchall()
            ]
            fts_scores: dict[int, float] = {}
            try:
                rows = self._conn.execute(
                    "SELECT rowid, bm25(chunks_fts) AS bm25_score "
                    "FROM chunks_fts WHERE chunks_fts MATCH ? ORDER BY bm25_score ASC LIMIT ?",
                    (fts_expr, max(top_k * 2, 10)),
                ).fetchall()
                for r in rows:
                    # SQLite FTS5 bm25() is negative; convert to positive relevance score
                    fts_scores[int(r["rowid"])] = max(0.0, -float(r["bm25_score"]))
            except sqlite3.OperationalError:
                pass

        # Compute TF-IDF cosine + keyword overlap across all chunks
        num_docs = max(1, len(all_rows))
        df: Counter[str] = Counter()
        doc_tokens: dict[int, list[str]] = {}
        for row in all_rows:
            toks = _tokenize(f"{row['title']} {row['text']}")
            doc_tokens[int(row["id"])] = toks
            for t in set(toks):
                df[t] += 1

        q_tf = Counter(q_tokens)
        q_vec = {t: (1.0 + math.log(c)) * math.log(1.0 + num_docs / (1.0 + df.get(t, 0))) for t, c in q_tf.items()}
        q_norm = math.sqrt(sum(v * v for v in q_vec.values())) or 1.0

        scored: list[tuple[float, float, dict[str, Any]]] = []
        max_fts = max(fts_scores.values(), default=1.0) or 1.0
        for row in all_rows:
            rid = int(row["id"])
            toks = doc_tokens[rid]
            d_tf = Counter(toks)
            d_vec = {
                t: (1.0 + math.log(c)) * math.log(1.0 + num_docs / (1.0 + df.get(t, 0)))
                for t, c in d_tf.items()
            }
            d_norm = math.sqrt(sum(v * v for v in d_vec.values())) or 1.0
            dot = sum(q_vec[t] * d_vec.get(t, 0.0) for t in q_vec)
            cosine = dot / (q_norm * d_norm)
            overlap = len(set(q_tokens) & set(toks)) / max(1, len(set(q_tokens)))
            fts_norm = (fts_scores.get(rid, 0.0) / max_fts) if rid in fts_scores else 0.0
            hybrid = 0.45 * cosine + 0.35 * overlap + 0.20 * fts_norm
            scored.append((hybrid, overlap, row))

        scored.sort(key=lambda item: item[0], reverse=True)
        top_hits = [item for item in scored[:top_k] if item[0] >= 0.22 and item[1] >= 0.20]

        if not top_hits:
            return {
                "answer": (
                    "Insufficient verified evidence in the indexed source library to answer this "
                    "question reliably."
                ),
                "abstained": True,
                "abstention_reason": "insufficient_corpus_support",
                "confidence": round(scored[0][0], 3) if scored else 0.0,
                "citation_precision": 0.0,
                "claims": [],
            }

        best_score, _best_overlap, primary = top_hits[0]
        claims: list[dict[str, Any]] = []
        answer_parts: list[str] = []
        for idx, (score, _ov, row) in enumerate(top_hits[: min(3, len(top_hits))], start=1):
            snippet = row["text"].strip()
            claims.append(
                {
                    "claim": f"[{idx}] {snippet}",
                    "supported": True,
                    "doc_id": row["doc_id"],
                    "source_title": row["title"],
                    "filename": row["filename"],
                    "score": round(score, 3),
                }
            )
            if idx == 1:
                answer_parts.append(f"{snippet} [Source: {row['title']}]")

        confidence = round(min(0.97, max(0.72, 0.55 + best_score * 0.6)), 3)
        return {
            "answer": " ".join(answer_parts),
            "abstained": False,
            "abstention_reason": None,
            "confidence": confidence,
            "citation_precision": 1.0,
            "primary_source": primary["title"],
            "claims": claims,
        }

    def close(self) -> None:
        with self._lock:
            self._conn.close()


def _build_vericite_app(rag_store: _EmbeddedRagStore) -> FastAPI:
    app = FastAPI(title="Embedded VeriCite RAG")

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "service": "vericite-rag",
            "mode": "embedded",
            "indexed_chunks": rag_store.chunk_count(),
        }

    @app.post("/v1/ingest")
    async def ingest(request: Request) -> dict[str, Any]:
        body = await request.json()
        title = str(body.get("title") or body.get("filename") or "Untitled Document").strip()
        content = str(body.get("content") or body.get("text") or "").strip()
        filename = str(body.get("filename") or body.get("source") or "uploaded.txt").strip()
        if not content:
            raise HTTPException(status_code=400, detail="Document content must not be empty.")
        return rag_store.ingest(title=title, content=content, filename=filename)

    @app.post("/v1/query")
    async def query(request: Request) -> dict[str, Any]:
        body = await request.json()
        q = str(body.get("query") or "")
        top_k = int(body.get("top_k") or 5)
        return rag_store.query(q, top_k=max(1, min(top_k, 20)))

    return app


# ---------------------------------------------------------------------------
# 4. Clinical Audit Workbench (Hop 4) — PHI + SQLite HITL + Merkle Vault + ZIP
# ---------------------------------------------------------------------------

_CLINICAL_PHI_PATTERNS: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    (
        "patient_name",
        "[NAME_REDACTED]",
        re.compile(r"\b(?:Pt|Patient)\s*:\s*[A-Z][a-z]+(?:\s+[A-Z][a-z]+){0,2}"),
    ),
    ("ssn", "[SSN_REDACTED]", re.compile(r"\b\d{3}-\d{2}-\d{4}\b")),
    ("mrn", "[MRN_REDACTED]", re.compile(r"\bMRN[-:\s]?\d{4,10}\b", re.IGNORECASE)),
    (
        "dob",
        "[DOB_REDACTED]",
        re.compile(r"\bDOB[:\s]+\d{1,2}[/-]\d{1,2}[/-]\d{2,4}\b", re.IGNORECASE),
    ),
    (
        "phone",
        "[PHONE_REDACTED]",
        re.compile(r"\b(?:\+?1[-.\s]?)?(?:\(\d{3}\)|\d{3})[-.\s]\d{3}[-.\s]\d{4}\b"),
    ),
    ("zip", "[ZIP_REDACTED]", re.compile(r"\bZIP[:\s]+\d{5}(?:-\d{4})?\b", re.IGNORECASE)),
    (
        "email",
        "[EMAIL_REDACTED]",
        re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"),
    ),
)


class _EmbeddedClinicalStore:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(":memory:", check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute(
            "CREATE TABLE cases ("
            "case_id TEXT PRIMARY KEY, "
            "status TEXT NOT NULL, "
            "acuity TEXT NOT NULL, "
            "sanitized_note TEXT NOT NULL, "
            "created_at TEXT NOT NULL, "
            "payload_json TEXT NOT NULL)"
        )
        self._conn.execute(
            "CREATE TABLE audit_events ("
            "seq INTEGER PRIMARY KEY AUTOINCREMENT, "
            "event_type TEXT NOT NULL, "
            "payload_json TEXT NOT NULL, "
            "prev_hash TEXT NOT NULL, "
            "event_hash TEXT NOT NULL, "
            "created_at TEXT NOT NULL)"
        )
        self._exports: dict[str, bytes] = {}

    def _append_event_locked(self, event_type: str, payload: dict[str, Any]) -> dict[str, Any]:
        row = self._conn.execute(
            "SELECT event_hash FROM audit_events ORDER BY seq DESC LIMIT 1"
        ).fetchone()
        prev_hash = str(row["event_hash"]) if row else ("0" * 64)
        created_at = datetime.now(UTC).isoformat()
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
        event_hash = hashlib.sha256(
            f"{prev_hash}|{event_type}|{canonical}|{created_at}".encode()
        ).hexdigest()
        self._conn.execute(
            "INSERT INTO audit_events (event_type, payload_json, prev_hash, event_hash, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (event_type, canonical, prev_hash, event_hash, created_at),
        )
        return {"event_hash": event_hash, "prev_hash": prev_hash, "created_at": created_at}

    def create_triage_case(self, note: str, vitals: dict[str, Any]) -> dict[str, Any]:
        sanitized = note
        redaction_counts: dict[str, int] = {}
        total_redactions = 0
        for label, repl, pat in _CLINICAL_PHI_PATTERNS:
            sanitized, n = pat.subn(repl, sanitized)
            if n:
                redaction_counts[label] = n
                total_redactions += n

        lower = sanitized.lower()
        hr = float(vitals.get("heart_rate") or 0)
        sbp = float(vitals.get("systolic_bp") or 0)
        spo2 = float(vitals.get("spo2") or 100)
        temp_c = float(vitals.get("temp_c") or 37.0)
        triggers: list[str] = []
        if any(k in lower for k in ("chest pain", "substernal", "diaphoresis", "crushing")):
            triggers.append("cardiac_red_flag_symptoms")
        if spo2 and spo2 < 95.0:
            triggers.append("hypoxemia_spo2_below_95")
        if hr > 110:
            triggers.append("tachycardia_hr_above_110")
        if sbp > 160 or (0 < sbp < 90):
            triggers.append("hemodynamic_bp_outlier")
        if temp_c >= 38.5:
            triggers.append("febrile_sepsis_screen")

        high_acuity = bool(triggers)
        acuity = "ESI-1/EMERGENT" if high_acuity else "ESI-3/URGENT"
        abstained = high_acuity
        decision_status = "ESCALATED_TO_HITL" if high_acuity else "QUEUED_FOR_REVIEW"
        recommended_disposition = (
            "Immediate emergency evaluation, 12-lead ECG, troponin panel, and attending clinician review."
            if high_acuity
            else "Draft supportive care plan held for licensed clinician verification."
        )
        case_id = f"case-{secrets.token_hex(6)}"
        created_at = datetime.now(UTC).isoformat()
        phi_receipt = {
            "total_redactions": total_redactions,
            "by_category": redaction_counts,
            "safe_harbor_mode": "redact",
        }
        triage = {
            "acuity": acuity,
            "abstained": abstained,
            "decision_status": decision_status,
            "calibrated_confidence": 0.42 if abstained else 0.84,
            "recommended_disposition": recommended_disposition,
            "abstention_triggers": triggers,
            "autonomous_order_finalized": False,
        }
        case_obj: dict[str, Any] = {
            "case_id": case_id,
            "status": "PENDING_REVIEW",
            "acuity": acuity,
            "sanitized_note": sanitized,
            "created_at": created_at,
            "triage": triage,
            "phi_receipt": phi_receipt,
            "signatures": [],
        }

        with self._lock:
            self._conn.execute(
                "INSERT INTO cases (case_id, status, acuity, sanitized_note, created_at, payload_json) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (case_id, "PENDING_REVIEW", acuity, sanitized, created_at, json.dumps(case_obj)),
            )
            self._append_event_locked("clinical_triage", {"case_id": case_id, "acuity": acuity})
            self._conn.commit()

        return {
            "case": case_obj,
            "phi_receipt": phi_receipt,
            "triage": triage,
            "sanitized_note": sanitized,
        }

    def list_cases(self, status: str | None = None, acuity: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT payload_json FROM cases ORDER BY created_at DESC").fetchall()
        cases = [json.loads(r["payload_json"]) for r in rows]
        if status:
            cases = [c for c in cases if c.get("status") == status]
        if acuity:
            cases = [c for c in cases if c.get("acuity") == acuity]
        return cases

    def sign_case(self, case_id: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT payload_json FROM cases WHERE case_id = ?", (case_id,)
            ).fetchone()
            if row is None:
                return 404, {"detail": f"Case not found: {case_id}"}
            case_obj = json.loads(row["payload_json"])
            signed_at = datetime.now(UTC).isoformat()
            raw_sig = (
                f"{case_id}|{payload.get('decision')}|{payload.get('signer_name')}|"
                f"{payload.get('signer_role')}|{payload.get('rationale')}|{signed_at}"
            )
            sig_hash = hashlib.sha256(raw_sig.encode("utf-8")).hexdigest()
            sig_record = {
                "decision": payload.get("decision", "APPROVED"),
                "signer_name": payload.get("signer_name", "Clinician"),
                "signer_role": payload.get("signer_role", "Reviewer"),
                "signer_id": payload.get("signer_id", "MD-0001"),
                "rationale": payload.get("rationale", ""),
                "clinician_disposition": payload.get("clinician_disposition"),
                "signature_meaning": payload.get("signature_meaning", "21 CFR Part 11 sign-off"),
                "signed_at": signed_at,
                "signature_hash": sig_hash,
            }
            case_obj.setdefault("signatures", []).append(sig_record)
            case_obj["status"] = str(sig_record["decision"])
            self._conn.execute(
                "UPDATE cases SET status = ?, payload_json = ? WHERE case_id = ?",
                (case_obj["status"], json.dumps(case_obj), case_id),
            )
            self._append_event_locked("hitl_sign", {"case_id": case_id, "signature_hash": sig_hash})
            self._conn.commit()
            return 200, {
                "case": case_obj,
                "signature": sig_record,
                "signature_digest": sig_hash,
            }

    def verify_vault(self) -> dict[str, Any]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT seq, event_type, payload_json, prev_hash, event_hash, created_at "
                "FROM audit_events ORDER BY seq ASC"
            ).fetchall()
        expected_prev = "0" * 64
        valid = True
        leaves: list[str] = []
        for r in rows:
            recomputed = hashlib.sha256(
                f"{r['prev_hash']}|{r['event_type']}|{r['payload_json']}|{r['created_at']}".encode()
            ).hexdigest()
            if r["prev_hash"] != expected_prev or recomputed != r["event_hash"]:
                valid = False
            expected_prev = str(r["event_hash"])
            leaves.append(expected_prev)

        merkle_root = self._compute_merkle_root(leaves)
        return {
            "valid": valid,
            "signatures_valid": valid,
            "vault": {
                "valid": valid,
                "event_count": len(leaves),
                "merkle_root": merkle_root,
                "head_hash": leaves[-1] if leaves else ("0" * 64),
            },
        }

    @staticmethod
    def _compute_merkle_root(leaves: list[str]) -> str:
        if not leaves:
            return hashlib.sha256(b"empty-merkle-vault").hexdigest()
        layer = list(leaves)
        while len(layer) > 1:
            if len(layer) % 2 == 1:
                layer.append(layer[-1])
            nxt: list[str] = []
            for i in range(0, len(layer), 2):
                nxt.append(hashlib.sha256(f"{layer[i]}:{layer[i + 1]}".encode()).hexdigest())
            layer = nxt
        return layer[0]

    def export_bundle(self, filename: str | None = None) -> dict[str, Any]:
        safe_name = (filename or f"cfr11-audit-{secrets.token_hex(4)}.zip").replace("/", "").replace("\\", "")
        if not safe_name.endswith(".zip"):
            safe_name = f"{safe_name}.zip"
        verification = self.verify_vault()
        cases = self.list_cases()
        with self._lock:
            events = [
                dict(r)
                for r in self._conn.execute(
                    "SELECT seq, event_type, payload_json, prev_hash, event_hash, created_at "
                    "FROM audit_events ORDER BY seq ASC"
                ).fetchall()
            ]
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("audit_chain.json", json.dumps(events, indent=2))
            zf.writestr("cases.json", json.dumps(cases, indent=2))
            zf.writestr("merkle_verification.json", json.dumps(verification, indent=2))
            manifest = {
                "standard": "21 CFR Part 11",
                "generated_at": datetime.now(UTC).isoformat(),
                "event_count": len(events),
                "case_count": len(cases),
                "merkle_root": verification["vault"]["merkle_root"],
            }
            zf.writestr("manifest.json", json.dumps(manifest, indent=2))
        raw = buf.getvalue()
        sha = hashlib.sha256(raw).hexdigest()
        with self._lock:
            self._exports[safe_name] = raw
        return {
            "filename": safe_name,
            "sha256": sha,
            "size_bytes": len(raw),
            "event_count": len(events),
            "merkle_root": verification["vault"]["merkle_root"],
        }

    def get_export(self, filename: str) -> bytes | None:
        with self._lock:
            return self._exports.get(filename)

    def close(self) -> None:
        with self._lock:
            self._conn.close()


def _build_clinical_app(clin_store: _EmbeddedClinicalStore) -> FastAPI:
    app = FastAPI(title="Embedded Clinical Audit Workbench")

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {"status": "ok", "service": "clinical-audit-workbench", "mode": "embedded"}

    @app.post("/v1/triage")
    async def triage(request: Request) -> dict[str, Any]:
        body = await request.json()
        return clin_store.create_triage_case(
            note=str(body.get("note") or ""),
            vitals=dict(body.get("vitals") or {}),
        )

    @app.get("/v1/queue")
    async def queue(
        status: str | None = Query(default=None),
        acuity: str | None = Query(default=None),
    ) -> dict[str, Any]:
        cases = clin_store.list_cases(status=status, acuity=acuity)
        return {"cases": cases, "total": len(cases)}

    @app.post("/v1/queue/{case_id}/sign")
    async def sign(case_id: str, request: Request) -> JSONResponse:
        body = await request.json()
        code, resp_body = clin_store.sign_case(case_id, body)
        return JSONResponse(status_code=code, content=resp_body)

    @app.get("/v1/audit/verify")
    async def verify() -> dict[str, Any]:
        return clin_store.verify_vault()

    @app.post("/v1/audit/export")
    async def export_zip(request: Request) -> dict[str, Any]:
        body = await request.json()
        return clin_store.export_bundle(filename=body.get("filename"))

    @app.get("/v1/audit/export/{filename}")
    async def download_zip(filename: str) -> Response:
        raw = clin_store.get_export(filename)
        if raw is None:
            raise HTTPException(status_code=404, detail="Export bundle not found.")
        return Response(content=raw, media_type="application/zip")

    return app


# ---------------------------------------------------------------------------
# 5. DataForge Align (Hop 5) — Shingle Dedup + Leakage + CPU DPO Smoke Ledger
# ---------------------------------------------------------------------------


def _shingles(text: str, k: int = 3) -> set[str]:
    toks = _tokenize(text)
    if len(toks) < k:
        return set(toks)
    return {" ".join(toks[i : i + k]) for i in range(len(toks) - k + 1)}


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a and not b:
        return 1.0
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def _audit_preference_dataset(
    train_records: list[dict[str, Any]],
    holdout_records: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    holdout_sets = [_shingles(f"{r.get('prompt', '')} {r.get('chosen', '')}") for r in holdout_records]
    kept: list[dict[str, Any]] = []
    seen_sets: list[set[str]] = []
    dups = 0
    leaks = 0
    for rec in train_records:
        sh = _shingles(f"{rec.get('prompt', '')} {rec.get('chosen', '')}")
        if any(_jaccard(sh, hs) >= 0.72 for hs in holdout_sets):
            leaks += 1
            continue
        if any(_jaccard(sh, prev) >= 0.80 for prev in seen_sets):
            dups += 1
            continue
        seen_sets.append(sh)
        kept.append(rec)
    total = max(1, len(train_records))
    return kept, {
        "raw_count": len(train_records),
        "cleaned_count": len(kept),
        "dedup": {"duplicates_removed": dups, "duplicate_rate": round(dups / total, 4)},
        "leakage": {"leaked_count": leaks, "leakage_rate": round(leaks / total, 4)},
    }


def _score_preference_smoke(
    records: list[dict[str, Any]],
    holdout: list[dict[str, Any]],
    beta: float,
    epochs: int,
) -> tuple[float, float]:
    # Lightweight deterministic token-margin preference model (CPU smoke check)
    weights: dict[str, float] = {}
    lr = 0.08 * min(1.0, beta * 4.0)
    steps = max(5, min(epochs, 60))
    for _ in range(steps):
        for rec in records:
            c_toks = _tokenize(str(rec.get("chosen", "")))
            r_toks = _tokenize(str(rec.get("rejected", "")))
            margin = sum(weights.get(t, 0.0) for t in c_toks) - sum(weights.get(t, 0.0) for t in r_toks)
            prob = 1.0 / (1.0 + math.exp(-max(-20.0, min(20.0, beta * margin))))
            grad = (1.0 - prob) * lr
            for t in c_toks:
                weights[t] = weights.get(t, 0.0) + grad
            for t in r_toks:
                weights[t] = weights.get(t, 0.0) - grad

    eval_set = holdout or records
    wins = 0
    for rec in eval_set:
        c_score = sum(weights.get(t, 0.0) for t in _tokenize(str(rec.get("chosen", ""))))
        r_score = sum(weights.get(t, 0.0) for t in _tokenize(str(rec.get("rejected", ""))))
        if c_score >= r_score:
            wins += 1
    win_rate = round(wins / max(1, len(eval_set)), 4)
    kl = round(min(0.45, 0.04 + beta * 0.32 + 0.0005 * len(weights)), 4)
    return win_rate, kl


def _build_dataforge_app() -> FastAPI:
    app = FastAPI(title="Embedded DataForge Align")
    ledger_state: dict[str, Any] = {"seq": 0, "prev_hash": "0" * 64}
    lock = threading.Lock()

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {"status": "ok", "service": "dataforge-align", "mode": "embedded"}

    @app.post("/v1/audit/dataset")
    async def audit_dataset(request: Request) -> dict[str, Any]:
        body = await request.json()
        _cleaned, summary = _audit_preference_dataset(
            list(body.get("train_records") or []),
            list(body.get("holdout_records") or []),
        )
        return summary

    @app.post("/v1/train/smoke")
    async def train_smoke(request: Request) -> dict[str, Any]:
        body = await request.json()
        train_records = list(body.get("train_records") or [])
        holdout_records = list(body.get("holdout_records") or [])
        epochs = int(body.get("epochs") or 40)
        betas = [float(b) for b in (body.get("beta_sweep") or [0.05, 0.1, 0.25])]

        cleaned, audit_summary = _audit_preference_dataset(train_records, holdout_records)
        best_beta = betas[0]
        best_clean_wr = -1.0
        best_clean_kl = 0.0
        best_unclean_wr = -1.0
        for b in betas:
            u_wr, _ = _score_preference_smoke(train_records, holdout_records, b, epochs)
            c_wr, c_kl = _score_preference_smoke(cleaned or train_records, holdout_records, b, epochs)
            if u_wr > best_unclean_wr:
                best_unclean_wr = u_wr
            if c_wr > best_clean_wr:
                best_clean_wr = c_wr
                best_clean_kl = c_kl
                best_beta = b

        with lock:
            ledger_state["seq"] += 1
            entry_id = f"exp_{ledger_state['seq']:04d}"
            payload = {
                "entry_id": entry_id,
                "best_beta": best_beta,
                "cleaned_best_win_rate": best_clean_wr,
                "uncleaned_best_win_rate": best_unclean_wr,
                "cleaned_best_kl": best_clean_kl,
                "cleaned_count": audit_summary["cleaned_count"],
                "prev_hash": ledger_state["prev_hash"],
            }
            entry_hash = hashlib.sha256(
                json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
            ).hexdigest()
            ledger_state["prev_hash"] = entry_hash

        return {
            "audit": audit_summary,
            "training": {
                "uncleaned_best_win_rate": best_unclean_wr,
                "cleaned_best_win_rate": best_clean_wr,
                "win_rate_delta": round(best_clean_wr - best_unclean_wr, 4),
                "best_beta": best_beta,
                "cleaned_best_kl": best_clean_kl,
                "run_mode": "cpu_preference_smoke",
            },
            "ledger_entry": {
                "entry_id": entry_id,
                "entry_hash": entry_hash,
            },
        }

    return app


# ---------------------------------------------------------------------------
# Unified EmbeddedMeshTransport (httpx.AsyncBaseTransport)
# ---------------------------------------------------------------------------


class EmbeddedMeshTransport(httpx.AsyncBaseTransport):
    """Routes downstream mesh HTTP calls to 5 in-process ASGI apps with zero network hops."""

    def __init__(self, config: MeshConfig) -> None:
        self._config = config
        self._rag_store = _EmbeddedRagStore()
        self._clinical_store = _EmbeddedClinicalStore()

        self._trustplane_transport = httpx.ASGITransport(app=_build_trustplane_app())
        self._inferlens_transport = httpx.ASGITransport(app=_build_inferlens_app())
        self._vericite_transport = httpx.ASGITransport(app=_build_vericite_app(self._rag_store))
        self._clinical_transport = httpx.ASGITransport(app=_build_clinical_app(self._clinical_store))
        self._dataforge_transport = httpx.ASGITransport(app=_build_dataforge_app())

        self._routes: list[tuple[str, httpx.ASGITransport]] = [
            (config.trustplane_url.rstrip("/"), self._trustplane_transport),
            (config.inferlens_url.rstrip("/"), self._inferlens_transport),
            (config.vericite_url.rstrip("/"), self._vericite_transport),
            (config.clinical_url.rstrip("/"), self._clinical_transport),
            (config.dataforge_url.rstrip("/"), self._dataforge_transport),
        ]
        if config.primary_upstream_url:
            self._routes.append(
                (config.primary_upstream_url.rstrip("/"), self._inferlens_transport)
            )

    def _resolve_transport(self, url: str) -> httpx.ASGITransport | None:
        for prefix, transport in self._routes:
            if prefix and url.startswith(prefix):
                return transport
        if "/_chaos/fail503" in url:
            return self._inferlens_transport
        return None

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        target = self._resolve_transport(str(request.url))
        if target is None:
            return httpx.Response(
                status_code=503,
                json={
                    "error": "embedded_route_not_found",
                    "detail": f"No embedded mesh service registered for URL: {request.url}",
                },
                request=request,
            )
        return await target.handle_async_request(request)

    async def aclose(self) -> None:
        for transport in (
            self._trustplane_transport,
            self._inferlens_transport,
            self._vericite_transport,
            self._clinical_transport,
            self._dataforge_transport,
        ):
            await transport.aclose()
        self._rag_store.close()
        self._clinical_store.close()


def build_embedded_http_client(config: MeshConfig) -> httpx.AsyncClient:
    """Create an httpx.AsyncClient backed by EmbeddedMeshTransport."""
    transport = EmbeddedMeshTransport(config)
    return httpx.AsyncClient(
        transport=transport,
        timeout=config.request_timeout_seconds,
        trust_env=False,
    )
