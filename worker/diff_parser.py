"""Deterministic unified-diff parser and phantom-line citation validator."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath

from worker.schemas import DefectFinding

DEFAULT_MAX_DIFF_BYTES = 120_000
DEFAULT_MAX_DIFF_LINES = 2_500

IGNORED_FILENAMES: frozenset[str] = frozenset(
    {
        "pnpm-lock.yaml",
        "package-lock.json",
        "npm-shrinkwrap.json",
        "yarn.lock",
        "uv.lock",
        "poetry.lock",
        "pipfile.lock",
        "cargo.lock",
        "gemfile.lock",
        "composer.lock",
        "go.sum",
        "flake.lock",
        "bun.lock",
        "bun.lockb",
    }
)

IGNORED_DIR_SEGMENTS: frozenset[str] = frozenset(
    {
        "node_modules",
        "dist",
        "build",
        "cdk.out",
        "vendor",
        ".next",
        "coverage",
        "__pycache__",
    }
)

IGNORED_SUFFIXES: tuple[str, ...] = (
    ".min.js",
    ".min.css",
    ".map",
    ".pb.go",
    ".pb.py",
    "_pb2.py",
    ".generated.ts",
    ".generated.tsx",
    ".generated.js",
    ".generated.py",
    ".snap",
)

_DIFF_GIT_RE = re.compile(r'^diff --git (?:"a/(.+?)"|a/(.+?)) (?:"b/(.+?)"|b/(.+?))$')
_HUNK_HEADER_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


@dataclass(frozen=True)
class LineRange:
    """Inclusive 1-based line range within a file's new version."""

    start: int
    end: int

    def contains(self, line_number: int) -> bool:
        return self.start <= line_number <= self.end

    def format(self) -> str:
        if self.start == self.end:
            return str(self.start)
        return f"{self.start}-{self.end}"


@dataclass(frozen=True)
class SkippedFile:
    """Metadata describing a file omitted from LLM analysis."""

    file_path: str
    reason: str


@dataclass(frozen=True)
class ParsedDiff:
    """Normalized diff content, valid changed line ranges, and truncation metadata."""

    file_line_ranges: dict[str, tuple[LineRange, ...]]
    filtered_diff: str
    included_files: tuple[str, ...]
    skipped_files: tuple[SkippedFile, ...]
    truncated: bool
    original_bytes: int
    included_bytes: int
    original_lines: int
    included_lines: int

    @property
    def has_analyzable_changes(self) -> bool:
        return bool(self.file_line_ranges)

    def format_valid_hunks_summary(self) -> str:
        if not self.file_line_ranges:
            return "(no analyzable added or modified lines)"
        lines: list[str] = []
        for file_path in self.included_files:
            ranges = self.file_line_ranges.get(file_path, ())
            formatted = ", ".join(r.format() for r in ranges)
            lines.append(f"- {file_path}: {formatted}")
        return "\n".join(lines)

    def to_metadata_dict(self) -> dict[str, object]:
        return {
            "truncated": self.truncated,
            "original_bytes": self.original_bytes,
            "included_bytes": self.included_bytes,
            "original_lines": self.original_lines,
            "included_lines": self.included_lines,
            "included_files": list(self.included_files),
            "skipped_files": [
                {"file_path": item.file_path, "reason": item.reason} for item in self.skipped_files
            ],
            "file_line_ranges": {
                path: [r.format() for r in ranges] for path, ranges in self.file_line_ranges.items()
            },
        }


@dataclass(frozen=True)
class PhantomLineError:
    """Structured violation when a finding cites an unedited file or line."""

    finding_index: int
    file_path: str
    line_number: int
    reason: str
    valid_ranges: tuple[LineRange, ...]

    def format_message(self) -> str:
        if not self.valid_ranges:
            return (
                f"findings[{self.finding_index}]: file '{self.file_path}' (line "
                f"{self.line_number}) has no analyzable added/modified lines in this diff "
                f"({self.reason})."
            )
        ranges_text = ", ".join(r.format() for r in self.valid_ranges)
        return (
            f"findings[{self.finding_index}]: '{self.file_path}:{self.line_number}' is outside "
            f"changed hunks ({self.reason}). Valid added/modified lines for '{self.file_path}': "
            f"{ranges_text}."
        )


def _unquote_git_path(raw: str) -> str:
    cleaned = raw.strip()
    if len(cleaned) >= 2 and cleaned.startswith('"') and cleaned.endswith('"'):
        cleaned = cleaned[1:-1].encode("utf-8").decode("unicode_escape")
    return cleaned


def _strip_diff_prefix(path_token: str) -> str:
    # Strip optional timestamp suffix after a tab in unified diff headers.
    token = path_token.split("\t", 1)[0].strip()
    unquoted = _unquote_git_path(token)
    if unquoted.startswith("b/") or unquoted.startswith("a/"):
        return unquoted[2:]
    return unquoted


def _is_ignored_path(file_path: str) -> bool:
    posix = PurePosixPath(file_path)
    lower_name = posix.name.lower()
    if lower_name in IGNORED_FILENAMES:
        return True
    if any(part.lower() in IGNORED_DIR_SEGMENTS for part in posix.parts[:-1]):
        return True
    return any(lower_name.endswith(suffix) for suffix in IGNORED_SUFFIXES)


