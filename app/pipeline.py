"""End-to-end orchestration of one complaint.

USER INPUT -> PREPROCESSING -> MODEL SELECTION -> PROMPT ENGINEERING -> LLM PROCESSING -> STRUCTURED OUTPUT
-> SCHEMA VALIDATION -> MULTI-MODEL VERIFICATION -> BUSINESS RULES -> AUTHORIZATION -> DATABASE/ACTION
-> AUDIT LOG -> FRONTEND CONFIRMATION

Stages are sequential, with parallel fan-out (image/voice analysis, chunk summarisation) and conditional
branches (clarification, reduced processing, tie-break, human review).
"""
import hashlib
import json
import re
import time
from concurrent.futures import ThreadPoolExecutor

from . import budget, config, consistency, db, duplicates, media, prompts, rules, schemas, security, tokens
from .context import RunContext
from .llm import gateway, router, structured
from .llm.registry import all_models

MSG = {
    "NEEDS_CLARIFICATION": "More information is needed before this complaint can be processed. Nothing has been assumed.",
    "OPEN": "Complaint registered and routed to the responsible department.",
    "MERGED": "This looks like a complaint that is already open, so it was merged into the existing ticket.",
    "PENDING_REVIEW": "Complaint saved and queued for human review before routing.",
    "AI_UNAVAILABLE": "Complaint saved, but automatic analysis was unavailable. It is queued for manual handling.",
    "BUDGET_BLOCKED": "Complaint saved, but AI processing was blocked by the budget limit.",
    "REJECTED": "Complaint rejected.",
}


# ------------------------------------------------------------------ helpers
def _norm_hash(text: str) -> str:
    return hashlib.sha256(re.sub(r"\s+", " ", text.lower()).strip().encode()).hexdigest()


def _jload(s):
    try:
        return json.loads(s) if s else None
    except Exception:
        return None


def _update(cid: int, **fields):
    fields["updated_at"] = db.now()
    cols = ", ".join(f"{k}=?" for k in fields)
    db.x(f"UPDATE complaints SET {cols} WHERE id=?",
         (*[json.dumps(v, default=str) if isinstance(v, (dict, list)) else v for v in fields.values()], cid))


def complaint_view(row: dict) -> dict:
    """Public representation of a complaint row."""
    return {
        "id": row["id"], "ticket": db.ticket_no(row["id"]), "status": row["status"], "status_reason": row["status_reason"],
        "category": row["category"], "department": row["department"], "severity": row["severity"],
        "hazard": bool(row["hazard"]), "priority": row["priority"], "location": row["location"],
        "summary": row["summary"], "confidence": row["confidence"],
        "duplicate_of": db.ticket_no(row["duplicate_of"]) if row["duplicate_of"] else None,
        "report_count": row["report_count"], "needs_officer_ack": bool(row["needs_officer_ack"]),
        "clarification_questions": _jload(row["clarification_questions"]) or [],
        "created_at": row["created_at"], "updated_at": row["updated_at"],
    }


def _response(cid: int, ctx: RunContext, *, ok=True, pipeline_ok=True, http=200, extra=None) -> dict:
    row = db.q1("SELECT * FROM complaints WHERE id=?", (cid,))
    view = complaint_view(row)
    out = {
        "ok": ok, "pipeline_ok": pipeline_ok, "saved": True, "http_status": http, "complaint": view,
        "message": MSG.get(row["status"], ""), "extraction": _jload(row["extraction_json"]),
        "verification": _jload(row["verification_json"]), "rules": _jload(row["rules_json"]),
        "stages": ctx.stages, "llm_events": ctx.llm_events,
        "usage": {"input_tokens": ctx.total_in, "output_tokens": ctx.total_out, "estimated_cost_usd": ctx.total_cost},
        "budget": budget.status(ctx.user["id"]), "run_id": ctx.run_id,
    }
    out.update(extra or {})
    return out


def _finish_run(ctx: RunContext, status: str):
    if ctx.run_id:
        db.x("UPDATE workflow_runs SET status=?, total_tokens=?, total_cost_usd=?, finished_at=? WHERE id=?",
             (status, ctx.total_in + ctx.total_out, ctx.total_cost, db.now(), ctx.run_id))


def _fail_save(ctx, cid, status, reason, *, http, pipeline_ok=False, extra=None):
    _update(cid, status=status, status_reason=reason)
    db.audit("complaint_saved_without_ai", run_id=ctx.run_id, complaint_id=cid, actor=ctx.user["email"],
             validation="failed", detail={"status": status, "reason": reason})
    ctx.stage("persist", status, detail={"reason": reason}, validation="n/a")
    _finish_run(ctx, status)
    return _response(cid, ctx, ok=False, pipeline_ok=pipeline_ok, http=http, extra=extra)


