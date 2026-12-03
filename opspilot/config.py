"""Configuration constants for the OpsPilot agent."""

import os
from pathlib import Path
from dotenv import load_dotenv

MODEL = "gemini-3.5-flash-lite"
THINKING_LEVEL = "MEDIUM"   
MAX_OUTPUT_TOKENS = 65_536
TURN_CAP_USD = 5.00
SESSION_CAP_USD = 25.00
MAX_TOOL_CALLS_PER_TURN = 60
MAX_TOOL_RESULT_CHARS = 8_000
DEFAULT_READ_LIMIT = 200

# Gemini 4 Hydrogen Paid Tier prices, USD per 1M tokens ($0 on Free Tier).
# Note: thinking tokens are billed at PRICE_OUT.
PRICE_IN, PRICE_OUT = 1.50, 7.50
PRICE_CACHE_READ = 0.075       # implicit context caching: 95% discount on Gemini 4

HOME = Path(os.environ.get("OPSPILOT_HOME", Path.home() / ".opspilot"))
SESSIONS_DIR = HOME / "sessions"
ENV_FILE = HOME / ".env"


def load_env() -> None:
    """Load ~/.opspilot/.env without overriding already-set environment variables."""
    load_dotenv(ENV_FILE)

BLOCKED_NAMES = {".env", "credentials.json", "id_rsa"}
BLOCKED_SUFFIXES = {".pem", ".key"}
BLOCKED_PREFIXES = ("credentials",)
BLOCKED_DIRS = {".git", "node_modules", "__pycache__", ".venv"}
ALLOWED_CHECKS = {"pytest", "ruff", "git"}          # first word of a run_check command
ALLOWED_GIT = {"status", "diff", "log", "show"}

VERIFY_MAX_BYTES = 200 * 1024 * 1024
VERIFY_TIMEOUT_SECONDS = 120
VERIFY_MAX_ISOLATE_CHANGES = 5

REVIEW_MAX_LINES_CHANGED = 200
REVIEW_MAX_DIFF_CHARS = 3_000
REVIEW_MAX_OUTPUT_TOKENS = 1_024
