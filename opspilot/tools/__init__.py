"""Tool declarations for Gemini and dispatch table for the agent loop."""

from google.genai import types
from .changes import (
    apply_change,
    diff_of,
    propose_edit,
    propose_new_file,
    reject_change,
)
from .checks import run_check
from .files import ToolError, clip, list_files, read_file, safe_path, search
from .verify import VerificationReport, run_verification, verify_changes


def _tool(name: str, description: str, props: dict, required: list[str]) -> dict:
    return {
        "name": name,
        "description": description,
        "parameters_json_schema": {
            "type": "object",
            "properties": props,
            "required": required,
            "additionalProperties": False,
        },
    }


_S = {"type": "string"}
_I = {"type": "integer"}

TOOL_SCHEMAS = [
    _tool(
        "list_files",
        "List files under a folder of the workspace. Use a glob pattern like '*.py'.",
        {"path": _S, "pattern": _S},
        [],
    ),
    _tool(
        "read_file",
        "Read a text file with line numbers. Use offset/limit for long files.",
        {"path": _S, "offset": _I, "limit": _I},
        ["path"],
    ),
    _tool(
        "search",
        "Regex search across workspace files. Returns file:line: text.",
        {"regex": _S, "path": _S, "glob": _S},
        ["regex"],
    ),
    _tool(
        "propose_edit",
        "Propose replacing old_text with new_text in a file. old_text must match exactly once. "
        "The edit is queued for the user's review and is NOT applied.",
        {"path": _S, "old_text": _S, "new_text": _S, "reason": _S},
        ["path", "old_text", "new_text", "reason"],
    ),
    _tool(
        "propose_new_file",
        "Propose creating a new file. Queued for review, not created.",
        {"path": _S, "content": _S, "reason": _S},
        ["path", "content", "reason"],
    ),
    _tool(
        "run_check",
        "Run an allowlisted check (pytest, ruff, git status/diff/log/show) in the "
        "workspace. Runs against the CURRENT files, not pending proposals.",
        {"command": _S},
        ["command"],
    ),
    _tool(
        "verify_changes",
        "Test all pending proposals in a throwaway copy of the workspace using pytest, "
        "comparing against a baseline run to classify Fixed, Newly broken, Still failing, "
        "and Unchanged tests. Leaves the real workspace untouched.",
        {"test_path": _S},
        [],
    ),
]

TOOL_DECLARATIONS = [
    types.FunctionDeclaration(
        name=t["name"],
        description=t["description"],
        parameters_json_schema=t["parameters_json_schema"],
    )
    for t in TOOL_SCHEMAS
]

GEMINI_TOOLS = [types.Tool(function_declarations=TOOL_DECLARATIONS)]

DISPATCH = {
    "list_files": list_files,
    "read_file": read_file,
    "search": search,
    "propose_edit": propose_edit,
    "propose_new_file": propose_new_file,
    "run_check": run_check,
    "verify_changes": verify_changes,
}

SCHEMA_BY_NAME = {t["name"]: t["parameters_json_schema"] for t in TOOL_SCHEMAS}

__all__ = [
    "DISPATCH",
    "GEMINI_TOOLS",
    "SCHEMA_BY_NAME",
    "TOOL_DECLARATIONS",
    "TOOL_SCHEMAS",
    "ToolError",
    "VerificationReport",
    "apply_change",
    "clip",
    "diff_of",
    "list_files",
    "propose_edit",
    "propose_new_file",
    "read_file",
    "reject_change",
    "run_check",
    "run_verification",
    "safe_path",
    "search",
    "verify_changes",
]