def _model_failed(ctx, cid, model_id, why, trace):
    ctx.event("model_failed", model=model_id, why=why)
    alts = [m.id for m in all_models() if m.id != model_id and not gateway.breaker.is_open(m.id)]
    msg = f"Model {model_id} is not working ({why}). Please choose another model to continue."
    return _fail_save(ctx, cid, "AI_UNAVAILABLE", msg, http=202,
                      extra={"error": "MODEL_FAILED", "message": msg, "failed_model": model_id,
                             "alternative_models": alts, "trace": trace})


# ------------------------------------------------------------------ stage: media (parallel)
def _analyse_image(ctx, path, caption, test):
    started = time.time()
    system = prompts.SYSTEM_IMAGE
    user = prompts.build_image_user(caption or "")
    est = tokens.estimate_tokens(system) + tokens.estimate_tokens(user) + 800
    cands = router.select("describe_image", est, need_vision=True, disabled=test.get("disable_models", ()))
    if not cands:
        return None, {"note": "no vision-capable model available"}
    try:
        res = structured.generate(ctx, cands, stage="image_analysis", task="describe_image", system=system, user=user,
                                  schema=schemas.IMAGE_SCHEMA, image_path=path)
        return res.data, {"model": res.model_id, "trace": res.trace}
    except (structured.StructuredFailure, budget.BudgetExceeded) as e:
        return None, {"note": f"image analysis failed: {e}"}


def _analyse_audio(path):
    return media.transcribe_audio(path)


# ------------------------------------------------------------------ stage: long input (map-reduce)
def _reduce_long_text(ctx, text: str, test: dict) -> tuple[str, dict]:
    t0 = time.time()
    info = {"original_tokens": tokens.estimate_tokens(text), "levels": 0, "chunks": 0, "fallback_chunks": 0}
    current = text
    for level in range(2):
        if tokens.estimate_tokens(current) <= config.LONG_INPUT_THRESHOLD_TOKENS:
            break
        chunks = tokens.chunk_text(current, config.CHUNK_TOKENS, config.CHUNK_OVERLAP_TOKENS)
        info["levels"] += 1
        info["chunks"] += len(chunks)

        def summarise(i_chunk):
            i, chunk = i_chunk
            system = prompts.SYSTEM_SUMMARIZE
            user = prompts.build_summarize_user(chunk, i + 1, len(chunks))
            est = tokens.estimate_tokens(system) + tokens.estimate_tokens(user)
            cands = router.select("summarize_chunk", est, free_only=True, disabled=test.get("disable_models", ())) \
                or router.select("summarize_chunk", est, disabled=test.get("disable_models", ()))
            try:
                res = structured.generate(ctx, cands, stage="summarize_chunk", task="summarize_chunk", system=system,
                                          user=user, schema=schemas.CHUNK_SUMMARY_SCHEMA,
                                          params={"max_tokens": 300})
                return res.data["summary"], False
            except (structured.StructuredFailure, budget.BudgetExceeded):
                return chunk[:600], True      # controlled degradation: keep the head of the chunk verbatim

        with ThreadPoolExecutor(max_workers=4) as pool:
            parts = list(pool.map(summarise, list(enumerate(chunks))))
        info["fallback_chunks"] += sum(1 for _, fb in parts if fb)
        current = "\n".join(p for p, _ in parts)
    max_chars = config.LONG_INPUT_THRESHOLD_TOKENS * 4
    if len(current) > max_chars:
        current = current[:max_chars]
        info["hard_truncated"] = True
    info["reduced_tokens"] = tokens.estimate_tokens(current)
    ctx.stage("long_input_handling", "ok", detail=info, validation="chunk_summaries_valid", started=t0)
    return current, info


# ------------------------------------------------------------------ verification
def _compare(primary: dict, other: dict) -> dict:
    fields = {}
    fields["category"] = {"primary": primary["category"], "verifier": other["category"],
                          "agree": primary["category"] == other["category"]}
    fields["severity"] = {"primary": primary["severity"], "verifier": other["severity"],
                          "agree": abs(primary["severity"] - other["severity"]) <= 1}
    fields["hazard"] = {"primary": primary["hazard"], "verifier": other["hazard"],
                        "agree": primary["hazard"] == other["hazard"]}
    a = set(re.findall(r"[a-z0-9]+", (primary.get("location") or "").lower()))
    b = set(re.findall(r"[a-z0-9]+", (other.get("location") or "").lower()))
    if a and b:
        agree = len(a & b) / len(a | b) >= 0.4
    else:
        agree = True    # absence on one side is informational, not a conflict
    fields["location"] = {"primary": primary.get("location"), "verifier": other.get("location"), "agree": agree}
    return {"fields": fields, "agree": all(f["agree"] for f in fields.values()),
            "disagreeing_fields": [k for k, f in fields.items() if not f["agree"]]}


