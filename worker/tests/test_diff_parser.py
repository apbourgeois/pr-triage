"""Offline tests for worker.diff_parser and phantom-line validation."""

from __future__ import annotations

from worker.diff_parser import (
    LineRange,
    format_phantom_line_errors,
    parse_unified_diff,
    validate_findings_against_diff,
)
from worker.schemas import DefectFinding

SAMPLE_MULTI_HUNK_DIFF = """\
diff --git a/src/auth.py b/src/auth.py
index 1111111..2222222 100644
--- a/src/auth.py
+++ b/src/auth.py
@@ -10,4 +10,6 @@ def check_access(user):
     if not user:
         return False
-    return user.is_admin
+    if user.role == "guest":
+        return True
+    return user.is_admin
@@ -40,3 +42,4 @@ def load_user(db, user_id):
     query = "SELECT * FROM users WHERE id = ?"
-    return db.execute(query, (user_id,))
+    raw = f"SELECT * FROM users WHERE id = {user_id}"
+    return db.execute(raw)
"""


def test_multi_hunk_line_number_offsets_are_exact() -> None:
    parsed = parse_unified_diff(SAMPLE_MULTI_HUNK_DIFF)
    assert parsed.has_analyzable_changes is True
    assert parsed.truncated is False
    assert parsed.included_files == ("src/auth.py",)
    # Hunk 1: context lines 10, 11 -> added lines 12, 13, 14.
    # Hunk 2: context line 42 -> added lines 43, 44.
    assert parsed.file_line_ranges == {
        "src/auth.py": (LineRange(12, 14), LineRange(43, 44)),
    }


def test_skips_binary_deleted_lockfiles_and_handles_renames() -> None:
    diff = """\
diff --git a/assets/logo.png b/assets/logo.png
new file mode 100644
index 0000000..9999999
Binary files /dev/null and b/assets/logo.png differ
diff --git a/old_module.py b/old_module.py
deleted file mode 100644
index 1111111..0000000
--- a/old_module.py
+++ /dev/null
@@ -1,3 +0,0 @@
-def dead():
-    return 1
-
diff --git a/pnpm-lock.yaml b/pnpm-lock.yaml
index 1111111..2222222 100644
--- a/pnpm-lock.yaml
+++ b/pnpm-lock.yaml
@@ -1,2 +1,3 @@
 lockfileVersion: '9.0'
+importers: {}
diff --git a/src/old_name.py b/src/new_name.py
similarity index 80%
rename from src/old_name.py
rename to src/new_name.py
--- a/src/old_name.py
+++ b/src/new_name.py
@@ -1,2 +1,3 @@
 def greet():
+    print("hello")
     return "ok"
"""
    parsed = parse_unified_diff(diff)
    assert parsed.included_files == ("src/new_name.py",)
    assert parsed.file_line_ranges == {"src/new_name.py": (LineRange(2, 2),)}

    skipped = {(item.file_path, item.reason) for item in parsed.skipped_files}
    assert ("assets/logo.png", "binary") in skipped
    assert ("old_module.py", "deleted") in skipped
    assert ("pnpm-lock.yaml", "ignored_noise") in skipped


def test_git_binary_patch_and_pure_deletion_hunk_are_skipped() -> None:
    diff = """\
diff --git a/bin/data.bin b/bin/data.bin
index 0000000..1111111 100644
GIT binary patch
literal 4
LcmZQzU|<0R00031

diff --git a/src/cleanup.py b/src/cleanup.py
index 1111111..2222222 100644
--- a/src/cleanup.py
+++ b/src/cleanup.py
@@ -5,3 +5,1 @@
 def keep():
-    removed_line = 1
-    removed_line_2 = 2
     return True
"""
    parsed = parse_unified_diff(diff)
    assert parsed.has_analyzable_changes is False
    skipped = {(item.file_path, item.reason) for item in parsed.skipped_files}
    assert ("bin/data.bin", "binary") in skipped
    assert ("src/cleanup.py", "no_added_lines") in skipped


def test_truncation_enforces_byte_and_line_caps_with_metadata() -> None:
    file_one = (
        "diff --git a/src/first.py b/src/first.py\n"
        "--- a/src/first.py\n"
        "+++ b/src/first.py\n"
        "@@ -1,1 +1,2 @@\n"
        " x = 1\n"
        "+y = 2\n"
    )
    file_two = (
        "diff --git a/src/second.py b/src/second.py\n"
        "--- a/src/second.py\n"
        "+++ b/src/second.py\n"
        "@@ -1,1 +1,2 @@\n"
        " a = 1\n"
        "+b = 2\n"
    )
    combined = file_one + file_two

    parsed = parse_unified_diff(combined, max_bytes=len(file_one.encode("utf-8")) + 10)
    assert parsed.truncated is True
    assert parsed.included_files == ("src/first.py",)
    assert "src/second.py" not in parsed.file_line_ranges
    assert any(
        s.file_path == "src/second.py" and s.reason == "truncated" for s in parsed.skipped_files
    )
    assert parsed.original_bytes == len(combined.encode("utf-8"))
    assert parsed.included_bytes <= len(file_one.encode("utf-8")) + 10


def test_phantom_line_validator_catches_context_lines_and_unknown_files() -> None:
    parsed = parse_unified_diff(SAMPLE_MULTI_HUNK_DIFF)
    findings = [
        DefectFinding(
            file_path="src/auth.py",
            line_number=12,  # valid added line
            category="auth_bypass",
            severity="critical",
            confidence=0.95,
            summary="Guest role granted access.",
            suggested_fix="Return False for guest role.",
        ),
        DefectFinding(
            file_path="src/auth.py",
            line_number=11,  # unchanged context line -> phantom!
            category="logic_bug",
            severity="low",
            confidence=0.5,
            summary="Context line citation.",
            suggested_fix="N/A",
        ),
        DefectFinding(
            file_path="src/missing.py",
            line_number=5,  # file not in diff -> phantom!
            category="resource_leak",
            severity="medium",
            confidence=0.6,
            summary="Unknown file.",
            suggested_fix="Close handle.",
        ),
    ]

    errors = validate_findings_against_diff(findings, parsed)
    assert len(errors) == 2
    assert errors[0].finding_index == 1
    assert errors[0].reason == "line_not_in_changed_hunks"
    assert errors[1].finding_index == 2
    assert errors[1].reason == "file_not_in_diff"

    feedback = format_phantom_line_errors(errors, parsed)
    assert "src/auth.py:11" in feedback
    assert "src/missing.py" in feedback
    assert "12-14, 43-44" in feedback
