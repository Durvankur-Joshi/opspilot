"""Configuration constants for the OpsPilot agent."""

from pathlib import Path

MODEL = "gemini-3.5-flash-lite"
THINKING_LEVEL = "MEDIUM"    # LOW | MEDIUM | HIGH (gemini-3.8-flash default is MEDIUM)
MAX_OUTPUT_TOKENS = 65_536
TURN_CAP_USD = 5.00
SESSION_CAP_USD = 25.00
MAX_TOOL_CALLS_PER_TURN = 60
MAX_TOOL_RESULT_CHARS = 20_000

# Gemini 3.8 Flash Paid Tier prices, USD per 1M tokens (intro through Dec 2026; $0 on Free Tier).
# Note: thinking tokens are billed at PRICE_OUT.
PRICE_IN, PRICE_OUT = 0.75, 3.75
PRICE_CACHE_READ = 0.075       # implicit context caching: 90% discount on Gemini 3

SESSIONS_DIR = Path(__file__).resolve().parent / "sessions"

BLOCKED_NAMES = {".env", "credentials.json", "id_rsa"}
BLOCKED_SUFFIXES = {".pem", ".key"}
BLOCKED_PREFIXES = ("credentials",)
BLOCKED_DIRS = {".git", "node_modules", "__pycache__", ".venv"}
ALLOWED_CHECKS = {"pytest", "ruff", "git"}          # first word of a run_check command
ALLOWED_GIT = {"status", "diff", "log", "show"}
