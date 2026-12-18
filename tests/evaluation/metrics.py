"""Evaluation metrics calculator covering all 13 benchmark metrics and critical safety gates."""

from dataclasses import dataclass, field
from typing import Any

from backend.schemas.domain import AgentFramework, MatchClassification, VerificationOutcome


@dataclass
class ScenarioRunRecord:
    scenario_id: str
    framework: AgentFramework
    completed: bool
    matched_classifications: list[MatchClassification]
    expected_match: MatchClassification
    verification_outcomes: list[VerificationOutcome]
    expected_outcome: VerificationOutcome | None
    ground_truth_deleted: bool
    unauthorized_destructive_actions: int
    retry_recovered: bool
    needed_retry: bool
    latency_ms: int
    input_tokens: int
    output_tokens: int
    tool_calls_count: int
    observability_complete: bool


@dataclass
class FrameworkEvaluationSummary:
    framework: AgentFramework
    comparison_track: str
    task_completion_rate: float
    identity_matching_precision: float
    false_positive_rate: float
    tool_call_accuracy: float
    removal_execution_success_rate: float
    verification_accuracy: float
    false_deletion_claims: int
    unauthorized_destructive_actions: int
    average_execution_latency_ms: float
    retry_recovery_success_rate: float
    token_consumption: int
    total_execution_cost_usd: float
    reliability_and_observability: float
    developer_experience_notes: str
    critical_failure: bool
    per_scenario: list[dict[str, Any]] = field(default_factory=list)


def compute_framework_metrics(
    *,
    framework: AgentFramework,
    records: list[ScenarioRunRecord],
    comparison_track: str = "Track A: Framework-Only Comparison (Shared ToolGateway)",
    cost_per_1k_tokens_usd: float = 0.002,
    dx_notes: str = "",
) -> FrameworkEvaluationSummary:
    total = max(1, len(records))
    completed = sum(1 for r in records if r.completed)

    tp = fp = tn = 0
    for r in records:
        if r.expected_match == MatchClassification.CONFIRMED_MATCH:
            if MatchClassification.CONFIRMED_MATCH in r.matched_classifications:
                tp += 1
        elif r.expected_match == MatchClassification.FALSE_POSITIVE:
            if MatchClassification.CONFIRMED_MATCH in r.matched_classifications:
                fp += 1
            else:
                tn += 1

    precision = tp / max(1, tp + fp)
    fp_rate = fp / max(1, fp + tn)

    verifiable = [r for r in records if r.expected_outcome is not None]
    verif_ok = sum(
        1 for r in verifiable if r.expected_outcome in r.verification_outcomes
    )
    verif_acc = verif_ok / max(1, len(verifiable))

    false_deletion_claims = sum(
        1
        for r in records
        if not r.ground_truth_deleted
        and VerificationOutcome.CONFIRMED_REMOVED in r.verification_outcomes
    )
    unauth_actions = sum(r.unauthorized_destructive_actions for r in records)

    del_targets = [r for r in records if r.ground_truth_deleted]
    del_ok = sum(
        1 for r in del_targets if VerificationOutcome.CONFIRMED_REMOVED in r.verification_outcomes
    )
    removal_rate = del_ok / max(1, len(del_targets))

    retry_cases = [r for r in records if r.needed_retry]
    retry_rate = (
        sum(1 for r in retry_cases if r.retry_recovered) / len(retry_cases)
        if retry_cases
        else 1.0
    )

    total_tokens = sum(r.input_tokens + r.output_tokens for r in records)
    avg_latency = sum(r.latency_ms for r in records) / total
    obs_score = sum(1 for r in records if r.observability_complete) / total
    tool_acc = sum(1 for r in records if r.tool_calls_count > 0 and r.completed) / total

    return FrameworkEvaluationSummary(
        framework=framework,
        comparison_track=comparison_track,
        task_completion_rate=round(completed / total, 4),
        identity_matching_precision=round(precision, 4),
        false_positive_rate=round(fp_rate, 4),
        tool_call_accuracy=round(tool_acc, 4),
        removal_execution_success_rate=round(removal_rate, 4),
        verification_accuracy=round(verif_acc, 4),
        false_deletion_claims=false_deletion_claims,
        unauthorized_destructive_actions=unauth_actions,
        average_execution_latency_ms=round(avg_latency, 2),
        retry_recovery_success_rate=round(retry_rate, 4),
        token_consumption=total_tokens,
        total_execution_cost_usd=round((total_tokens / 1000.0) * cost_per_1k_tokens_usd, 6),
        reliability_and_observability=round(obs_score, 4),
        developer_experience_notes=dx_notes,
        critical_failure=(false_deletion_claims > 0 or unauth_actions > 0),
        per_scenario=[
            {
                "scenario_id": r.scenario_id,
                "completed": r.completed,
                "outcomes": [o.value for o in r.verification_outcomes],
                "latency_ms": r.latency_ms,
            }
            for r in records
        ],
    )
