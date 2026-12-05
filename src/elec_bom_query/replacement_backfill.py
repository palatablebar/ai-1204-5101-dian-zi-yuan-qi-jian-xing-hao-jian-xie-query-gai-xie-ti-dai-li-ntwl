"""Single-hop feedback of M4 intercept-ticket recommendations into the rewrite tree.

The rewrite entry (``BomRewritePipeline.rewrite``) runs M3 graph expansion and
M4 compliance once. When a whole product line is blocked by a prefix rule, the
first-pass tree may contain nothing but the intercepted seed while the blocking
ticket already carries an explicit ``recommended_replacement`` part code. This
module closes that loop without opening a parallel release channel:

1. Only recommendations attached to **first-pass BLOCK tickets** are collected.
   Recommendations emitted by second-pass (backfill) tickets are never followed,
   and the synonym graph is never re-expanded from a recommendation. The feedback
   is therefore exactly one controlled hop and cannot smuggle a banned part back
   through a multi-hop chain.
2. A recommendation already present in the rewrite tree is linked, not duplicated.
3. New recommendations are resolved to a temperature/voltage rating (edition rule
   annotation first, then compiled synonym-edge attributes) and must not fall below
   the normalized query floor. Known downgrades are suppressed and traced.
4. Injected parts become ordinary ``RewriteCandidate`` / ``RewriteNode`` values with
   ``INTERCEPT_RECOMMENDATION`` lineage and are re-evaluated by the same M4 gate and
   ranked by the same M5 ranker as every other candidate.

Every decision is deterministic and serialized into
``RewriteTreeResult.backfill_report`` so the ordering basis is reviewable.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any

from .bom_synonym_graph.contracts import (
    RewriteCandidate,
    RewriteNode,
    RewriteTreeResult,
)
from .eol_compliance_gate.contracts import ComplianceEvaluationResult
from .lexicon_release_ctrl.contracts import EditionSnapshot, EolRuleSpec
from .package_normalizer.contracts import NormalizedPartQuery, TempGrade

RELATION_INTERCEPT_RECOMMENDATION = "INTERCEPT_RECOMMENDATION"

# Trace states (stable vocabulary serialized into rewrite_tree.backfill_report).
STATE_ALREADY_IN_TREE = "ALREADY_IN_TREE"
STATE_INJECTED_PENDING = "INJECTED_PENDING"
STATE_INJECTED_RANKED = "INJECTED_RANKED"
STATE_INJECTED_WARNED = "INJECTED_WARNED"
STATE_INJECTED_BLOCKED = "INJECTED_BLOCKED"
STATE_INJECTED_UNRANKED = "INJECTED_UNRANKED"
STATE_SUPPRESSED_SPEC_FLOOR = "SUPPRESSED_SPEC_FLOOR"
STATE_SUPPRESSED_BUDGET = "SUPPRESSED_BUDGET"

SPEC_OK = "OK"
SPEC_UNVERIFIED = "UNVERIFIED"
SPEC_FAILED = "FAILED"
SPEC_NOT_CHECKED = "NOT_CHECKED"

RATING_SOURCE_RULE = "RULE"
RATING_SOURCE_GRAPH = "GRAPH"
RATING_SOURCE_UNKNOWN = "UNKNOWN"


@dataclass(frozen=True)
class BackfillConfig:
    """Policy for the single-hop recommendation backfill stage."""

    enabled: bool = True
    #: Deterministic cumulative weight on the M3 graph scale assigned to a
    #: curated ticket recommendation so M5's existing logit formula is the
    #: sole ordering criterion (no separate ranking path).
    recommendation_weight: float = 0.9
    recommendation_depth: int = 1
    enforce_spec_floor: bool = True
    #: ADMIT keeps the codebase convention that an undeclared rating cannot be
    #: compared (M3 guard / M5 temp scoring both skip UNKNOWN ratings).
    unknown_spec_policy: str = "ADMIT"
    max_backfill_candidates: int = 6

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "BackfillConfig":
        if not data:
            return cls()
        policy = str(data.get("unknown_spec_policy", "ADMIT")).strip().upper()
        if policy not in ("ADMIT", "SUPPRESS"):
            policy = "ADMIT"
        return cls(
            enabled=bool(data.get("enabled", True)),
            recommendation_weight=max(0.0, min(1.0, float(data.get("recommendation_weight", 0.9)))),
            recommendation_depth=max(1, int(data.get("recommendation_depth", 1))),
            enforce_spec_floor=bool(data.get("enforce_spec_floor", True)),
            unknown_spec_policy=policy,
            max_backfill_candidates=max(1, int(data.get("max_backfill_candidates", 6))),
        )


@dataclass(frozen=True)
class BackfillSource:
    """Originating intercept ticket that named a recommendation."""

    source_part: str
    ticket_id: str
    rule_id: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_part": self.source_part,
            "ticket_id": self.ticket_id,
            "rule_id": self.rule_id,
        }


@dataclass(frozen=True)
class PartRating:
    """Best-known temperature/voltage/package rating of a recommended part."""

    temp_grade: str = TempGrade.UNKNOWN.value
    voltage_v: float = 0.0
    package: str = ""
    dielectric: str = ""
    source: str = RATING_SOURCE_UNKNOWN


@dataclass(frozen=True)
class BackfillTraceEntry:
    """Reviewable provenance and disposition for one unique recommendation."""

    recommendation: str
    sources: tuple[BackfillSource, ...]
    state: str
    injected: bool
    temp_grade: str
    voltage_v: float
    rating_source: str
    assigned_weight: float
    depth: int
    spec_check: str
    reasons: tuple[str, ...] = field(default_factory=tuple)
    final_rank: int | None = None
    raw_logit: float | None = None
    calibrated_probability: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "recommendation": self.recommendation,
            "sources": [s.to_dict() for s in self.sources],
            "state": self.state,
            "injected": self.injected,
            "temp_grade": self.temp_grade,
            "voltage_v": round(self.voltage_v, 6),
            "rating_source": self.rating_source,
            "assigned_weight": round(self.assigned_weight, 6),
            "depth": self.depth,
            "spec_check": self.spec_check,
            "reasons": list(self.reasons),
            "final_rank": self.final_rank,
            "raw_logit": round(self.raw_logit, 6) if self.raw_logit is not None else None,
            "calibrated_probability": (
                round(self.calibrated_probability, 6) if self.calibrated_probability is not None else None
            ),
        }


@dataclass(frozen=True)
class BackfillItem:
    """One unique recommendation with its planned tree artifact (when injected)."""

    trace: BackfillTraceEntry
    candidate: RewriteCandidate | None = None
    node: RewriteNode | None = None


@dataclass(frozen=True)
class BackfillPlan:
    """Deterministic backfill plan derived from first-pass blocked tickets."""

    config: BackfillConfig
    items: tuple[BackfillItem, ...] = field(default_factory=tuple)

    @property
    def injected_items(self) -> tuple[BackfillItem, ...]:
        return tuple(item for item in self.items if item.candidate is not None)

    @property
    def injected_candidates(self) -> tuple[RewriteCandidate, ...]:
        return tuple(item.candidate for item in self.injected_items if item.candidate is not None)

    @property
    def injected_nodes(self) -> tuple[RewriteNode, ...]:
        return tuple(item.node for item in self.injected_items if item.node is not None)


def _grade_rank(name: str) -> int:
    try:
        return TempGrade(str(name).strip().upper()).severity_rank
    except ValueError:
        return TempGrade.UNKNOWN.severity_rank


def build_graph_rating_index(edition: EditionSnapshot) -> dict[str, PartRating]:
    """Index the strongest declared rating for every part appearing in synonym edges.

    Edge attributes describe the directed target in M3 expansion, so target-side
    occurrences are preferred; source-side occurrences only fill gaps. Selection
    is deterministic via the fixed tuple key below.
    """
    target_records: dict[str, list[PartRating]] = {}
    any_records: dict[str, list[PartRating]] = {}

    def _record(part: str, *, temp_grade: str, voltage_v: float, package: str, dielectric: str,
                source: str) -> None:
        rating = PartRating(
            temp_grade=temp_grade or TempGrade.UNKNOWN.value,
            voltage_v=float(voltage_v or 0.0),
            package=package or "",
            dielectric=dielectric or "",
            source=source,
        )
        any_records.setdefault(part, []).append(rating)

    for edge in edition.payload.synonyms:
        _record(
            edge.target,
            temp_grade=edge.temp_grade,
            voltage_v=edge.voltage_v,
            package=edge.package,
            dielectric=edge.dielectric,
            source=RATING_SOURCE_GRAPH,
        )
        _record(
            edge.source,
            temp_grade=edge.temp_grade,
            voltage_v=edge.voltage_v,
            package=edge.package,
            dielectric=edge.dielectric,
            source=RATING_SOURCE_GRAPH,
        )
        target_records.setdefault(edge.target, []).append(
            PartRating(
                temp_grade=edge.temp_grade or TempGrade.UNKNOWN.value,
                voltage_v=float(edge.voltage_v or 0.0),
                package=edge.package or "",
                dielectric=edge.dielectric or "",
                source=RATING_SOURCE_GRAPH,
            )
        )

    def _strongest(records: list[PartRating]) -> PartRating:
        # Highest temperature tier first, then highest declared voltage, then
        # lexicographic attributes for a fully deterministic tie-break.
        return max(
            records,
            key=lambda r: (
                _grade_rank(r.temp_grade),
                r.voltage_v,
                bool(r.package),
                r.package,
                r.dielectric,
            ),
        )

    index: dict[str, PartRating] = {}
    for part, records in any_records.items():
        pool = target_records.get(part) or records
        index[part] = _strongest(pool)
    return index


def resolve_replacement_rating(
    recommendation: str,
    rule: EolRuleSpec | None,
    graph_index: dict[str, PartRating],
) -> PartRating:
    """Resolve the recommended part's rating; edition rule annotation wins."""
    rating = graph_index.get(recommendation, PartRating())
    if rule is None:
        return rating

    temp = rule.replacement_temp_grade or TempGrade.UNKNOWN.value
    voltage = float(rule.replacement_voltage_v or 0.0)
    has_rule_temp = _grade_rank(temp) > 0
    has_rule_voltage = voltage > 0.0
    if not has_rule_temp and not has_rule_voltage:
        return rating

    return PartRating(
        temp_grade=temp if has_rule_temp else rating.temp_grade,
        voltage_v=voltage if has_rule_voltage else rating.voltage_v,
        package=rating.package,
        dielectric=rating.dielectric,
        source=RATING_SOURCE_RULE,
    )