def _verify(ctx, text: str, primary: dict, extractor_id: str, free_only: bool, test: dict) -> dict:
    t0 = time.time()
    extractor = next((m for m in all_models() if m.id == extractor_id), None)
    system, user = prompts.SYSTEM_VERIFY, prompts.build_verify_user(text)
    est = tokens.estimate_tokens(system) + tokens.estimate_tokens(user)
    disabled = test.get("disable_models", ())
    cands = router.select("verify", est, exclude_ids=(extractor_id,), free_only=free_only,
                          prefer_other_vendor_than=extractor.vendor if extractor else None, disabled=disabled)
    if not cands:
        ctx.stage("verification", "skipped", validation="no independent model available",
                  detail={"reason": "no second model available"}, started=t0)
        return {"outcome": "FAILED", "reason": "no independent model available", "models": [extractor_id]}
    try:
        v = structured.generate(ctx, cands, stage="verification", task="verify", system=system, user=user,
                                schema=schemas.VERIFICATION_SCHEMA)
    except budget.BudgetExceeded as e:
        ctx.stage("verification", "skipped_budget", validation="skipped", detail={"reason": str(e)}, started=t0)
        return {"outcome": "SKIPPED_BUDGET", "reason": str(e), "models": [extractor_id]}
    except structured.StructuredFailure as e:
        ctx.stage("verification", "failed", validation=e.kind, detail={"trace": e.trace}, started=t0)
        return {"outcome": "FAILED", "reason": e.message, "models": [extractor_id], "trace": e.trace}

    cmp1 = _compare(primary, v.data)
    out = {"models": [extractor_id, v.model_id], "comparison": cmp1, "second_opinion": v.data}
    votes = [primary, v.data]
    if cmp1["agree"]:
        out["outcome"] = "AGREE"
    else:
        # conditional branch: independent third opinion
        used = {extractor_id, v.model_id}
        t_cands = router.select("tiebreak", est, exclude_ids=tuple(used), free_only=free_only, disabled=disabled)
        try:
            if not t_cands:
                raise structured.StructuredFailure("provider_unavailable", "no third model", [])
            tb = structured.generate(ctx, t_cands, stage="tiebreak", task="tiebreak", system=system, user=user,
                                     schema=schemas.VERIFICATION_SCHEMA)
            votes.append(tb.data)
            out["tiebreak"] = {"model": tb.model_id, "result": tb.data}
            out["models"].append(tb.model_id)
        except (structured.StructuredFailure, budget.BudgetExceeded):
            out["tiebreak"] = None
        cats = [x["category"] for x in votes]
        winner = max(set(cats), key=cats.count)
        if cats.count(winner) >= 2:
            out["outcome"] = "MAJORITY"
            out["consensus_category"] = winner
        else:
            out["outcome"] = "UNRESOLVED"
    sev = sorted(x["severity"] for x in votes)
    out["consensus"] = {
        "category": out.get("consensus_category", primary["category"]),
        "severity": sev[len(sev) // 2] if len(sev) % 2 else sev[-1],   # median; upper-middle on even count (safety)
        "hazard": any(x["hazard"] for x in votes),
    }
    ctx.stage("verification", out["outcome"].lower(), model_id=",".join(out["models"]),
              validation="structured_comparison",
              detail={"outcome": out["outcome"], "disagreeing_fields": cmp1["disagreeing_fields"]}, started=t0)
    return out


# ------------------------------------------------------------------ main entry point
def submit(user: dict, *, text: str = "", image_path: str | None = None, image_caption: str | None = None,
           audio_path: str | None = None, transcript: str | None = None, idempotency_key: str | None = None,
           test: dict | None = None, existing_id: int | None = None, retry_model: str | None = None) -> dict:
    test = test or {}
    text = (text or "").strip()
    transcript = (transcript or "").strip()
    ctx = RunContext(user=user, test=test)

    # ---- authorization + idempotency / duplicate-transaction protection (before any cost) ----
    if existing_id:
        row = db.q1("SELECT * FROM complaints WHERE id=?", (existing_id,))
        if not row or (row["user_id"] != user["id"] and user["role"] != "admin"):
            return {"ok": False, "saved": False, "http_status": 404, "error": "NOT_FOUND", "message": "Complaint not found."}
        if retry_model:
            # user picked a different model after the first one failed: re-run the saved complaint
            if row["status"] != "AI_UNAVAILABLE":
                return {"ok": False, "saved": False, "http_status": 409, "error": "NOT_RETRYABLE",
                        "message": f"Complaint is {row['status']}; it cannot be re-run with another model."}
            test = {**test, "no_cache": True, "strict_model": True, "force_models": {"extract": retry_model}}
            ctx = RunContext(user=user, test=test)
            for m in db.q("SELECT kind,path FROM media WHERE complaint_id=?", (existing_id,)):
                if m["kind"] == "image":
                    image_path = m["path"]
                elif m["kind"] == "audio":
                    audio_path = m["path"]
            cid = existing_id
            _update(cid, status="PROCESSING", status_reason=None)
            text = row["raw_text"]
        else:
            if row["status"] != "NEEDS_CLARIFICATION":
                return {"ok": False, "saved": False, "http_status": 409, "error": "NOT_AWAITING_CLARIFICATION",
                        "message": f"Complaint is {row['status']}; clarification not accepted."}
            if row["clarification_rounds"] >= config.MAX_CLARIFICATION_ROUNDS:
                return {"ok": False, "saved": False, "http_status": 409, "error": "TOO_MANY_CLARIFICATIONS",
                        "message": "Maximum clarification rounds reached; please contact the helpline."}
            cid = existing_id
            full_text = f"{row['raw_text']}\n\n[Citizen clarification] {text}".strip()
            _update(cid, raw_text=full_text, status="PROCESSING", clarification_rounds=row["clarification_rounds"] + 1)
            text = full_text
    else:
        if idempotency_key:
            row = db.q1("SELECT * FROM complaints WHERE user_id=? AND idempotency_key=?", (user["id"], idempotency_key))
            if row:
                ctx.complaint_id = row["id"]
                db.audit("duplicate_submission_blocked", complaint_id=row["id"], actor=user["email"],
                         validation="idempotency", detail={"key": idempotency_key})
                r = _response(row["id"], ctx, extra={"idempotent_replay": True,
                              "message": "Duplicate submission ignored (same idempotency key). Original ticket returned."})
                r["stages"], r["usage"] = [], {"input_tokens": 0, "output_tokens": 0, "estimated_cost_usd": 0.0}
                return r
        body_hash = _norm_hash(text + transcript)
        if (text or transcript):
            dup = db.q1("SELECT * FROM complaints WHERE user_id=? AND text_hash=? AND created_at >= datetime('now','-10 minutes')"
                        " AND status NOT IN ('REJECTED','AI_UNAVAILABLE','BUDGET_BLOCKED')", (user["id"], body_hash))
            if dup:
                db.audit("duplicate_submission_blocked", complaint_id=dup["id"], actor=user["email"],
                         validation="same_text_10min", detail={})
                r = _response(dup["id"], ctx, extra={"idempotent_replay": True,
                              "message": "Identical complaint from you was already submitted in the last 10 minutes; original returned."})
                r["stages"], r["usage"] = [], {"input_tokens": 0, "output_tokens": 0, "estimated_cost_usd": 0.0}
                return r
        rl = rules.citizen_rate_limit(user)
        if not rl.passed:
            db.audit("rate_limit_rejected", actor=user["email"], validation="rule_failed", detail=rl.as_dict())
            return {"ok": False, "saved": False, "http_status": 429, "error": "RATE_LIMIT", "message": rl.detail,
                    "rules": [rl.as_dict()]}
        try:
            cid = db.x("INSERT INTO complaints(user_id,idempotency_key,raw_text,text_hash,status,created_at,updated_at)"
                       " VALUES(?,?,?,?,?,?,?)",
                       (user["id"], idempotency_key, text or transcript, body_hash, "PROCESSING", db.now(), db.now()))
        except Exception:   # UNIQUE race on idempotency key
            row = db.q1("SELECT * FROM complaints WHERE user_id=? AND idempotency_key=?", (user["id"], idempotency_key))
            if row:
                return _response(row["id"], ctx, extra={"idempotent_replay": True})
            raise
    ctx.complaint_id = cid
    ctx.run_id = db.x("INSERT INTO workflow_runs(complaint_id,user_id,status,mode,prompt_version,started_at) VALUES(?,?,?,?,?,?)",
                      (cid, user["id"], "RUNNING", config.MODE, prompts.PROMPT_VERSION, db.now()))
    db.audit("workflow_started", run_id=ctx.run_id, complaint_id=cid, actor=user["email"],
             detail={"mode": config.MODE, "prompt_version": prompts.PROMPT_VERSION, "has_image": bool(image_path),
                     "has_audio": bool(audio_path), "test_controls": sorted(test.keys())})
    try:
        return _run(ctx, cid, user, text, transcript, image_path, image_caption, audio_path, test)
    except Exception as e:  # never report an unexpected failure as success
        db.audit("workflow_exception", run_id=ctx.run_id, complaint_id=cid, actor=user["email"], validation="error",
                 detail={"error": f"{type(e).__name__}: {e}"})
        return _fail_save(ctx, cid, "PENDING_REVIEW", f"Internal error during analysis: {type(e).__name__}", http=500)


def _run(ctx: RunContext, cid, user, text, transcript, image_path, image_caption, audio_path, test) -> dict:
    # ============ 1. PREPROCESSING (parallel media analysis) ============
    t0 = time.time()
    extra_parts, media_notes = [], {}
    if image_path:
        media_notes["image"] = media.validate_image(image_path)
        db.x("INSERT INTO media(complaint_id,kind,path,created_at) VALUES(?,?,?,?)", (cid, "image", image_path, db.now()))
    if audio_path:
        db.x("INSERT INTO media(complaint_id,kind,path,created_at) VALUES(?,?,?,?)", (cid, "audio", audio_path, db.now()))
    jobs = {}
    with ThreadPoolExecutor(max_workers=2) as pool:
        if image_path:
            jobs["image"] = pool.submit(_analyse_image, ctx, image_path, image_caption, test)
        if audio_path and not transcript:
            jobs["audio"] = pool.submit(_analyse_audio, audio_path)
        if "image" in jobs:
            img, info = jobs["image"].result()
            media_notes["image_analysis"] = info
            if img and (img["category_hint"] or img["confidence"] > 0):
                extra_parts.append(f"[Image observation - machine generated, unverified] {img['description']}"
                                   + (f" (category hint: {img['category_hint']})" if img["category_hint"] else ""))
            if image_caption:
                extra_parts.append(f"[Image caption from citizen] {image_caption}")
        if "audio" in jobs:
            tr, note = jobs["audio"].result()
            media_notes["audio"] = note
            if tr:
                transcript = tr
    if transcript and transcript not in text:
        extra_parts.append(f"[Voice transcript] {transcript}")
    original_text = "\n".join(p for p in [text, *extra_parts] if p).strip()
    masked, n_pii = security.mask_pii(original_text)
    injection_hits = security.scan_injection(original_text)
    n_tok = tokens.estimate_tokens(masked)
    pre = {"tokens_estimated": n_tok, "pii_items_masked": n_pii, "injection_indicators": injection_hits, "media": media_notes}
    if n_tok > config.MAX_INPUT_TOKENS:
        ctx.stage("preprocess", "rejected", validation="input_too_large", detail=pre, started=t0)
        return _fail_save(ctx, cid, "REJECTED", f"Input too large (~{n_tok} tokens; limit {config.MAX_INPUT_TOKENS})", http=413,
                          pipeline_ok=True)
    _update(cid, processed_text=masked)
    ctx.stage("preprocess", "ok", validation="normalised", detail=pre, started=t0)
    if injection_hits:
        db.audit("prompt_injection_indicators", run_id=ctx.run_id, complaint_id=cid, actor=user["email"],
                 validation="flagged", detail=injection_hits)

    # Nothing meaningful to analyse -> ask, don't spend money
    if not consistency.has_description(original_text) and not image_path:
        return _clarify(ctx, cid, {"missing": ["description"], "contradictions": [], "extraction": None},
                        "No usable description was provided.")

    # ============ 2. CACHE ============
    cache_key = hashlib.sha256(f"{config.MODE}|{prompts.PROMPT_VERSION}|{_norm_hash(masked)}".encode()).hexdigest()
    cached = None if test.get("no_cache") else db.q1("SELECT payload FROM llm_cache WHERE cache_key=?", (cache_key,))
    analysis_text = masked
    extraction = verification_cached = None
    extractor_id = None
    reduced = False
    free_only = False
    usage_cached = False

    if cached:
        payload = json.loads(cached["payload"])
        db.x("UPDATE llm_cache SET hits=hits+1 WHERE cache_key=?", (cache_key,))
        extraction, extractor_id = payload["extraction"], payload["extractor_id"]
        verification_cached = payload.get("verification")
        usage_cached = True
        ctx.stage("cache", "hit", model_id=extractor_id, validation="previously_validated",
                  detail={"saved_calls": 2 if verification_cached else 1, "cost_usd": 0.0})
    else:
        # ============ 3. LONG INPUT ============
        if n_tok > config.LONG_INPUT_THRESHOLD_TOKENS:
            analysis_text, _ = _reduce_long_text(ctx, masked, test)

        # ============ 4. PROMPT BUILD + MODEL SELECTION + BUDGET PLAN ============
        t0 = time.time()
        system, user_prompt = prompts.SYSTEM_EXTRACT, prompts.build_extract_user(analysis_text)
        est_in = tokens.estimate_tokens(system) + tokens.estimate_tokens(user_prompt)
        disabled = tuple(test.get("disable_models", ()))
        forced = (test.get("force_models") or {}).get("extract")
        cands = router.select("extract", est_in, forced=forced, disabled=disabled)
        strict = bool(forced and test.get("strict_model"))
        if strict:   # user chose this model: no silent fallback, ask them to pick another if it fails
            cands = [c for c in cands if c.spec.id == forced]
        remaining = budget.remaining(user["id"])
        est_ex = cands[0].spec.cost(est_in, cands[0].spec.params["max_tokens"] // 2) if cands else 0
        v_cands = router.select("verify", est_in, exclude_ids=(cands[0].spec.id,) if cands else (), disabled=disabled)
        est_ver = v_cands[0].spec.cost(est_in, 150) if v_cands else 0
        plan = {"remaining_budget_usd": round(remaining, 6), "est_extract_usd": round(est_ex, 6),
                "est_verify_usd": round(est_ver, 6), "est_input_tokens": est_in, "mode": "full"}
        if remaining + 1e-12 < est_ex:
            free = router.select("extract", est_in, free_only=True, forced=forced, disabled=disabled)
            if free and config.ALLOW_FREE_MODEL_WHEN_OVER_BUDGET and not test.get("disable_free_fallback"):
                cands, free_only, reduced = free, True, True
                plan["mode"] = "reduced: free open-weight model only, verification skipped"
            else:
                plan["mode"] = "blocked"
                ctx.stage("budget_plan", "blocked", validation="budget_exceeded", detail=plan, started=t0)
                db.audit("budget_blocked", run_id=ctx.run_id, complaint_id=cid, actor=user["email"],
                         validation="blocked", detail=plan)
                return _fail_save(ctx, cid, "BUDGET_BLOCKED", "AI budget exhausted; processing blocked", http=402,
                                  extra={"error": "BUDGET_EXCEEDED"})
        elif remaining + 1e-12 < est_ex + est_ver:
            reduced = True
            plan["mode"] = "reduced: verification skipped to stay within budget"
        ctx.stage("model_selection", "ok", model_id=cands[0].spec.id if cands else None, validation="n/a", detail={
            "task": "extract", "chosen": cands[0].spec.id if cands else None, "reason": cands[0].reason if cands else "none",
            "fallback_chain": [c.spec.id for c in cands], "budget_plan": plan, "prompt_version": prompts.PROMPT_VERSION}, started=t0)
        if not cands:
            if strict:
                return _model_failed(ctx, cid, forced, "is currently unavailable", [])
            return _fail_save(ctx, cid, "AI_UNAVAILABLE", "No eligible model available", http=202)

        # ============ 5. LLM EXTRACTION + SCHEMA VALIDATION (bounded retries, fallback) ============
        t0 = time.time()
        try:
            res = structured.generate(ctx, cands, stage="extract", task="extract", system=system, user=user_prompt,
                                      schema=schemas.EXTRACTION_SCHEMA)
        except budget.BudgetExceeded as e:
            ctx.stage("extract", "blocked", validation="budget_exceeded", detail={"reason": str(e)}, started=t0)
            return _fail_save(ctx, cid, "BUDGET_BLOCKED", str(e), http=402, extra={"error": "BUDGET_EXCEEDED"})
        except structured.StructuredFailure as e:
            ctx.stage("extract", "failed", validation=e.kind, detail={"trace": e.trace, "message": e.message}, started=t0)
            if strict and e.kind in ("invalid_output", "provider_unavailable"):
                return _model_failed(ctx, cid, forced, "returned an error" if e.kind == "provider_unavailable"
                                     else "returned unusable output", e.trace)
            if e.kind == "invalid_output":
                return _fail_save(ctx, cid, "PENDING_REVIEW",
                                  "AI output failed schema validation after bounded retries; queued for manual triage",
                                  http=202, extra={"error": "INVALID_AI_OUTPUT", "trace": e.trace})
            return _fail_save(ctx, cid, "AI_UNAVAILABLE", "All AI providers failed; queued for manual handling/retry",
                              http=202, extra={"error": "PROVIDER_FAILURE", "trace": e.trace})
        extraction, extractor_id = res.data, res.model_id
        ctx.stage("extract", "ok", model_id=extractor_id, validation="schema_valid",
                  detail={"attempts": res.attempts, "fallback_used": res.fallback_used, "trace": res.trace}, started=t0)

    # ============ 6. DETERMINISTIC GROUNDING / CONSISTENCY CHECKS ============
    t0 = time.time()
    notes = []
    ex = json.loads(json.dumps(extraction))      # work on a copy
    if ex.get("location") and not consistency.location_grounded(ex["location"], original_text):
        notes.append(f"ungrounded location '{ex['location']}' removed (not present in the input)")
        ex["location"] = None
    if not ex.get("location"):
        det = consistency.best_location(analysis_text) or consistency.best_location(original_text)
        if det:
            ex["location"] = det
            notes.append(f"location '{det}' recovered deterministically from the text")
    low = re.sub(r"\s+", " ", original_text.lower())
    good_quotes = [q for q in ex.get("evidence_quotes", []) if re.sub(r"\s+", " ", q.lower()).strip(" .") in low]
    if len(good_quotes) != len(ex.get("evidence_quotes", [])):
        notes.append(f"{len(ex['evidence_quotes']) - len(good_quotes)} unsupported evidence quote(s) removed")
    ex["evidence_quotes"] = good_quotes
    if ex.get("reported_date") and ex["reported_date"].lower() not in low and not any(
            d in low for d in consistency.find_dates(original_text)):
        notes.append(f"unsupported date '{ex['reported_date']}' removed")
        ex["reported_date"] = None
    signals = consistency.hazard_signals(original_text)
    if signals and not ex["hazard"]:
        ex["hazard"] = True
        notes.append(f"hazard raised from text evidence: {signals[:3]}")
    det_contra = consistency.detect_contradictions(analysis_text)
    fields = {c["field"] for c in ex["contradictions"]}
    for c in det_contra:
        if c["field"] not in fields:
            ex["contradictions"].append(c)
    missing = []
    if not ex.get("location"):
        missing.append("location")
    if not consistency.has_description(original_text):
        missing.append("description")
    if ex["category"] == "other":
        missing.append("category")
    ex["missing_fields"] = missing
    unsupported = {u["request"]: u for u in consistency.detect_unsupported(original_text)}
    for u in ex.get("unsupported_requests", []):
        unsupported.setdefault(u, {"request": u, "excerpt": ""})
    ex["unsupported_requests"] = list(unsupported)
    info_unavailable = [{"requested": u["request"], "answer": "Not available. This was not stated in your complaint and is not "
                         "held in the system, so no value is provided."} for u in unsupported.values()]
    grounded = []
    for ref in consistency.ticket_references(original_text):
        row = db.q1("SELECT * FROM complaints WHERE id=?", (ref,))
        if row and (row["user_id"] == user["id"] or user["role"] in ("officer", "admin")):
            grounded.append({"ticket": db.ticket_no(ref), "status": row["status"], "priority": row["priority"],
                             "source": "database"})
        else:
            grounded.append({"ticket": db.ticket_no(ref), "status": None, "source": "database",
                             "note": "not found or not accessible to you"})
    ctx.stage("grounding_check", "ok" if not notes else "corrected", validation="deterministic_checks",
              detail={"corrections": notes, "contradictions_found": ex["contradictions"], "missing": missing,
                      "hazard_signals": signals}, started=t0)

    _update(cid, extraction_json=ex, category=ex["category"], location=ex.get("location"), summary=ex["summary"],
            confidence=ex["confidence"], severity=ex["severity"], hazard=int(ex["hazard"]))
    if not usage_cached:
        db.x("INSERT OR REPLACE INTO llm_cache(cache_key,payload,hits,created_at) VALUES(?,?,0,?)",
             (cache_key, json.dumps({"extraction": extraction, "extractor_id": extractor_id}), db.now()))

    # ============ 7. CONDITIONAL: CLARIFICATION (no assumptions, no more cost) ============
    if missing or ex["contradictions"]:
        return _clarify(ctx, cid, {"missing": missing, "contradictions": ex["contradictions"], "extraction": ex},
                        "Required information is missing or conflicting",
                        extra={"information_unavailable": info_unavailable, "grounded_answers": grounded,
                               "grounding_corrections": notes})

    # ============ 8. MULTI-MODEL VERIFICATION ============
    if verification_cached:
        ver = verification_cached
        ctx.stage("verification", "cache_hit", validation="previously_validated", detail={"outcome": ver["outcome"]})
    elif reduced:
        ver = {"outcome": "SKIPPED_BUDGET", "reason": "budget-reduced processing", "models": [extractor_id]}
        ctx.stage("verification", "skipped_budget", validation="skipped", detail={"reason": ver["reason"]})
    else:
        ver = _verify(ctx, analysis_text, ex, extractor_id, free_only, test)
        if ver["outcome"] in ("AGREE", "MAJORITY", "UNRESOLVED"):
            db.x("UPDATE llm_cache SET payload=? WHERE cache_key=?",
                 (json.dumps({"extraction": extraction, "extractor_id": extractor_id, "verification": ver}), cache_key))
    category, severity, hazard = ex["category"], ex["severity"], ex["hazard"]
    if ver.get("consensus") and ver["outcome"] in ("AGREE", "MAJORITY"):
        category, severity = ver["consensus"]["category"], ver["consensus"]["severity"]
        hazard = hazard or ver["consensus"]["hazard"]
        if category != ex["category"]:
            ex["category"] = category
    _update(cid, verification_json=ver)

    # ============ 9. DUPLICATES + BUSINESS RULES + AUTHORIZATION ============
    t0 = time.time()
    dup = duplicates.find_duplicate(analysis_text, category, ex.get("location"), exclude_id=cid)
    decision = rules.evaluate(user=user, text=original_text, extraction=ex, category=category, severity=severity,
                              hazard=hazard, verification=ver, injection_hits=injection_hits, duplicate=dup)
    decision["duplicate"] = dup
    decision["results"].insert(0, {"rule": "R2.rate_limit", "passed": True,
                                   "detail": "checked before any AI call", "effect": ""})
    final = decision["final"]
    for rr in final["rejected_recommendations"]:
        db.audit("ai_recommendation_rejected", run_id=ctx.run_id, complaint_id=cid, actor=user["email"],
                 model_id=extractor_id, validation="rule_failed", detail=rr)
    ctx.stage("business_rules", decision["decision"].lower(), validation="deterministic",
              detail={"decision": decision["decision"], "failed_rules": [r["rule"] for r in decision["results"] if not r["passed"]],
                      "rejected_recommendations": final["rejected_recommendations"]}, started=t0)

    # ============ 10. DATABASE / ACTION (single transaction) ============
    t0 = time.time()
    hazard, severity = final["hazard"], final["severity"]
    ex_final = {**ex, "category": category, "severity": severity, "hazard": hazard}
    status_reason = "; ".join(decision["review_reasons"]) or None
    with db.tx() as conn:
        if decision["decision"] == "MERGE":
            master = conn.execute("SELECT * FROM complaints WHERE id=?", (dup["id"],)).fetchone()
            new_count = master["report_count"] + 1
            m_sev = max(master["severity"] or 1, severity)
            m_haz = bool(master["hazard"]) or hazard
            m_prio, m_score = rules.compute_priority(m_sev, m_haz, new_count, master["category"])
            conn.execute("UPDATE complaints SET report_count=?, severity=?, hazard=?, priority=?, priority_score=?, "
                         "needs_officer_ack=CASE WHEN ?='P1' THEN 1 ELSE needs_officer_ack END, updated_at=? WHERE id=?",
                         (new_count, m_sev, int(m_haz), m_prio, m_score, m_prio, db.now(), master["id"]))
            conn.execute("UPDATE complaints SET status='MERGED', duplicate_of=?, department=?, priority=?, priority_score=?,"
                         " rules_json=?, status_reason=?, updated_at=? WHERE id=?",
                         (master["id"], final["department"], m_prio, m_score, json.dumps(decision, default=str),
                          f"Duplicate of {db.ticket_no(master['id'])} (similarity {dup['score']})", db.now(), cid))
            action = {"type": "merge", "master": db.ticket_no(master["id"]), "master_report_count": new_count,
                      "master_priority": m_prio}
        else:
            prio, score = rules.compute_priority(severity, hazard, 1, category)
            status = "OPEN" if decision["decision"] == "CREATE" else "PENDING_REVIEW"
            ack = 1 if prio == "P1" else 0
            conn.execute("UPDATE complaints SET status=?, category=?, department=?, severity=?, hazard=?, priority=?,"
                         " priority_score=?, needs_officer_ack=?, rules_json=?, extraction_json=?, status_reason=?,"
                         " updated_at=? WHERE id=?",
                         (status, category, final["department"], severity, int(hazard), prio, score, ack,
                          json.dumps(decision, default=str), json.dumps(ex_final), status_reason, db.now(), cid))
            action = {"type": "create" if status == "OPEN" else "queue_for_review", "priority": prio,
                      "department": final["department"], "needs_officer_ack": bool(ack)}
    db.audit("complaint_persisted", run_id=ctx.run_id, complaint_id=cid, actor=user["email"], model_id=extractor_id,
             validation="rules_passed" if decision["decision"] != "REVIEW" else "human_review_required",
             detail={"action": action, "verification": ver.get("outcome"), "cost_usd": ctx.total_cost})
    ctx.stage("persist", "ok", validation="committed", detail=action, started=t0)
    _finish_run(ctx, "COMPLETED")
    resp = _response(cid, ctx, extra={
        "action": action, "information_unavailable": info_unavailable, "grounded_answers": grounded,
        "grounding_corrections": notes, "rejected_recommendations": final["rejected_recommendations"],
        "duplicate": dup, "cached": usage_cached, "reduced_processing": reduced})
    resp["extraction"] = ex_final
    return resp


def _clarify(ctx, cid, info: dict, reason: str, extra=None) -> dict:
    t0 = time.time()
    qs = []
    if "location" in info["missing"]:
        qs.append("Where exactly is the problem? Please give the street name, landmark or ward.")
    if "description" in info["missing"]:
        qs.append("Please describe what the problem is (e.g. pothole, garbage, water leakage, streetlight, drain).")
    if "category" in info["missing"] and "description" not in info["missing"]:
        qs.append("Which type of issue is this: pothole, garbage, water leakage, streetlight or drainage?")
    for c in info["contradictions"]:
        qs.append(f"Your complaint mentions different values for {c['field']}: {', '.join(map(str, c['values']))}. "
                  "Which one is correct?")
    _update(cid, status="NEEDS_CLARIFICATION", clarification_questions=qs, status_reason=reason)
    db.audit("clarification_requested", run_id=ctx.run_id, complaint_id=cid, actor=ctx.user["email"],
             validation="needs_clarification", detail={"missing": info["missing"], "contradictions": info["contradictions"]})
    ctx.stage("clarification", "needs_clarification", validation="no_assumptions_made",
              detail={"missing": info["missing"], "contradictions": info["contradictions"], "questions": qs}, started=t0)
    _finish_run(ctx, "NEEDS_CLARIFICATION")
    return _response(cid, ctx, extra={"action": {"type": "request_info"}, **(extra or {})})
