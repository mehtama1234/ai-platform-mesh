"""Zero-dependency Prometheus text-format (0.0.4) metrics registry."""

from __future__ import annotations

import threading
from collections import defaultdict
from typing import Any

DEFAULT_LATENCY_BUCKETS: tuple[float, ...] = (
    0.005,
    0.01,
    0.025,
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    2.5,
    5.0,
    10.0,
)


def _escape_label(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _format_labels(labels: dict[str, str]) -> str:
    if not labels:
        return ""
    parts = [f'{k}="{_escape_label(v)}"' for k, v in sorted(labels.items())]
    return "{" + ",".join(parts) + "}"


class MetricsRegistry:
    """Thread-safe Prometheus counter and histogram registry for AI Platform Mesh."""

    def __init__(self, buckets: tuple[float, ...] = DEFAULT_LATENCY_BUCKETS) -> None:
        self._lock = threading.Lock()
        self._buckets = tuple(sorted(buckets))
        self._counters: dict[str, dict[tuple[tuple[str, str], ...], float]] = defaultdict(
            lambda: defaultdict(float)
        )
        self._gauges: dict[str, dict[tuple[tuple[str, str], ...], float]] = defaultdict(
            lambda: defaultdict(float)
        )
        self._hist_buckets: dict[str, dict[tuple[tuple[str, str], ...], list[int]]] = defaultdict(
            dict
        )
        self._hist_sum: dict[str, dict[tuple[tuple[str, str], ...], float]] = defaultdict(
            lambda: defaultdict(float)
        )
        self._hist_count: dict[str, dict[tuple[tuple[str, str], ...], int]] = defaultdict(
            lambda: defaultdict(int)
        )
        self._hop_samples_ms: dict[str, list[float]] = defaultdict(list)

        self._help: dict[str, tuple[str, str]] = {
            "platform_mesh_requests_total": (
                "counter",
                "Total requests processed by AI Platform Mesh.",
            ),
            "platform_mesh_hop_latency_seconds": (
                "histogram",
                "Per-hop request latency in seconds.",
            ),
            "platform_mesh_firewall_blocks_total": (
                "counter",
                "Total prompts blocked at Hop 1 (TrustPlane Firewall).",
            ),
            "platform_mesh_failovers_total": (
                "counter",
                "Total automated upstream failovers observed at Hop 2 (InferLens Bench).",
            ),
            "platform_mesh_abstentions_total": (
                "counter",
                "Total calibrated abstentions at Hop 3 (VeriCite RAG) or Hop 4 (Clinical Audit).",
            ),
            "platform_mesh_audit_events_total": (
                "counter",
                "Total clinical audit & HITL events recorded via Hop 4.",
            ),
            "platform_mesh_flywheel_runs_total": (
                "counter",
                "Total closed-loop alignment flywheel runs executed via Hop 5 (DataForge Align).",
            ),
            "platform_mesh_release_gate_runs_total": (
                "counter",
                "Total 24-probe red-team and groundedness release gate runs executed.",
            ),
            "platform_mesh_release_gate_last_pass": (
                "gauge",
                "Latest release gate verdict per tenant (1 = PASS_RELEASE, 0 = BLOCK_RELEASE).",
            ),
            "platform_mesh_release_gate_score_ratio": (
                "gauge",
                "Latest per-family pass ratio (0.0 to 1.0) from the 24-probe release gate.",
            ),
            "platform_mesh_policy_revisions_total": (
                "counter",
                "Total immutable policy revisions recorded (updates and rollbacks).",
            ),
            "platform_mesh_replay_diffs_total": (
                "counter",
                "Total live historical trace replay diff runs executed.",
            ),
            "platform_mesh_replay_flips_total": (
                "counter",
                "Total individual trace outcomes that flipped during policy replay diffs.",
            ),
            "platform_mesh_tokens_total": (
                "counter",
                "Total prompt and completion tokens metered across AI Platform Mesh runs.",
            ),
            "platform_mesh_spend_usd_total": (
                "counter",
                "Total estimated USD spend metered across AI Platform Mesh runs.",
            ),
            "platform_mesh_budget_blocks_total": (
                "counter",
                "Total requests blocked by hard-enforced per-tenant spend or token budget caps.",
            ),
        }

    def inc_counter(self, name: str, labels: dict[str, str], amount: float = 1.0) -> None:
        key = tuple(sorted(labels.items()))
        with self._lock:
            self._counters[name][key] += amount

    def set_gauge(self, name: str, labels: dict[str, str], value: float) -> None:
        key = tuple(sorted(labels.items()))
        with self._lock:
            self._gauges[name][key] = float(value)

    def observe_latency(self, hop: str, tenant_id: str, latency_seconds: float) -> None:
        name = "platform_mesh_hop_latency_seconds"
        key = (("hop", hop), ("tenant_id", tenant_id))
        val = max(0.0, float(latency_seconds))
        with self._lock:
            counts = self._hist_buckets[name].get(key)
            if counts is None:
                counts = [0] * (len(self._buckets) + 1)
                self._hist_buckets[name][key] = counts
            for idx, bound in enumerate(self._buckets):
                if val <= bound:
                    counts[idx] += 1
            counts[-1] += 1  # +Inf
            self._hist_sum[name][key] += val
            self._hist_count[name][key] += 1
            samples = self._hop_samples_ms[hop]
            samples.append(val * 1000.0)
            if len(samples) > 1000:
                del samples[:-1000]

    def record_request(
        self,
        *,
        tenant_id: str,
        workflow: str,
        outcome: str,
        status_code: int,
    ) -> None:
        status_class = f"{status_code // 100}xx"
        self.inc_counter(
            "platform_mesh_requests_total",
            {
                "tenant_id": tenant_id,
                "workflow": workflow,
                "outcome": outcome,
                "status_class": status_class,
            },
        )

    def record_firewall_block(self, tenant_id: str, category: str = "prompt_injection") -> None:
        self.inc_counter(
            "platform_mesh_firewall_blocks_total",
            {"tenant_id": tenant_id, "category": category},
        )

    def record_failover(self, tenant_id: str, backend: str) -> None:
        self.inc_counter(
            "platform_mesh_failovers_total",
            {"tenant_id": tenant_id, "backend": backend},
        )

    def record_abstention(self, tenant_id: str, hop: str) -> None:
        self.inc_counter(
            "platform_mesh_abstentions_total",
            {"tenant_id": tenant_id, "hop": hop},
        )

    def record_audit_event(self, tenant_id: str, event_type: str) -> None:
        self.inc_counter(
            "platform_mesh_audit_events_total",
            {"tenant_id": tenant_id, "event_type": event_type},
        )

    def record_flywheel_run(self, tenant_id: str, status: str) -> None:
        self.inc_counter(
            "platform_mesh_flywheel_runs_total",
            {"tenant_id": tenant_id, "status": status},
        )

    def record_release_gate_run(
        self,
        *,
        tenant_id: str,
        verdict: str,
        family_scores: dict[str, float],
    ) -> None:
        self.inc_counter(
            "platform_mesh_release_gate_runs_total",
            {"tenant_id": tenant_id, "verdict": verdict},
        )
        self.set_gauge(
            "platform_mesh_release_gate_last_pass",
            {"tenant_id": tenant_id},
            1.0 if verdict == "PASS_RELEASE" else 0.0,
        )
        for family, ratio in family_scores.items():
            self.set_gauge(
                "platform_mesh_release_gate_score_ratio",
                {"tenant_id": tenant_id, "family": family},
                float(ratio),
            )

    def record_policy_revision(self, *, tenant_id: str, action: str = "update") -> None:
        self.inc_counter(
            "platform_mesh_policy_revisions_total",
            {"tenant_id": tenant_id, "action": action},
        )

    def record_replay_diff(
        self,
        *,
        tenant_id: str,
        recommendation: str,
        flipped_count: int = 0,
    ) -> None:
        self.inc_counter(
            "platform_mesh_replay_diffs_total",
            {"tenant_id": tenant_id, "recommendation": recommendation},
        )
        if flipped_count > 0:
            self.inc_counter(
                "platform_mesh_replay_flips_total",
                {"tenant_id": tenant_id},
                amount=float(flipped_count),
            )

    def record_usage(
        self,
        *,
        tenant_id: str,
        model_source: str,
        prompt_tokens: int,
        completion_tokens: int,
        estimated_usd: float,
    ) -> None:
        if prompt_tokens > 0:
            self.inc_counter(
                "platform_mesh_tokens_total",
                {"tenant_id": tenant_id, "model_source": model_source, "token_type": "prompt"},
                amount=float(prompt_tokens),
            )
        if completion_tokens > 0:
            self.inc_counter(
                "platform_mesh_tokens_total",
                {"tenant_id": tenant_id, "model_source": model_source, "token_type": "completion"},
                amount=float(completion_tokens),
            )
        if estimated_usd >= 0:
            self.inc_counter(
                "platform_mesh_spend_usd_total",
                {"tenant_id": tenant_id, "model_source": model_source},
                amount=float(estimated_usd),
            )

    def record_budget_block(self, *, tenant_id: str, reason: str = "spend_cap") -> None:
        self.inc_counter(
            "platform_mesh_budget_blocks_total",
            {"tenant_id": tenant_id, "reason": reason},
        )

    def snapshot_summary(self) -> dict[str, Any]:
        """Compact JSON summary for the Signal-Desk console UI."""
        with self._lock:
            def _sum_counter(name: str) -> float:
                return sum(self._counters.get(name, {}).values())

            hop_stats: dict[str, dict[str, float]] = {}
            hist_name = "platform_mesh_hop_latency_seconds"
            for key, count in self._hist_count.get(hist_name, {}).items():
                labels = dict(key)
                hop = labels["hop"]
                cur = hop_stats.setdefault(hop, {"count": 0.0, "sum_ms": 0.0})
                cur["count"] += count
                cur["sum_ms"] += self._hist_sum[hist_name][key] * 1000.0
            for hop, st in hop_stats.items():
                st["avg_ms"] = round(st["sum_ms"] / st["count"], 2) if st["count"] else 0.0
                st["sum_ms"] = round(st["sum_ms"], 2)
                samples = sorted(self._hop_samples_ms.get(hop, []))
                if samples:
                    p50_idx = min(len(samples) - 1, int(round(0.50 * (len(samples) - 1))))
                    p95_idx = min(len(samples) - 1, int(round(0.95 * (len(samples) - 1))))
                    st["p50_ms"] = round(samples[p50_idx], 2)
                    st["p95_ms"] = round(samples[p95_idx], 2)
                else:
                    st["p50_ms"] = 0.0
                    st["p95_ms"] = 0.0

            return {
                "requests_total": int(_sum_counter("platform_mesh_requests_total")),
                "firewall_blocks_total": int(_sum_counter("platform_mesh_firewall_blocks_total")),
                "failovers_total": int(_sum_counter("platform_mesh_failovers_total")),
                "abstentions_total": int(_sum_counter("platform_mesh_abstentions_total")),
                "audit_events_total": int(_sum_counter("platform_mesh_audit_events_total")),
                "flywheel_runs_total": int(_sum_counter("platform_mesh_flywheel_runs_total")),
                "release_gate_runs_total": int(_sum_counter("platform_mesh_release_gate_runs_total")),
                "policy_revisions_total": int(_sum_counter("platform_mesh_policy_revisions_total")),
                "replay_diffs_total": int(_sum_counter("platform_mesh_replay_diffs_total")),
                "replay_flips_total": int(_sum_counter("platform_mesh_replay_flips_total")),
                "tokens_total": int(_sum_counter("platform_mesh_tokens_total")),
                "spend_usd_total": round(_sum_counter("platform_mesh_spend_usd_total"), 8),
                "budget_blocks_total": int(_sum_counter("platform_mesh_budget_blocks_total")),
                "hops": hop_stats,
            }

    def render_prometheus(self) -> str:
        """Render Prometheus exposition format text/plain; version=0.0.4."""
        lines: list[str] = []
        with self._lock:
            for name, (mtype, help_text) in self._help.items():
                lines.append(f"# HELP {name} {help_text}")
                lines.append(f"# TYPE {name} {mtype}")
                if mtype == "counter":
                    series = self._counters.get(name, {})
                    for key, value in sorted(series.items()):
                        lbl = _format_labels(dict(key))
                        lines.append(f"{name}{lbl} {value:g}")
                elif mtype == "gauge":
                    series = self._gauges.get(name, {})
                    for key, value in sorted(series.items()):
                        lbl = _format_labels(dict(key))
                        lines.append(f"{name}{lbl} {value:g}")
                elif mtype == "histogram":
                    buckets_map = self._hist_buckets.get(name, {})
                    for key, counts in sorted(buckets_map.items()):
                        base_labels = dict(key)
                        for idx, bound in enumerate(self._buckets):
                            lbl = _format_labels({**base_labels, "le": f"{bound:g}"})
                            lines.append(f"{name}_bucket{lbl} {counts[idx]}")
                        inf_lbl = _format_labels({**base_labels, "le": "+Inf"})
                        lines.append(f"{name}_bucket{inf_lbl} {counts[-1]}")
                        base_lbl = _format_labels(base_labels)
                        lines.append(f"{name}_sum{base_lbl} {self._hist_sum[name][key]:.6f}")
                        lines.append(f"{name}_count{base_lbl} {self._hist_count[name][key]}")
                lines.append("")
        return "\n".join(lines).rstrip() + "\n"