def spec_floor_violations(
    rating: PartRating,
    query: NormalizedPartQuery,
    config: BackfillConfig,
) -> list[str]:
    """Return deterministic reasons when the rating drops below the query floor."""
    reasons: list[str] = []
    req_grade = query.temp_spec.grade if query.temp_spec is not None else TempGrade.UNKNOWN
    if config.enforce_spec_floor and req_grade != TempGrade.UNKNOWN and _grade_rank(rating.temp_grade) > 0:
        if _grade_rank(rating.temp_grade) < req_grade.severity_rank:
            reasons.append(
                f"TEMP_GRADE_{rating.temp_grade}_BELOW_QUERY_{req_grade.value}"
            )
    if config.enforce_spec_floor and query.voltage_v is not None and rating.voltage_v > 0.0:
        if rating.voltage_v + 1e-6 < query.voltage_v:
            reasons.append(
                f"VOLTAGE_{rating.voltage_v:g}V_BELOW_QUERY_{query.voltage_v:g}V"
            )
    return reasons


def _next_node_sequence(tree: RewriteTreeResult) -> int:
    max_seq = 0
    for node in tree.tree_nodes:
        suffix = node.node_id[1:] if node.node_id.startswith("n") else ""
        if suffix.isdigit():
            max_seq = max(max_seq, int(suffix))
    return max_seq


