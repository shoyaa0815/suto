"""Bounded forms of the workspace read tools used by SuCode."""

import errno
import os
import re
import stat
from collections import deque
from contextlib import contextmanager
from functools import wraps
from pathlib import Path

from workflows.errors import ErrorCode, tag_error
from workflows.runtime.code_question import allowed_component
from workflows.runtime.context import ExecutionContext
from workflows.storage.redaction import redact_text

from .paths import workspace_boundary

MAX_ENTRIES = 200
MAX_SCANNED = 6000
MAX_FILES = 1000
MAX_MATCHES = 50
MAX_FILE_BYTES = 256_000
MAX_SEARCH_BYTES = 12_000_000
MAX_LINES = 200
MAX_OUTPUT = 7_000
PRIVATE_KEY = re.compile(rb"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")


class UnreadableText(ValueError):
    """The file cannot be returned as a bounded text observation."""


def checked_relative(path: str) -> Path:
    relative = Path(path)
    if (relative.is_absolute() or len(path) > 4096 or "\x00" in path
            or any(not allowed_component(part) for part in relative.parts)):
        raise tag_error(PermissionError("path is outside the readable project scope"),
                        ErrorCode.SANDBOX_VIOLATION)
    return relative


@contextmanager
def open_path(context: ExecutionContext, relative: Path, *, directory: bool = False):
    path = context.workspace / relative
    root_depth = len(context.workspace.parts) - 1
    # Open from the filesystem root to reject replacement of any ancestor
    # with a symlink between permission validation and IO.
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(path.anchor, directory_flags)
    try:
        parts = path.parts[1:]
        for index, part in enumerate(parts):
            flags = directory_flags if directory or index < len(parts) - 1 else (
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            )
            try:
                next_fd = os.open(part, flags, dir_fd=fd)
            except OSError as error:
                if error.errno in {errno.ELOOP, errno.ENOTDIR}:
                    raise tag_error(PermissionError("symlinks and non-directory ancestors are unavailable"),
                                    ErrorCode.SANDBOX_VIOLATION) from None
                raise
            os.close(fd)
            fd = next_fd
            if context.workspace_identity is not None and index + 1 == root_depth:
                metadata = os.fstat(fd)
                if (metadata.st_dev, metadata.st_ino) != context.workspace_identity:
                    raise tag_error(PermissionError("the selected project folder has changed"),
                                    ErrorCode.SANDBOX_VIOLATION)
        yield fd
    finally:
        os.close(fd)


def text_lines(fd: int) -> tuple[list[str], int]:
    size = os.fstat(fd).st_size
    if size > MAX_FILE_BYTES:
        raise UnreadableText("File exceeds the SuCode read limit.")
    with os.fdopen(os.dup(fd), "rb") as stream:
        data = stream.read(MAX_FILE_BYTES + 1)
    if len(data) > MAX_FILE_BYTES or b"\0" in data or PRIVATE_KEY.search(data):
        raise UnreadableText("File is oversized, binary or contains a private key.")
    return redact_text(data.decode("utf-8")).splitlines(), len(data)


def walk_project(context: ExecutionContext, start: Path, *, recursive: bool):
    directories = deque([start])
    scanned = 0
    while directories:
        folder = directories.popleft()
        try:
            with open_path(context, folder, directory=True) as fd, os.scandir(fd) as entries:
                for entry in entries:
                    if scanned == MAX_SCANNED:
                        yield None
                        return
                    scanned += 1
                    if not allowed_component(entry.name):
                        continue
                    relative = folder / entry.name
                    if entry.is_dir(follow_symlinks=False):
                        yield relative, True
                        if recursive:
                            directories.append(relative)
                    elif entry.is_file(follow_symlinks=False):
                        yield relative, False
        except OSError:
            if folder == start:
                raise


def code_read_boundary(handler):
    @wraps(handler)
    def wrapped(*args, **kwargs):
        try:
            return handler(*args, **kwargs)
        except FileNotFoundError:
            return "The requested project path does not exist."
        except UnicodeDecodeError:
            return "The requested file is not UTF-8 text."

    return workspace_boundary(wrapped)


