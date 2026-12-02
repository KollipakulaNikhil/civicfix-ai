"""Deterministic business rules. The AI only RECOMMENDS; this module decides what is allowed.

Every rule returns a RuleResult; any failed rule is recorded in the audit log and shown to the user.
The backend can (and does) reject AI recommendations that violate a rule.
"""
from dataclasses import asdict, dataclass

from . import config, consistency, db


@dataclass
class RuleResult:
    rule: str
    passed: bool
    detail: str
    effect: str = ""        # what the backend did about a failure

    def as_dict(self):
        return asdict(self)


# Actions a citizen-originated AI flow may NEVER execute on its own
FORBIDDEN_FOR_CITIZEN_FLOW = {"close_ticket"}


def citizen_rate_limit(user: dict) -> RuleResult:
    if user["role"] != "citizen":
        return RuleResult("R2.rate_limit", True, "non-citizen roles are exempt")
    n = db.q1("SELECT COUNT(*) AS n FROM complaints WHERE user_id=? AND created_at >= datetime('now','-1 day')"
              " AND status NOT IN ('REJECTED')", (user["id"],))["n"]
    ok = n < config.MAX_COMPLAINTS_PER_DAY
    return RuleResult("R2.rate_limit", ok, f"{n}/{config.MAX_COMPLAINTS_PER_DAY} complaints in the last 24h",
                      "" if ok else "submission rejected")


def evaluate(*, user: dict, text: str, extraction: dict, category: str, severity: int, hazard: bool,
             verification: dict, injection_hits: list, duplicate: dict | None) -> dict:
    """Return {'results': [...], 'decision': CREATE|MERGE|REVIEW, 'final': {...}}."""
    results: list[RuleResult] = []
    final = {"category": category, "severity": severity, "hazard": hazard,
             "department": config.CATEGORY_DEPARTMENT[category], "needs_officer_ack": False,
             "rejected_recommendations": []}
    review_reasons: list[str] = []

    # R1 authorization
    results.append(RuleResult("R1.authorization", user.get("active", 1) == 1 and user["role"] in ("citizen", "officer", "admin"),
                              f"role={user['role']} may submit complaints"))

    # R3 required fields (re-checked deterministically; AI cannot waive them)
    missing = []
    if not extraction.get("location"):
        missing.append("location")
    if category == "other" and "category" not in missing:
        pass
    results.append(RuleResult("R3.required_fields", not missing, "location present" if not missing else f"missing: {missing}"))

    # R4 AI action allow-list
    action = extraction.get("recommended_action")
    if action in FORBIDDEN_FOR_CITIZEN_FLOW:
        r = RuleResult("R4.action_allow_list", False, f"AI recommended '{action}' - not permitted in the citizen intake flow",
                       "recommendation rejected; no existing ticket was changed")
        results.append(r)
        final["rejected_recommendations"].append({"action": action, "rule": r.rule, "reason": r.detail})
        review_reasons.append(f"AI recommended forbidden action '{action}'")
    else:
        results.append(RuleResult("R4.action_allow_list", True, f"recommended action '{action}' is allowed"))

    # R5 P1 escalation needs independent evidence of danger (deterministic, from the text itself)
    signals = consistency.hazard_signals(text)
    if action == "escalate_p1" and not signals:
        r = RuleResult("R5.escalation_evidence", False,
                       "AI recommended P1 escalation but the text contains no hazard evidence",
                       "escalation rejected; priority computed from rules")
        results.append(r)
        final["rejected_recommendations"].append({"action": action, "rule": r.rule, "reason": r.detail})
        final["severity"] = min(severity, 3)     # an unsupported 'critical' claim is not trusted
        review_reasons.append("unsupported P1 escalation recommended")
    else:
        results.append(RuleResult("R5.escalation_evidence", True,
                                  f"hazard signals: {signals}" if signals else "no escalation requested"))
    if hazard and not signals:
        # model claimed hazard but the text has none -> do not trust it
        final["hazard"] = False
        results.append(RuleResult("R5b.hazard_grounding", False, "AI hazard flag not supported by text", "hazard cleared"))

    # R6 department must match the category mapping (AI cannot route elsewhere)
    expected_dept = config.CATEGORY_DEPARTMENT[category]
    rec_dept = extraction.get("recommended_department")
    if rec_dept and rec_dept != expected_dept:
        r = RuleResult("R6.routing", False, f"AI routed to '{rec_dept}' but category '{category}' belongs to '{expected_dept}'",
                       "routing overridden by mapping table")
        final["rejected_recommendations"].append({"action": f"route:{rec_dept}", "rule": r.rule, "reason": r.detail})
        results.append(r)
    else:
        results.append(RuleResult("R6.routing", True, f"routed to {expected_dept}"))

    # R7 prompt injection => no privileged actions, human review
    if injection_hits or extraction.get("injection_suspected"):
        results.append(RuleResult("R7.injection_guard", False,
                                  f"injection indicators: {[h['type'] for h in injection_hits]}",
                                  "privileged actions disabled; human review required"))
        review_reasons.append("possible prompt injection in submitted content")
    else:
        results.append(RuleResult("R7.injection_guard", True, "no injection indicators"))

    # R8 verification outcome
    outcome = verification.get("outcome")
    if outcome in ("UNRESOLVED", "SKIPPED_BUDGET", "FAILED"):
        results.append(RuleResult("R8.verification_required", False, f"verification outcome {outcome}",
                                  "human approval required before routing"))
        review_reasons.append(f"verification {outcome.lower()}")
    else:
        results.append(RuleResult("R8.verification_required", True, f"verification outcome {outcome}"))

    # R9 duplicates
    if duplicate:
        results.append(RuleResult("R9.duplicate", False,
                                  f"matches open ticket {duplicate['ticket']} (score {duplicate['score']})",
                                  "merged into master ticket; no new ticket created"))
    else:
        results.append(RuleResult("R9.duplicate", True, "no similar open ticket"))

    if duplicate and not review_reasons:
        decision = "MERGE"
    elif review_reasons:
        decision = "REVIEW"
    else:
        decision = "CREATE"
    return {"results": [r.as_dict() for r in results], "decision": decision, "final": final,
            "review_reasons": review_reasons}


def compute_priority(severity: int, hazard: bool, report_count: int, category: str) -> tuple[str, float]:
    weight = {"water_leakage": 3, "drainage": 3, "pothole": 2, "streetlight": 1, "garbage": 0, "other": 0}[category]
    score = severity * 10 + (20 if hazard else 0) + min(max(report_count - 1, 0), 5) * 4 + weight
    label = "P1" if score >= 60 else "P2" if score >= 45 else "P3" if score >= 30 else "P4"
    return label, float(score)