def plan_recommendation_backfill(
    *,
    rewrite_tree: RewriteTreeResult,
    compliance: ComplianceEvaluationResult,
    query: NormalizedPartQuery,
    edition: EditionSnapshot,
    config: BackfillConfig | None = None,
) -> BackfillPlan:
    """Build the deterministic single-hop backfill plan from first-pass tickets.

    Only ``compliance.blocked_tickets`` from the initial M4 pass are consulted;
    tickets produced while re-checking backfilled parts are intentionally invisible
    here so recommendation chains cannot become multi-hop graph traversal.
    """
    cfg = config or BackfillConfig()
    if not cfg.enabled or not compliance.blocked_tickets:
        return BackfillPlan(config=cfg, items=())

    existing_codes = {c.part_code for c in rewrite_tree.candidates}
    rules_by_id = {rule.rule_id: rule for rule in edition.payload.eol_rules}
    graph_index = build_graph_rating_index(edition)

    # Aggregate provenance per unique recommendation while preserving ticket order.
    sources_by_rec: dict[str, list[BackfillSource]] = {}
    order: list[str] = []
    for ticket in compliance.blocked_tickets:
        rec = (ticket.recommended_replacement or "").strip().upper()
        if not rec:
            continue
        if rec not in sources_by_rec:
            sources_by_rec[rec] = []
            order.append(rec)
        sources_by_rec[rec].append(
            BackfillSource(
                source_part=ticket.part_code,
                ticket_id=ticket.ticket_id,
                rule_id=ticket.rule_id,
            )
        )

    items: list[BackfillItem] = []
    node_seq = _next_node_sequence(rewrite_tree)
    injected_count = 0
    weight = max(0.0, min(1.0, float(cfg.recommendation_weight)))
    depth = max(1, int(cfg.recommendation_depth))

    for rec in order:
        sources = tuple(sources_by_rec[rec])
        primary = sources[0]
        rule = rules_by_id.get(primary.rule_id)
        rating = resolve_replacement_rating(rec, rule, graph_index)
        violations = spec_floor_violations(rating, query, cfg)

        if rec in existing_codes:
            spec_check = SPEC_FAILED if violations else SPEC_OK
            trace = BackfillTraceEntry(
                recommendation=rec,
                sources=sources,
                state=STATE_ALREADY_IN_TREE,
                injected=False,
                temp_grade=rating.temp_grade,
                voltage_v=rating.voltage_v,
                rating_source=rating.source,
                assigned_weight=0.0,
                depth=0,
                spec_check=spec_check,
                reasons=tuple(violations),
            )
            items.append(BackfillItem(trace=trace))
            continue

        if violations:
            trace = BackfillTraceEntry(
                recommendation=rec,
                sources=sources,
                state=STATE_SUPPRESSED_SPEC_FLOOR,
                injected=False,
                temp_grade=rating.temp_grade,
                voltage_v=rating.voltage_v,
                rating_source=rating.source,
                assigned_weight=weight,
                depth=depth,
                spec_check=SPEC_FAILED,
                reasons=tuple(violations),
            )
            items.append(BackfillItem(trace=trace))
            continue

        req_grade = query.temp_spec.grade if query.temp_spec is not None else TempGrade.UNKNOWN
        if req_grade != TempGrade.UNKNOWN and _grade_rank(rating.temp_grade) == 0:
            spec_check = SPEC_UNVERIFIED
            if cfg.unknown_spec_policy == "SUPPRESS":
                trace = BackfillTraceEntry(
                    recommendation=rec,
                    sources=sources,
                    state=STATE_SUPPRESSED_SPEC_FLOOR,
                    injected=False,
                    temp_grade=rating.temp_grade,
                    voltage_v=rating.voltage_v,
                    rating_source=rating.source,
                    assigned_weight=weight,
                    depth=depth,
                    spec_check=SPEC_UNVERIFIED,
                    reasons=("RATING_UNKNOWN_FOR_QUERY_FLOOR",),
                )
                items.append(BackfillItem(trace=trace))
                continue
        else:
            spec_check = SPEC_OK

        if injected_count >= cfg.max_backfill_candidates:
            trace = BackfillTraceEntry(
                recommendation=rec,
                sources=sources,
                state=STATE_SUPPRESSED_BUDGET,
                injected=False,
                temp_grade=rating.temp_grade,
                voltage_v=rating.voltage_v,
                rating_source=rating.source,
                assigned_weight=weight,
                depth=depth,
                spec_check=spec_check,
                reasons=(f"MAX_BACKFILL_CANDIDATES_{cfg.max_backfill_candidates}",),
            )
            items.append(BackfillItem(trace=trace))
            continue

        lineage = (primary.source_part, rec)
        candidate = RewriteCandidate(
            part_code=rec,
            cumulative_weight=weight,
            best_depth=depth,
            relation=RELATION_INTERCEPT_RECOMMENDATION,
            package=rating.package,
            temp_grade=rating.temp_grade,
            voltage_v=rating.voltage_v,
            dielectric=rating.dielectric,
            lineage_path=lineage,
            is_direct_seed=False,
        )
        node_seq += 1
        node = RewriteNode(
            node_id=f"n{node_seq}",
            part_code=rec,
            parent_part=primary.source_part,
            depth=depth,
            edge_weight=weight,
            cumulative_weight=weight,
            relation=RELATION_INTERCEPT_RECOMMENDATION,
            package=rating.package,
            temp_grade=rating.temp_grade,
            voltage_v=rating.voltage_v,
            dielectric=rating.dielectric,
            path=lineage,
        )
        trace = BackfillTraceEntry(
            recommendation=rec,
            sources=sources,
            state=STATE_INJECTED_PENDING,
            injected=True,
            temp_grade=rating.temp_grade,
            voltage_v=rating.voltage_v,
            rating_source=rating.source,
            assigned_weight=weight,
            depth=depth,
            spec_check=spec_check,
            reasons=(),
        )
        items.append(BackfillItem(trace=trace, candidate=candidate, node=node))
        injected_count += 1

    return BackfillPlan(config=cfg, items=tuple(items))


