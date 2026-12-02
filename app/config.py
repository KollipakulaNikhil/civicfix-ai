"""Central configuration. All secrets come from the environment (backend only)."""
import os
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")

DATA_DIR = Path(os.getenv("CIVICFIX_DATA_DIR", BASE_DIR / "data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
UPLOAD_DIR = DATA_DIR / "uploads"
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)


def db_path() -> str:
    return os.getenv("CIVICFIX_DB", str(DATA_DIR / "civicfix.db"))


SECRET_KEY = os.getenv("CIVICFIX_SECRET", "dev-only-secret-change-me")
TOKEN_TTL_SECONDS = 12 * 3600

# ---- providers ----
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")   # free tier: https://aistudio.google.com/apikey
GEMINI_BASE_URL = os.getenv("GEMINI_BASE_URL", "https://generativelanguage.googleapis.com/v1beta/openai")
GEMINI_FLASH_MODEL = os.getenv("GEMINI_FLASH_MODEL", "gemini-3.5-flash")
GEMINI_LITE_MODEL = os.getenv("GEMINI_LITE_MODEL", "gemini-3.5-flash-lite")
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "")       # free tier: https://console.groq.com/keys
GROQ_BASE_URL = os.getenv("GROQ_BASE_URL", "https://api.groq.com/openai/v1")
GROQ_LARGE_MODEL = os.getenv("GROQ_LARGE_MODEL", "openai/gpt-oss-120b")   # open-weight
GROQ_SMALL_MODEL = os.getenv("GROQ_SMALL_MODEL", "openai/gpt-oss-20b")      # open-weight
OLLAMA_URL = os.getenv("OLLAMA_URL", "")  # empty => open-weight local model disabled in live mode
OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "llama3.1:8b")

_requested_mode = os.getenv("CIVICFIX_MODE", "auto").lower()
_has_live = bool(GEMINI_API_KEY or GROQ_API_KEY or OLLAMA_URL)
MODE = "sim" if _requested_mode == "sim" or (_requested_mode == "auto" and not _has_live) else "live"

# ---- gateway ----
REQUEST_TIMEOUT_S = float(os.getenv("CIVICFIX_LLM_TIMEOUT", "30"))
MAX_TRANSIENT_RETRIES = 2          # per model, for timeout / rate-limit / 5xx
BACKOFF_BASE_S = float(os.getenv("CIVICFIX_BACKOFF_BASE", "0.2"))
MAX_SCHEMA_ATTEMPTS_PER_MODEL = 2  # first try + one repair attempt
MAX_MODELS_PER_STAGE = 2           # escalate to at most one more model on invalid output
BREAKER_THRESHOLD = 3
BREAKER_COOLDOWN_S = 60

# ---- cost / context ----
PROJECT_BUDGET_USD = float(os.getenv("CIVICFIX_PROJECT_BUDGET_USD", "5.00"))
USER_DAILY_BUDGET_USD = float(os.getenv("CIVICFIX_USER_DAILY_BUDGET_USD", "0.25"))
ALLOW_FREE_MODEL_WHEN_OVER_BUDGET = True
LONG_INPUT_THRESHOLD_TOKENS = 1200   # above this we map-reduce summarise instead of sending raw
CHUNK_TOKENS = 700
CHUNK_OVERLAP_TOKENS = 60
MAX_INPUT_TOKENS = 60000             # hard reject above this
EST_OUTPUT_TOKENS = 450

# ---- business rules ----
MAX_COMPLAINTS_PER_DAY = 5
MAX_CLARIFICATION_ROUNDS = 3
DUPLICATE_THRESHOLD = 0.55
SEED_DEMO = os.getenv("CIVICFIX_SEED_DEMO", "1") == "1"

CATEGORIES = ["pothole", "garbage", "water_leakage", "streetlight", "drainage", "other"]
CATEGORY_DEPARTMENT = {
    "pothole": "Roads & Infrastructure",
    "garbage": "Solid Waste Management",
    "water_leakage": "Water Supply",
    "streetlight": "Electrical & Street Lighting",
    "drainage": "Drainage & Sewerage",
    "other": "General Grievance Cell",
}
DEPARTMENTS = list(CATEGORY_DEPARTMENT.values())
