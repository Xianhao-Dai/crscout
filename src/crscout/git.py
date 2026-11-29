"""Resolve a branch comparison and read its committed head snapshot."""

import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

_HUNK = re.compile(rb"-\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")
_HEAD_PATH = re.compile(rb"(?m)^\+\+\+ (.+)$")
_GITLINK = re.compile(rb"(?m)^(?:new(?: file)? mode |index [^\n]+ )160000$")
_PATH_ESCAPE = re.compile(rb"\\([0-7]{3}|.)")
_PATH_ESCAPES = {
    b"a": b"\a",
    b"b": b"\b",
    b"t": b"\t",
    b"n": b"\n",
    b"v": b"\v",
    b"f": b"\f",
    b"r": b"\r",
    b'"': b'"',
    b"\\": b"\\",
}


class GitError(ValueError):
    """A Git command or snapshot lookup could not be completed."""


def _git(
    repo: Path,
    *args: str,
    ok_codes: tuple[int, ...] = (0,),
    attr_source: str | None = None,
) -> bytes:
    env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_NO_LAZY_FETCH": "1"}
    if attr_source is not None:
        env["GIT_ATTR_SOURCE"] = attr_source
    try:
        result = subprocess.run(
            ["git", "--no-pager", "--no-replace-objects", "-C", str(repo), *args],
            capture_output=True,
            env=env,
            timeout=15,
        )
    except FileNotFoundError as exc:
        raise GitError("Git is required on PATH.") from exc
    except subprocess.TimeoutExpired as exc:
        raise GitError("Git command timed out after 15 seconds.") from exc
    if result.returncode not in ok_codes:
        detail = _text(result.stderr).strip()
        raise GitError(detail or f"Git command failed with exit code {result.returncode}.")
    return result.stdout


def _text(data: bytes) -> str:
    return data.decode("utf-8", errors="replace")


def _commit(repo: Path, rev: str) -> str:
    try:
        return _git(repo, "rev-parse", "--verify", "--end-of-options", f"{rev}^{{commit}}").decode().strip()
    except GitError as exc:
        raise GitError(f"Cannot resolve {rev!r} to a local commit. Fetch the ref or choose another.") from exc


def _unquote_path(escape: re.Match[bytes]) -> bytes:
    code = escape[1]
    return bytes([int(code, 8)]) if len(code) == 3 else _PATH_ESCAPES[code]


def _head_path(header: bytes) -> str | None:
    match = _HEAD_PATH.search(header)
    if match is None or _GITLINK.search(header):
        return None
    path = match[1].removesuffix(b"\t")
    if path.startswith(b'"'):
        path = _PATH_ESCAPE.sub(_unquote_path, path[1:-1])
    return os.fsdecode(path[2:]) if path.startswith(b"b/") else None


def _record_hunk(hunk: bytes, changed: set[int], visible: dict[int, str]) -> None:
    header, _, body = hunk.partition(b"\n")
    match = _HUNK.match(header)
    if match is None:
        raise GitError("Could not read head line numbers from the Git patch.")
    line = int(match[1])
    added = deleted = False
    for entry in body.split(b"\n"):
        kind = entry[:1]
        if kind == b"-":
            deleted = True
        elif kind in (b" ", b"+"):
            visible[line] = _text(entry[1:])
            if kind == b"+":
                changed.add(line)
                added = True
            else:
                if deleted and not added:
                    changed.add(line)
                added = deleted = False
            line += 1
    if deleted and not added and line - 1 in visible:
        changed.add(line - 1)


def _patch_lines(patch: bytes) -> tuple[dict[str, set[int]], dict[str, dict[int, str]]]:
    changed: dict[str, set[int]] = {}
    visible: dict[str, dict[int, str]] = {}
    for section in re.split(rb"(?m)^diff --git ", patch)[1:]:
        header, *hunks = section.split(b"\n@@ ")
        path = _head_path(header)
        if path is not None and hunks:
            for hunk in hunks:
                _record_hunk(hunk, changed.setdefault(path, set()), visible.setdefault(path, {}))
    return changed, visible


@dataclass
class GitSnapshot:
    repo: Path
    base: str
    head: str
    merge_base: str
    diff: str
    changed_lines: dict[str, set[int]]
    diff_lines: dict[str, dict[int, str]]
    _files: dict[str, list[str]] = field(default_factory=dict, init=False, repr=False, compare=False)

    @classmethod
    def open(cls, repo: Path, base: str, head: str) -> "GitSnapshot":
        try:
            root = _git(repo, "rev-parse", "--show-toplevel")
        except GitError:
            if _git(repo, "rev-parse", "--is-bare-repository") != b"true\n":
                raise
            root = _git(repo, "rev-parse", "--absolute-git-dir")
        repo = Path(os.fsdecode(root.removesuffix(b"\n")))
        base_sha = _commit(repo, base)
        head_sha = _commit(repo, head)
        merge_base = _git(repo, "merge-base", base_sha, head_sha, ok_codes=(0, 1)).decode().strip()
        if not merge_base:
            raise GitError("Base and head have no local merge base. Fetch more history or choose different refs.")
        patch = _git(
            repo,
            "-c", "core.quotePath=false",
            "-c", "diff.suppressBlankEmpty=false",
            "diff",
            "--patch",
            "--unified=3",
            "--find-renames",
            "--no-color",
            "--no-ext-diff",
            "--no-textconv",
            "--no-relative",
            "--src-prefix=a/",
            "--dst-prefix=b/",
            "--ignore-submodules=none",
            "--submodule=short",
            merge_base,
            head_sha,
            "--",
            attr_source=head_sha,
        )
        changed, visible = _patch_lines(patch)
        return cls(repo, base_sha, head_sha, merge_base, _text(patch), changed, visible)

    def file_lines(self, path: str) -> list[str]:
        if not isinstance(path, str) or "\0" in path or any(
            part in ("", ".", "..") for part in path.split("/")
        ):
            raise GitError("Expected an exact repository-relative file path.")
        if path not in self._files:
            try:
                data = _git(self.repo, "cat-file", "blob", f"{self.head}:{path}")
            except GitError as exc:
                raise GitError(f"Cannot read {path!r} as a file at head.") from exc
            if b"\0" in data:
                raise GitError(f"{path!r} is binary.")
            self._files[path] = _text(data.removesuffix(b"\n")).split("\n") if data else []
        return self._files[path].copy()