def _collapse_lines_to_ranges(line_numbers: Sequence[int]) -> tuple[LineRange, ...]:
    if not line_numbers:
        return ()
    ordered = sorted(set(line_numbers))
    ranges: list[LineRange] = []
    start = ordered[0]
    end = ordered[0]
    for num in ordered[1:]:
        if num == end + 1:
            end = num
        else:
            ranges.append(LineRange(start=start, end=end))
            start = num
            end = num
    ranges.append(LineRange(start=start, end=end))
    return tuple(ranges)


@dataclass(frozen=True)
class _ParsedHunk:
    lines: tuple[str, ...]
    added_line_numbers: tuple[int, ...]


@dataclass(frozen=True)
class _ParsedFileSection:
    file_path: str
    header_lines: tuple[str, ...]
    hunks: tuple[_ParsedHunk, ...]
    skip_reason: str | None = None


def _split_file_sections(raw_diff: str) -> list[list[str]]:
    sections: list[list[str]] = []
    current: list[str] = []
    for line in raw_diff.splitlines():
        if line.startswith("diff --git "):
            if current:
                sections.append(current)
            current = [line]
        elif current:
            current.append(line)
    if current:
        sections.append(current)
    return sections


def _parse_file_section(section_lines: list[str]) -> _ParsedFileSection:
    header_lines: list[str] = []
    file_path = ""
    is_binary = False
    is_deleted = False

    first_line = section_lines[0]
    git_match = _DIFF_GIT_RE.match(first_line)
    if git_match is not None:
        new_path_raw = git_match.group(3) or git_match.group(4) or ""
        file_path = _unquote_git_path(new_path_raw)

    hunks: list[_ParsedHunk] = []
    idx = 0
    total = len(section_lines)

    # Parse file-level header lines until the first hunk.
    while idx < total:
        line = section_lines[idx]
        if _HUNK_HEADER_RE.match(line):
            break
        header_lines.append(line)
        if line.startswith("deleted file mode "):
            is_deleted = True
        elif line.startswith("rename to "):
            file_path = _unquote_git_path(line[len("rename to ") :])
        elif line.startswith("+++ "):
            target = line[4:].split("\t", 1)[0].strip()
            if target == "/dev/null":
                is_deleted = True
            else:
                file_path = _strip_diff_prefix(target)
        elif line.startswith("Binary files ") or line == "GIT binary patch":
            is_binary = True
        idx += 1

    if not file_path:
        file_path = "<unknown>"

    if is_binary:
        return _ParsedFileSection(
            file_path=file_path,
            header_lines=tuple(header_lines),
            hunks=(),
            skip_reason="binary",
        )
    if is_deleted:
        return _ParsedFileSection(
            file_path=file_path,
            header_lines=tuple(header_lines),
            hunks=(),
            skip_reason="deleted",
        )
    if _is_ignored_path(file_path):
        return _ParsedFileSection(
            file_path=file_path,
            header_lines=tuple(header_lines),
            hunks=(),
            skip_reason="ignored_noise",
        )

    # Parse hunks using exact old/new line counters from @@ headers.
    while idx < total:
        hunk_header = section_lines[idx]
        hunk_match = _HUNK_HEADER_RE.match(hunk_header)
        if hunk_match is None:
            idx += 1
            continue

        old_remaining = int(hunk_match.group(2)) if hunk_match.group(2) is not None else 1
        new_line = int(hunk_match.group(3))
        new_remaining = int(hunk_match.group(4)) if hunk_match.group(4) is not None else 1

        hunk_lines: list[str] = [hunk_header]
        added_lines: list[int] = []
        idx += 1

        while idx < total:
            line = section_lines[idx]
            if _HUNK_HEADER_RE.match(line):
                break
            if line.startswith("\\ No newline at end of file"):
                hunk_lines.append(line)
                idx += 1
                continue
            if old_remaining == 0 and new_remaining == 0:
                break

            if line.startswith("+"):
                hunk_lines.append(line)
                added_lines.append(new_line)
                new_line += 1
                if new_remaining > 0:
                    new_remaining -= 1
            elif line.startswith("-"):
                hunk_lines.append(line)
                if old_remaining > 0:
                    old_remaining -= 1
            elif line.startswith(" ") or line == "":
                hunk_lines.append(line)
                new_line += 1
                if old_remaining > 0:
                    old_remaining -= 1
                if new_remaining > 0:
                    new_remaining -= 1
            else:
                break
            idx += 1

        hunks.append(
            _ParsedHunk(
                lines=tuple(hunk_lines),
                added_line_numbers=tuple(added_lines),
            )
        )

    if not any(hunk.added_line_numbers for hunk in hunks):
        return _ParsedFileSection(
            file_path=file_path,
            header_lines=tuple(header_lines),
            hunks=(),
            skip_reason="no_added_lines",
        )

    return _ParsedFileSection(
        file_path=file_path,
        header_lines=tuple(header_lines),
        hunks=tuple(hunks),
    )


