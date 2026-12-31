"""Path completion for the Linux server's line-editing terminal."""

from __future__ import annotations

import posixpath
import re
import shlex
from dataclasses import dataclass


_WORD = re.compile(r"""(?:\\[^\r\n]|"[^"\r\n]*"?|'[^'\r\n]*'?|[^\s\\'";&|<>()])+""")
_PROMPT = re.compile(r"[^\s@:]+@[^\s:]+:(?P<path>(?:/|~)[^\r\n]*)[\$#][ \t]*")


def prompt_directory(output: str) -> str | None:
    """Read the path from a conventional user@host:path shell prompt."""
    last_line = re.split(r"[\r\n]", output)[-1]
    match = _PROMPT.fullmatch(last_line)
    if match:
        return match["path"]
    return None


@dataclass(frozen=True)
class PathCompletion:
    start: int
    directory: str
    typed_directory: str
    prefix: str
    directories_only: bool

    @classmethod
    def from_input(
        cls, line: str, cursor: int, working_directory: str | None, home: str | None
    ) -> PathCompletion | None:
        if cursor < len(line) and not line[cursor].isspace():
            return None
        before_cursor = line[:cursor]
        words = list(_WORD.finditer(before_cursor))
        if not words:
            return None
        word = words[-1]
        start = cursor
        path = ""
        if word.end() == cursor:
            start = word.start()
            token = word.group()
            if token.startswith("-") or any(char in token for char in "$`*?["):
                return None
            try:
                path, = shlex.split(token)
            except ValueError:
                if token[0] not in "\"'" or token.count(token[0]) != 1:
                    return None
                path = token[1:]
        elif not before_cursor[-1:].isspace():
            return None
        if not before_cursor[:start].strip():
            return None

        typed_directory, _, prefix = path.rpartition("/")
        typed_directory = typed_directory + "/" if "/" in path else ""
        directory = typed_directory or "."
        if directory.startswith("~/"):
            if home is None:
                return None
            directory = posixpath.join(home, directory[2:])
        elif not directory.startswith("/"):
            if working_directory and (working_directory == "~" or working_directory.startswith("~/")):
                if home is None:
                    return None
                working_directory = posixpath.join(home, working_directory[2:])
            if not working_directory or not working_directory.startswith("/"):
                return None
            directory = posixpath.join(working_directory, directory)
        return cls(start, directory, typed_directory, prefix, before_cursor.split()[0] == "cd")

    def listing_command(self) -> str:
        return (
            f"find -H {shlex.quote(self.directory)} -mindepth 1 -maxdepth 1 "
            r"-printf '%f\0%Y\0'"
        )

    def candidates(self, output: str) -> list[str]:
        entries = output.split("\0")
        return sorted(
            name + ("/" if kind == "d" else "")
            for name, kind in zip(entries[::2], entries[1::2])
            if name.isprintable()
            and name.startswith(self.prefix)
            and (not name.startswith(".") or self.prefix.startswith("."))
            and (not self.directories_only or kind == "d")
        )

    def quote_candidate(self, candidate: str) -> str:
        path = self.typed_directory + candidate
        if path.startswith("~/"):
            return "~/" + shlex.quote(path[2:])
        return shlex.quote(path)