def build_code_read_tools(context: ExecutionContext) -> dict[str, object]:
    evidence = context.code_evidence
    assert evidence is not None

    def list_workspace_files(path: str = ".", recursive: bool = False) -> str:
        context.require_tool("list_workspace_files")
        relative = checked_relative(path)
        with open_path(context, relative) as fd:
            if stat.S_ISREG(os.fstat(fd).st_mode):
                return relative.as_posix()
        labels = []
        for entry in walk_project(context, relative, recursive=recursive):
            if entry is None or len(labels) == MAX_ENTRIES:
                return "\n".join(sorted(labels)) + "\n[results truncated]"
            candidate, directory = entry
            labels.append(candidate.as_posix() + ("/" if directory else ""))
        return "\n".join(sorted(labels)) or "No readable project entries."

    def read_workspace_file(path: str, start_line: int, end_line: int) -> str:
        context.require_tool("read_workspace_file")
        if (type(start_line) is not int or type(end_line) is not int
                or start_line < 1 or end_line < start_line):
            return "Use positive, inclusive line numbers in ascending order."
        relative = checked_relative(path)
        try:
            with open_path(context, relative) as fd:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    return "Choose a regular text file."
                lines, _ = text_lines(fd)
        except UnreadableText as error:
            return str(error)
        if start_line > len(lines):
            return f"No lines in the requested range. File has {len(lines)} lines."
        label = relative.as_posix()
        output = [f"[workspace file: {label}]"]
        remaining = MAX_OUTPUT - len(output[0])
        last_line = min(end_line, start_line + MAX_LINES - 1, len(lines))
        for number in range(start_line, last_line + 1):
            text = f"{number}: {lines[number - 1]}"
            if len(text) + 1 > remaining:
                if remaining >= len(str(number)) + 8:
                    output.append(text[:remaining - 4] + "…")
                    evidence[label, number] = True
                output.append("[results truncated]")
                break
            output.append(text)
            evidence[label, number] = True
            remaining -= len(text) + 1
        else:
            if last_line < min(end_line, len(lines)):
                output.append("[results truncated]")
        return "\n".join(output)

    def search_workspace(query: str, path: str = ".") -> str:
        context.require_tool("search_workspace")
        if not 0 < len(query.strip()) <= 256 or "\n" in query or "\r" in query:
            return "Use a single-line search query of 1 to 256 characters."
        needle = query.strip().casefold()
        relative = checked_relative(path)
        with open_path(context, relative) as fd:
            directory = stat.S_ISDIR(os.fstat(fd).st_mode)
        entries = walk_project(context, relative, recursive=True) if directory else [(relative, False)]
        matches = []
        files_checked = bytes_checked = 0
        for entry in entries:
            if entry is None or files_checked == MAX_FILES or bytes_checked >= MAX_SEARCH_BYTES:
                return "\n".join(matches + ["[search limit reached]"])
            candidate, is_directory = entry
            if is_directory:
                continue
            files_checked += 1
            try:
                with open_path(context, candidate) as fd:
                    if not stat.S_ISREG(os.fstat(fd).st_mode):
                        continue
                    lines, size = text_lines(fd)
            except (OSError, ValueError):
                continue
            bytes_checked += size
            label = candidate.as_posix()
            for number, line in enumerate(lines, start=1):
                offset = line.casefold().find(needle)
                if offset < 0:
                    continue
                snippet = line[max(0, offset - 40):offset + len(needle) + 80].strip()
                matches.append(f"{label}:{number}: {snippet}")
                evidence.setdefault((label, number), False)
                if len(matches) == MAX_MATCHES:
                    return "\n".join(matches + ["[results truncated]"])
        return "\n".join(matches) or "No matches found in readable project files."

    return {
        "list_workspace_files": code_read_boundary(list_workspace_files),
        "read_workspace_file": code_read_boundary(read_workspace_file),
        "search_workspace": code_read_boundary(search_workspace),
    }
