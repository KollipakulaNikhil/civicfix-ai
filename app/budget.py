"""Project-level and per-user daily AI budgets, derived from the llm_calls ledger."""
from . import config, db


class BudgetExceeded(Exception):
    def __init__(self, scope: str, message: str):
        super().__init__(message)
        self.scope = scope


def limit_for(scope: str) -> float:
    row = db.q1("SELECT limit_usd FROM budgets WHERE scope=?", (scope,))
    if row:
        return float(row["limit_usd"])
    return config.PROJECT_BUDGET_USD if scope == "project" else config.USER_DAILY_BUDGET_USD


def set_limit(scope: str, usd: float) -> None:
    db.x("INSERT INTO budgets(scope,limit_usd,updated_at) VALUES(?,?,?) "
         "ON CONFLICT(scope) DO UPDATE SET limit_usd=excluded.limit_usd, updated_at=excluded.updated_at",
         (scope, usd, db.now()))


def spent_user_today(user_id: int) -> float:
    r = db.q1("SELECT COALESCE(SUM(cost_usd),0) AS s FROM llm_calls WHERE user_id=? AND status='ok' "
              "AND date(created_at)=date('now')", (user_id,))
    return float(r["s"])


def spent_project() -> float:
    return float(db.q1("SELECT COALESCE(SUM(cost_usd),0) AS s FROM llm_calls WHERE status='ok'")["s"])


def status(user_id: int) -> dict:
    ul, pl = limit_for(f"user:{user_id}"), limit_for("project")
    us, ps = spent_user_today(user_id), spent_project()
    return {"user_limit_usd": ul, "user_spent_today_usd": round(us, 6), "user_remaining_usd": round(max(ul - us, 0), 6),
            "project_limit_usd": pl, "project_spent_usd": round(ps, 6), "project_remaining_usd": round(max(pl - ps, 0), 6)}


def remaining(user_id: int) -> float:
    s = status(user_id)
    return min(s["user_remaining_usd"], s["project_remaining_usd"])


def check(user_id: int, est_cost: float) -> None:
    """Raise BudgetExceeded if spending est_cost would break the user or project budget."""
    s = status(user_id)
    if est_cost > s["project_remaining_usd"] + 1e-12:
        raise BudgetExceeded("project", f"Project AI budget exhausted (${s['project_spent_usd']:.4f} of ${s['project_limit_usd']:.4f})")
    if est_cost > s["user_remaining_usd"] + 1e-12:
        raise BudgetExceeded("user", f"Your daily AI budget is exhausted (${s['user_spent_today_usd']:.4f} of ${s['user_limit_usd']:.4f})")
