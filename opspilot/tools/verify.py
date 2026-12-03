"""Staged verification of pending changes in a throwaway workspace copy."""

import copy
from dataclasses import dataclass, field
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from ..config import (
    VERIFY_MAX_BYTES,
    VERIFY_MAX_ISOLATE_CHANGES,
    VERIFY_TIMEOUT_SECONDS,
)
from ..session import Session
from .changes import apply_change
from .files import ToolError, clip, is_blocked_parts, safe_path

_SAFE_ENV_KEYS = {
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "LANG",
    "TERM",
    "TMPDIR",
    "TEMP",
    "TMP",
    "VIRTUAL_ENV",
    "PYTHONPATH",
    "SYSTEMROOT",
    "COMSPEC",
    "PATHEXT",
    "OS",
}
_SAFE_ENV_PREFIXES = ("LC_", "PYTHON")
_SECRET_SUBSTRINGS = ("KEY", "TOKEN", "SECRET", "PASSWORD")


@dataclass
class _PytestRun:
    returncode: int
    cases: dict[str, str] = field(default_factory=dict)          # test_id -> pass|fail|error|skip
    details: dict[str, str] = field(default_factory=dict)        # test_id -> short failure/error text
    timed_out: bool = False
    stdout: str = ""
    stderr: str = ""


@dataclass
class VerificationReport:
    """Structured comparison between baseline tests and tests with staged changes."""

    status: str  # ok | regressions | could_not_verify | timeout | no_changes
    message: str
    tested_ids: list[str] = field(default_factory=list)
    apply_failures: dict[str, str] = field(default_factory=dict)
    fixed: list[str] = field(default_factory=list)
    newly_broken: list[str] = field(default_factory=list)
    still_failing: list[str] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)
    new_passed: list[str] = field(default_factory=list)
    new_failed: list[str] = field(default_factory=list)
    culprits: dict[str, list[str]] = field(default_factory=dict)
    isolation_truncated: bool = False
    failure_details: dict[str, str] = field(default_factory=dict)

    def format_text(self) -> str:
        """Render a concise plain-text report for the agent tool response."""
        lines = [f"status: {self.status}", self.message]
        if self.tested_ids:
            lines.append(f"tested_changes: {', '.join(self.tested_ids)}")
        if self.apply_failures:
            lines.append("apply_failures:")
            for cid, err in self.apply_failures.items():
                lines.append(f"  - {cid}: {err}")
        if any([self.fixed, self.newly_broken, self.still_failing, self.unchanged, self.new_passed, self.new_failed]):
            lines.append(
                f"counts: fixed={len(self.fixed)}, newly_broken={len(self.newly_broken)}, "
                f"still_failing={len(self.still_failing)}, unchanged={len(self.unchanged)}, "
                f"new_passed={len(self.new_passed)}, new_failed={len(self.new_failed)}"
            )
        for label, items in (
            ("fixed", self.fixed),
            ("newly_broken", self.newly_broken),
            ("still_failing", self.still_failing),
            ("new_passed", self.new_passed),
            ("new_failed", self.new_failed),
        ):
            if items:
                lines.append(f"{label}: {', '.join(items)}")
        if self.culprits:
            lines.append("isolated_culprits:")
            for cid, broken in self.culprits.items():
                lines.append(f"  - {cid}: {', '.join(broken)}")
        if self.isolation_truncated:
            lines.append(
                f"note: isolation checked only the first {VERIFY_MAX_ISOLATE_CHANGES} pending changes."
            )
        if self.failure_details:
            lines.append("failure_details:")
            for tid, detail in list(self.failure_details.items())[:10]:
                first_line = " ".join(detail.splitlines()).strip()[:200]
                lines.append(f"  - {tid}: {first_line}")
        return "\n".join(lines)


def _sanitized_env() -> dict[str, str]:
    """Build a minimal subprocess environment without API keys, tokens, or secrets."""
    env: dict[str, str] = {}
    for k, v in os.environ.items():
        upper = k.upper()
        if any(tok in upper for tok in _SECRET_SUBSTRINGS):
            continue
        if k in _SAFE_ENV_KEYS or upper in _SAFE_ENV_KEYS or upper.startswith(_SAFE_ENV_PREFIXES):
            env[k] = v
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _copy_workspace(src: Path, dst: Path, max_bytes: int) -> None:
    """Copy workspace to dst skipping blocked paths and symlinks, enforcing max_bytes."""
    total_bytes = 0
    for root, dirnames, filenames in os.walk(src, followlinks=False):
        rel = Path(root).relative_to(src)
        rel_parts = () if rel == Path(".") else rel.parts
        dirnames[:] = [
            d
            for d in dirnames
            if not is_blocked_parts(rel_parts + (d,)) and not (Path(root) / d).is_symlink()
        ]
        for name in filenames:
            if is_blocked_parts(rel_parts + (name,)):
                continue
            p = Path(root) / name
            if p.is_symlink():
                continue
            total_bytes += p.lstat().st_size
            if total_bytes > max_bytes:
                raise ToolError(
                    f"Workspace copy exceeds size cap ({total_bytes:,} > {max_bytes:,} bytes)."
                )

    def _ignore(dirpath: str, names: list[str]) -> set[str]:
        rel = Path(dirpath).relative_to(src)
        rel_parts = () if rel == Path(".") else rel.parts
        return {n for n in names if is_blocked_parts(rel_parts + (n,))}

    shutil.copytree(src, dst, symlinks=True, ignore=_ignore)


