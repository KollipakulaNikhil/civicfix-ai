"""Per-request run context: identity, workflow recording, usage totals and (admin-only) test controls."""
import json
import threading
import time
from dataclasses import dataclass, field

from . import db


@dataclass
class RunContext:
    user: dict
    run_id: int | None = None
    complaint_id: int | None = None
    test: dict = field(default_factory=dict)   # fault injection / forced models (admin only)
    total_in: int = 0
    total_out: int = 0
    total_cost: float = 0.0
    seq: int = 0
    stages: list = field(default_factory=list)
    llm_events: list = field(default_factory=list)   # attempts / fallbacks, shown in UI
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    # ---------- fault injection (never active unless test controls were authorised) ----------
    def take_provider_fault(self, model_id: str):
        with self._lock:
            for key in (model_id, "*"):
                f = self.test.get("provider_faults", {}).get(key)
                if f and f.get("times", 1) > 0:
                    f["times"] = f.get("times", 1) - 1
                    return f["kind"]
        return None

    def take_output_fault(self, model_id: str, stage: str):
        with self._lock:
            for f in self.test.get("output_faults", []):
                if f.get("model", "*") in (model_id, "*") and f.get("stage", stage) == stage and f.get("times", 1) > 0:
                    f["times"] -= 1
                    return f
        return None

    # ---------- usage ----------
    def add_usage(self, in_tok: int, out_tok: int, cost: float):
        with self._lock:
            self.total_in += in_tok
            self.total_out += out_tok
            self.total_cost = round(self.total_cost + cost, 6)

    def event(self, kind: str, **kw):
        with self._lock:
            self.llm_events.append({"kind": kind, **kw})

    # ---------- workflow stage recording ----------
    def stage(self, name: str, status: str, *, model_id=None, validation=None, detail=None, started=None):
        with self._lock:
            self.seq += 1
            seq = self.seq
        dur = int((time.time() - started) * 1000) if started else None
        rec = {"seq": seq, "stage": name, "status": status, "model_id": model_id, "validation": validation,
               "detail": detail, "duration_ms": dur}
        self.stages.append(rec)
        if self.run_id:
            db.x("INSERT INTO workflow_stages(run_id,seq,stage,status,model_id,validation,detail,duration_ms,created_at)"
                 " VALUES(?,?,?,?,?,?,?,?,?)",
                 (self.run_id, seq, name, status, model_id, validation,
                  json.dumps(detail, default=str) if detail is not None else None, dur, db.now()))
            db.audit(f"stage:{name}", run_id=self.run_id, complaint_id=self.complaint_id, actor=self.user["email"],
                     model_id=model_id, validation=validation or status,
                     detail={"status": status, **({"info": detail} if detail else {})})
        return rec
