"""Officer/admin actions on tickets - authorization and state-machine rules live here, not in the AI."""
from . import config, db, rules

TRANSITIONS = {
    "PENDING_REVIEW": {"OPEN", "REJECTED"},
    "OPEN": {"IN_PROGRESS", "RESOLVED", "REJECTED"},
    "IN_PROGRESS": {"RESOLVED", "OPEN"},
    "NEEDS_CLARIFICATION": {"REJECTED"},
    "AI_UNAVAILABLE": {"OPEN", "REJECTED"},
    "BUDGET_BLOCKED": {"OPEN", "REJECTED"},
}


class ActionError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code, self.message = code, message


def _authorize(user: dict, row: dict):
    if user["role"] == "admin":
        return
    if user["role"] != "officer":
        raise ActionError(403, "Only officers and admins may change ticket state")
    if row["department"] and row["department"] != user["department"]:
        db.audit("authz_denied", complaint_id=row["id"], actor=user["email"], validation="rule_failed",
                 detail={"reason": "wrong department", "ticket_department": row["department"]})
        raise ActionError(403, f"Ticket belongs to '{row['department']}', not your department")


def change_status(user: dict, complaint_id: int, new_status: str, *, category: str | None = None, note: str = "") -> dict:
    row = db.q1("SELECT * FROM complaints WHERE id=?", (complaint_id,))
    if not row:
        raise ActionError(404, "Ticket not found")
    _authorize(user, row)
    if new_status == row["status"]:
        raise ActionError(409, f"Ticket already {new_status}")   # idempotent guard against repeated actions
    if new_status not in TRANSITIONS.get(row["status"], set()):
        raise ActionError(409, f"Illegal transition {row['status']} -> {new_status}")
    if row["status"] == "MERGED":
        raise ActionError(409, "Merged tickets follow their master ticket")
    updates = {"status": new_status, "updated_at": db.now(), "assigned_to": user["id"]}
    if row["status"] == "PENDING_REVIEW" and new_status == "OPEN":
        cat = category or row["category"]
        if cat not in config.CATEGORIES or cat == "other" and not category:
            raise ActionError(422, "Choose a valid category when approving")
        prio, score = rules.compute_priority(row["severity"] or 1, bool(row["hazard"]), row["report_count"], cat)
        updates.update(category=cat, department=config.CATEGORY_DEPARTMENT[cat], priority=prio, priority_score=score,
                       needs_officer_ack=1 if prio == "P1" else 0)
    cols = ", ".join(f"{k}=?" for k in updates)
    with db.tx() as conn:
        conn.execute(f"UPDATE complaints SET {cols} WHERE id=?", (*updates.values(), complaint_id))
        if new_status in ("RESOLVED", "REJECTED"):
            conn.execute("UPDATE complaints SET status=?, updated_at=? WHERE duplicate_of=? AND status='MERGED'",
                         (new_status if new_status == "RESOLVED" else "MERGED", db.now(), complaint_id))
    db.audit("ticket_status_changed", complaint_id=complaint_id, actor=user["email"], validation="authorized",
             detail={"from": row["status"], "to": new_status, "note": note, "human_approved": row["status"] == "PENDING_REVIEW"})
    return db.q1("SELECT * FROM complaints WHERE id=?", (complaint_id,))


def ack_escalation(user: dict, complaint_id: int) -> dict:
    row = db.q1("SELECT * FROM complaints WHERE id=?", (complaint_id,))
    if not row:
        raise ActionError(404, "Ticket not found")
    _authorize(user, row)
    if not row["needs_officer_ack"]:
        raise ActionError(409, "No pending escalation on this ticket")
    db.x("UPDATE complaints SET needs_officer_ack=0, updated_at=? WHERE id=?", (db.now(), complaint_id))
    db.audit("p1_escalation_confirmed", complaint_id=complaint_id, actor=user["email"], validation="human_approved")
    return db.q1("SELECT * FROM complaints WHERE id=?", (complaint_id,))