def apply_backfill_to_tree(
    tree: RewriteTreeResult,
    plan: BackfillPlan,
) -> RewriteTreeResult:
    """Append planned backfill nodes/candidates to the rewrite tree (report later)."""
    new_nodes = plan.injected_nodes
    new_candidates = plan.injected_candidates
    if not new_nodes and not new_candidates:
        return tree
    return replace(
        tree,
        tree_nodes=tree.tree_nodes + new_nodes,
        candidates=tree.candidates + new_candidates,
    )


def merge_compliance_results(
    base: ComplianceEvaluationResult,
    backfill_check: ComplianceEvaluationResult,
) -> ComplianceEvaluationResult:
    """Merge the original first-pass verdict with the backfill re-check.

    Original tickets are kept as the exact same records; only newly produced
    backfill tickets/passing verdicts are appended.
    """
    return replace(
        base,
        passed_candidates=base.passed_candidates + backfill_check.passed_candidates,
        blocked_tickets=base.blocked_tickets + backfill_check.blocked_tickets,
        warned_tickets=base.warned_tickets + backfill_check.warned_tickets,
        warnings=base.warnings + backfill_check.warnings,
        cache_hit=False,
    )


def finalize_backfill_report(
    plan: BackfillPlan,
    compliance: ComplianceEvaluationResult,
    ranking: Any,
) -> tuple[dict[str, Any], ...]:
    """Attach the gate disposition and final rank/score basis to each trace."""
    blocked_by_code = {ticket.part_code: ticket for ticket in compliance.blocked_tickets}
    warned_codes = {ticket.part_code for ticket in compliance.warned_tickets}
    ranked_by_code = {candidate.part_code: candidate for candidate in ranking.candidates}

    report: list[dict[str, Any]] = []
    for item in plan.items:
        trace = item.trace
        entry = trace.to_dict()
        rec = trace.recommendation

        if not trace.injected:
            ranked = ranked_by_code.get(rec)
            if ranked is not None:
                entry["final_rank"] = ranked.rank
                entry["raw_logit"] = round(ranked.raw_logit, 6)
                entry["calibrated_probability"] = round(ranked.calibrated_probability, 6)
            report.append(entry)
            continue

        ticket = blocked_by_code.get(rec)
        if ticket is not None:
            entry["state"] = STATE_INJECTED_BLOCKED
            entry["reasons"] = list(trace.reasons) + [
                f"BACKFILL_RE_BLOCKED:{ticket.rule_id}:{ticket.status.value}"
            ]
        elif rec in warned_codes:
            entry["state"] = STATE_INJECTED_WARNED
            ranked = ranked_by_code.get(rec)
            if ranked is not None:
                entry["final_rank"] = ranked.rank
                entry["raw_logit"] = round(ranked.raw_logit, 6)
                entry["calibrated_probability"] = round(ranked.calibrated_probability, 6)
        else:
            ranked = ranked_by_code.get(rec)
            if ranked is not None:
                entry["state"] = STATE_INJECTED_RANKED
                entry["final_rank"] = ranked.rank
                entry["raw_logit"] = round(ranked.raw_logit, 6)
                entry["calibrated_probability"] = round(ranked.calibrated_probability, 6)
            else:
                entry["state"] = STATE_INJECTED_UNRANKED
        report.append(entry)

    return tuple(report)