def _utf8_line_block_bytes(lines: Sequence[str], *, has_preceding_lines: bool) -> int:
    if not lines:
        return 0
    text = "\n".join(lines)
    extra_sep = 1 if has_preceding_lines else 0
    return len(text.encode("utf-8")) + extra_sep


def parse_unified_diff(
    raw_diff: str,
    *,
    max_bytes: int = DEFAULT_MAX_DIFF_BYTES,
    max_lines: int = DEFAULT_MAX_DIFF_LINES,
) -> ParsedDiff:
    """Parse a git unified diff, filtering noise and enforcing byte/line budgets."""
    original_bytes = len(raw_diff.encode("utf-8"))
    original_lines = len(raw_diff.splitlines())

    sections = _split_file_sections(raw_diff)
    file_line_ranges: dict[str, tuple[LineRange, ...]] = {}
    included_files: list[str] = []
    skipped_files: list[SkippedFile] = []
    included_diff_lines: list[str] = []
    included_bytes = 0
    truncated = False

    for raw_section in sections:
        parsed = _parse_file_section(raw_section)
        if parsed.skip_reason is not None:
            skipped_files.append(SkippedFile(file_path=parsed.file_path, reason=parsed.skip_reason))
            continue

        if truncated:
            skipped_files.append(SkippedFile(file_path=parsed.file_path, reason="truncated"))
            continue

        # Select as many complete hunks from this file as fit within remaining budget.
        header_cost_bytes = _utf8_line_block_bytes(
            parsed.header_lines,
            has_preceding_lines=bool(included_diff_lines),
        )
        header_cost_lines = len(parsed.header_lines)

        selected_hunks: list[_ParsedHunk] = []
        running_bytes = included_bytes + header_cost_bytes
        running_lines = len(included_diff_lines) + header_cost_lines

        for hunk in parsed.hunks:
            hunk_bytes = _utf8_line_block_bytes(hunk.lines, has_preceding_lines=True)
            hunk_lines = len(hunk.lines)
            if running_bytes + hunk_bytes > max_bytes or running_lines + hunk_lines > max_lines:
                truncated = True
                break
            selected_hunks.append(hunk)
            running_bytes += hunk_bytes
            running_lines += hunk_lines

        added_in_selected = [
            line_num for hunk in selected_hunks for line_num in hunk.added_line_numbers
        ]
        if not selected_hunks or not added_in_selected:
            truncated = True
            skipped_files.append(SkippedFile(file_path=parsed.file_path, reason="truncated"))
            continue

        included_diff_lines.extend(parsed.header_lines)
        for hunk in selected_hunks:
            included_diff_lines.extend(hunk.lines)
        included_bytes = running_bytes

        merged_added = list(added_in_selected)
        if parsed.file_path in file_line_ranges:
            for existing_range in file_line_ranges[parsed.file_path]:
                merged_added.extend(range(existing_range.start, existing_range.end + 1))
        else:
            included_files.append(parsed.file_path)

        file_line_ranges[parsed.file_path] = _collapse_lines_to_ranges(merged_added)

    filtered_diff = "\n".join(included_diff_lines)
    if filtered_diff:
        filtered_diff += "\n"

    return ParsedDiff(
        file_line_ranges=file_line_ranges,
        filtered_diff=filtered_diff,
        included_files=tuple(included_files),
        skipped_files=tuple(skipped_files),
        truncated=truncated,
        original_bytes=original_bytes,
        included_bytes=len(filtered_diff.encode("utf-8")),
        original_lines=original_lines,
        included_lines=len(included_diff_lines),
    )


def validate_findings_against_diff(
    findings: Sequence[DefectFinding],
    parsed_diff: ParsedDiff,
) -> list[PhantomLineError]:
    """Verify every finding cites a file and line number within added/modified hunks."""
    errors: list[PhantomLineError] = []
    for idx, finding in enumerate(findings):
        valid_ranges = parsed_diff.file_line_ranges.get(finding.file_path)
        if not valid_ranges:
            errors.append(
                PhantomLineError(
                    finding_index=idx,
                    file_path=finding.file_path,
                    line_number=finding.line_number,
                    reason="file_not_in_diff",
                    valid_ranges=(),
                )
            )
            continue

        if not any(line_range.contains(finding.line_number) for line_range in valid_ranges):
            errors.append(
                PhantomLineError(
                    finding_index=idx,
                    file_path=finding.file_path,
                    line_number=finding.line_number,
                    reason="line_not_in_changed_hunks",
                    valid_ranges=valid_ranges,
                )
            )
    return errors


def format_phantom_line_errors(
    errors: Sequence[PhantomLineError],
    parsed_diff: ParsedDiff,
) -> str:
    """Format deterministic repair feedback listing invalid citations and allowed hunks."""
    lines = ["Phantom-line validation failed for the following findings:"]
    lines.extend(f"- {err.format_message()}" for err in errors)
    lines.append("")
    lines.append("Allowed files and added/modified line ranges in this diff:")
    lines.append(parsed_diff.format_valid_hunks_summary())
    return "\n".join(lines)
