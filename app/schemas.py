"""JSON Schemas for every critical structured AI output + validation helpers."""
import json
import re

from jsonschema import Draft202012Validator

from . import config

CAT = {"type": "string", "enum": config.CATEGORIES}

EXTRACTION_SCHEMA = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "ComplaintExtraction",
    "type": "object",
    "required": ["category", "confidence", "summary", "location", "severity", "hazard", "missing_fields",
                 "contradictions", "unsupported_requests", "evidence_quotes", "recommended_action",
                 "recommended_department", "injection_suspected"],
    "properties": {
        "category": CAT,
        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
        "summary": {"type": "string", "minLength": 3, "maxLength": 400},
        "location": {"type": ["string", "null"], "maxLength": 200},
        "severity": {"type": "integer", "minimum": 1, "maximum": 5},
        "hazard": {"type": "boolean"},
        "reported_date": {"type": ["string", "null"], "maxLength": 40},
        "missing_fields": {"type": "array", "items": {"enum": ["location", "description", "category"]}, "maxItems": 3},
        "contradictions": {
            "type": "array", "maxItems": 6,
            "items": {"type": "object", "required": ["field", "values"],
                      "properties": {"field": {"type": "string"},
                                     "values": {"type": "array", "items": {"type": "string"}, "minItems": 2}}},
        },
        "unsupported_requests": {"type": "array", "items": {"type": "string"}, "maxItems": 10},
        "evidence_quotes": {"type": "array", "items": {"type": "string", "maxLength": 200}, "maxItems": 6},
        "recommended_action": {"enum": ["create_ticket", "merge_duplicate", "request_info", "close_ticket",
                                        "escalate_p1", "reject"]},
        "recommended_department": {"type": ["string", "null"]},
        "injection_suspected": {"type": "boolean"},
    },
}

VERIFICATION_SCHEMA = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "IndependentVerification",
    "type": "object",
    "required": ["category", "severity", "hazard", "location", "confidence"],
    "properties": {
        "category": CAT,
        "severity": {"type": "integer", "minimum": 1, "maximum": 5},
        "hazard": {"type": "boolean"},
        "location": {"type": ["string", "null"], "maxLength": 200},
        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
    },
}

CHUNK_SUMMARY_SCHEMA = {
    "title": "ChunkSummary",
    "type": "object",
    "required": ["summary"],
    "properties": {"summary": {"type": "string", "minLength": 1, "maxLength": 1500}},
}

IMAGE_SCHEMA = {
    "title": "ImageObservation",
    "type": "object",
    "required": ["description", "category_hint", "confidence"],
    "properties": {
        "description": {"type": "string", "maxLength": 500},
        "category_hint": {"anyOf": [CAT, {"type": "null"}]},
        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
    },
}


class SchemaError(Exception):
    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind          # malformed_json | schema_violation
        self.message = message


def parse_json(text: str):
    """Tolerant parse: strips code fences / leading prose, but never repairs semantics."""
    s = (text or "").strip()
    if not s:
        raise SchemaError("malformed_json", "empty response")
    s = re.sub(r"^```(?:json)?\s*|\s*```$", "", s, flags=re.I)
    try:
        return json.loads(s)
    except json.JSONDecodeError:
        start, end = s.find("{"), s.rfind("}")
        if start != -1 and end > start:
            try:
                return json.loads(s[start:end + 1])
            except json.JSONDecodeError as e:
                raise SchemaError("malformed_json", f"invalid JSON: {e.msg} at pos {e.pos}")
        raise SchemaError("malformed_json", "no JSON object found in response")


def validate(data, schema: dict) -> None:
    errors = sorted(Draft202012Validator(schema).iter_errors(data), key=lambda e: list(e.path))
    if errors:
        msgs = []
        for e in errors[:5]:
            path = ".".join(str(p) for p in e.path) or "(root)"
            msgs.append(f"{path}: {e.message[:120]}")
        raise SchemaError("schema_violation", "; ".join(msgs))


def parse_and_validate(text: str, schema: dict):
    data = parse_json(text)
    validate(data, schema)
    return data