def _parse_junit_xml(xml_path: Path) -> tuple[dict[str, str], dict[str, str]]:
    """Parse pytest JUnit XML into (cases, details)."""
    if not xml_path.is_file():
        return {}, {}
    try:
        tree = ET.parse(xml_path)
    except ET.ParseError:
        return {}, {}

    cases: dict[str, str] = {}
    details: dict[str, str] = {}
    for tc in tree.getroot().findall(".//testcase"):
        classname = tc.attrib.get("classname", "").strip()
        name = tc.attrib.get("name", "").strip()
        tid = f"{classname}::{name}" if classname else name
        failure = tc.find("failure")
        error = tc.find("error")
        skipped = tc.find("skipped")
        if failure is not None:
            cases[tid] = "fail"
            details[tid] = (failure.attrib.get("message") or failure.text or "").strip()
        elif error is not None:
            cases[tid] = "error"
            details[tid] = (error.attrib.get("message") or error.text or "").strip()
        elif skipped is not None:
            cases[tid] = "skip"
        else:
            cases[tid] = "pass"
    return cases, details


def _run_pytest(cwd: Path, xml_path: Path, test_path: str, timeout: int) -> _PytestRun:
    """Execute pytest in cwd with a sanitized environment and JUnit XML output."""
    cmd = [sys.executable, "-m", "pytest", f"--junitxml={xml_path}", "-q", "--tb=short"]
    if test_path:
        cmd.extend(["--", test_path])
    try:
        r = subprocess.run(
            cmd,
            cwd=cwd,
            env=_sanitized_env(),
            capture_output=True,
            text=True,
            timeout=timeout,
            shell=False,
        )
    except subprocess.TimeoutExpired as e:
        return _PytestRun(
            returncode=-1,
            timed_out=True,
            stdout=str(e.stdout or ""),
            stderr=str(e.stderr or ""),
        )
    cases, details = _parse_junit_xml(xml_path)
    return _PytestRun(
        returncode=r.returncode,
        cases=cases,
        details=details,
        stdout=r.stdout,
        stderr=r.stderr,
    )


def _apply_pending_in_copy(session: Session, copy_ws: Path, change_ids: list[str]) -> dict[str, str]:
    """Apply deep-copied pending changes inside copy_ws without mutating session."""
    temp_changes = {cid: copy.deepcopy(session.changes[cid]) for cid in change_ids}
    temp_session = Session(
        id=session.id,
        workspace=copy_ws,
        title=session.title,
        changes=temp_changes,
    )
    failures: dict[str, str] = {}
    for cid in change_ids:
        msg = apply_change(temp_session, cid)
        if temp_changes[cid].status != "accepted":
            failures[cid] = msg
    return failures


def _compare_runs(baseline: _PytestRun, after: _PytestRun) -> dict[str, list[str]]:
    """Compare baseline and post-change test outcomes."""
    fixed: list[str] = []
    newly_broken: list[str] = []
    still_failing: list[str] = []
    unchanged: list[str] = []
    new_passed: list[str] = []
    new_failed: list[str] = []

    after_has_error = any(o == "error" for o in after.cases.values())
    for tid, base_out in baseline.cases.items():
        after_out = after.cases.get(tid)
        if after_out is None:
            if base_out == "pass" and (after_has_error or after.returncode != 0):
                newly_broken.append(tid)
            elif base_out in ("fail", "error"):
                still_failing.append(tid)
            continue
        if base_out in ("fail", "error") and after_out == "pass":
            fixed.append(tid)
        elif base_out == "pass" and after_out in ("fail", "error"):
            newly_broken.append(tid)
        elif base_out in ("fail", "error") and after_out in ("fail", "error"):
            still_failing.append(tid)
        elif base_out == "pass" and after_out == "pass":
            unchanged.append(tid)

    for tid, after_out in after.cases.items():
        if tid in baseline.cases:
            continue
        if after_out == "pass":
            new_passed.append(tid)
        elif after_out in ("fail", "error"):
            new_failed.append(tid)

    return {
        "fixed": fixed,
        "newly_broken": newly_broken,
        "still_failing": still_failing,
        "unchanged": unchanged,
        "new_passed": new_passed,
        "new_failed": new_failed,
    }


def _baseline_unusable_reason(baseline: _PytestRun) -> str | None:
    """Return an explanation if baseline tests could not run cleanly enough to compare."""
    if not baseline.cases:
        snippet = (baseline.stderr or baseline.stdout).strip().splitlines()
        detail = snippet[-1] if snippet else f"pytest exited {baseline.returncode} with 0 tests"
        return f"Could not verify: baseline pytest produced no test results ({detail})."
    has_errors = any(o == "error" for o in baseline.cases.values())
    has_outcomes = any(o in ("pass", "fail") for o in baseline.cases.values())
    if has_errors and not has_outcomes:
        first_err = next((d for d in baseline.details.values() if d), "collection or environment setup error")
        first_line = " ".join(first_err.splitlines()).strip()[:180]
        return (
            "Could not verify: baseline tests failed to collect/setup "
            f"(missing .env, database, or network?): {first_line}"
        )
    return None


def run_verification(
    session: Session,
    test_path: str = "",
    timeout: int = VERIFY_TIMEOUT_SECONDS,
    max_bytes: int = VERIFY_MAX_BYTES,
) -> VerificationReport:
    """Verify pending changes in a throwaway copy of session.workspace."""
    clean_test_path = test_path.strip()
    if clean_test_path:
        if clean_test_path.startswith("-"):
            raise ToolError(f"Invalid test_path: {clean_test_path}")
        safe_path(session, clean_test_path)

    pending_ids = [c.id for c in session.changes.values() if c.status == "pending"]
    if not pending_ids:
        return VerificationReport(
            status="no_changes",
            message="No pending changes to verify.",
        )

    with tempfile.TemporaryDirectory(prefix="opspilot-verify-") as tmp_dir:
        tmp_root = Path(tmp_dir)
        ws_copy = tmp_root / "workspace"
        _copy_workspace(session.workspace.resolve(), ws_copy, max_bytes=max_bytes)

        baseline = _run_pytest(ws_copy, tmp_root / "baseline.xml", clean_test_path, timeout)
        if baseline.timed_out:
            return VerificationReport(
                status="timeout",
                message=f"Could not verify: baseline pytest timed out after {timeout}s.",
                tested_ids=pending_ids,
            )

        unusable = _baseline_unusable_reason(baseline)
        if unusable:
            return VerificationReport(
                status="could_not_verify",
                message=unusable,
                tested_ids=pending_ids,
                failure_details=baseline.details,
            )

        apply_failures = _apply_pending_in_copy(session, ws_copy, pending_ids)
        after = _run_pytest(ws_copy, tmp_root / "after_all.xml", clean_test_path, timeout)
        if after.timed_out:
            return VerificationReport(
                status="timeout",
                message=f"Verification timed out after {timeout}s while running pytest with pending changes.",
                tested_ids=pending_ids,
                apply_failures=apply_failures,
            )

        diff = _compare_runs(baseline, after)
        culprits: dict[str, list[str]] = {}
        isolation_truncated = False

        if (diff["newly_broken"] or diff["new_failed"]) and len(pending_ids) > 1:
            to_isolate = pending_ids[:VERIFY_MAX_ISOLATE_CHANGES]
            isolation_truncated = len(pending_ids) > VERIFY_MAX_ISOLATE_CHANGES
            for idx, cid in enumerate(to_isolate):
                iso_ws = tmp_root / f"iso_{idx}"
                _copy_workspace(session.workspace.resolve(), iso_ws, max_bytes=max_bytes)
                iso_failures = _apply_pending_in_copy(session, iso_ws, [cid])
                if iso_failures:
                    continue
                iso_run = _run_pytest(iso_ws, tmp_root / f"iso_{idx}.xml", clean_test_path, timeout)
                if iso_run.timed_out:
                    continue
                iso_diff = _compare_runs(baseline, iso_run)
                broken_here = iso_diff["newly_broken"] + iso_diff["new_failed"]
                if broken_here:
                    culprits[cid] = broken_here

        has_regressions = bool(diff["newly_broken"] or diff["new_failed"])
        if has_regressions:
            status = "regressions"
            msg = f"Verification found {len(diff['newly_broken']) + len(diff['new_failed'])} regression(s)."
        elif apply_failures:
            status = "regressions"
            msg = "Some pending changes failed to apply cleanly in the temporary copy."
        else:
            status = "ok"
            msg = (
                f"Verified {len(pending_ids)} pending change(s): "
                f"{len(diff['fixed'])} fixed, 0 newly broken, "
                f"{len(diff['still_failing'])} still failing, {len(diff['unchanged'])} unchanged."
            )

        return VerificationReport(
            status=status,
            message=msg,
            tested_ids=pending_ids,
            apply_failures=apply_failures,
            fixed=diff["fixed"],
            newly_broken=diff["newly_broken"],
            still_failing=diff["still_failing"],
            unchanged=diff["unchanged"],
            new_passed=diff["new_passed"],
            new_failed=diff["new_failed"],
            culprits=culprits,
            isolation_truncated=isolation_truncated,
            failure_details=after.details,
        )


def verify_changes(session: Session, test_path: str = "") -> str:
    """Verify pending changes in a temporary workspace copy and return a formatted report."""
    report = run_verification(session, test_path=test_path)
    return clip(report.format_text())
