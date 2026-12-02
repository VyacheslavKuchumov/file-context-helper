from __future__ import annotations

import os
import re
import shlex
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import url2pathname

from .scala import ScalaIndex

IGNORE_DIRS = {"target", "node_modules", "__pycache__", "build", "dist", "out", "venv"}
MARKERS = ("build.sbt", "build.sc", "build.mill", ".git")
LANGUAGES = {".sbt": "scala", ".py": "python", ".sh": "bash", ".md": "markdown",
             ".yml": "yaml", ".js": "javascript", ".ts": "typescript", ".rs": "rust"}


def project_root(start: Path, fallback: Path) -> Path:
    for folder in (start, *start.parents):
        if any((folder / marker).exists() for marker in MARKERS):
            return folder
    return fallback


def selection_root(files: list[Path], folder: Path) -> Path:
    start = Path(os.path.commonpath([p.parent for p in files])) if files else folder
    if files and start == start.parent:
        raise ValueError("У файлов нет общего каталога проекта. Укажите --root DIR.")
    fallback = start
    if start.is_relative_to(folder) and folder not in (Path.home(), Path(folder.anchor)):
        fallback = folder
    return project_root(start, fallback)


def visible(path: Path) -> bool:
    return not path.name.startswith(".") and not path.is_symlink()


def scala_sources(root: Path):
    for directory, dirs, names in os.walk(root):
        dirs[:] = [d for d in dirs if not d.startswith(".") and d not in IGNORE_DIRS]
        for name in names:
            if name.endswith(".scala") and not name.startswith("."):
                path = Path(directory, name)
                if not path.is_symlink() and path.is_file():
                    yield path


def local_file(raw: str, folder: Path) -> Path:
    if raw.startswith("file://"):
        uri = urlsplit(raw)
        if uri.netloc not in ("", "localhost"):
            raise ValueError(f"Ожидался локальный файл: {raw}")
        raw = url2pathname(uri.path)
    return (folder / Path(raw).expanduser()).resolve()


def dropped_files(raw: str, folder: Path) -> list[Path]:
    raw = raw.strip()
    if not raw:
        raise ValueError("Укажите путь к файлу")
    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    # File managers use URI lists and sometimes prefix them with "copy" or "cut".
    if any(line.startswith("file://") for line in lines):
        if lines[0] in ("copy", "cut"):
            lines = lines[1:]
        lines = [line for line in lines if not line.startswith("#")]
    paths = []
    for line in lines:
        single = local_file(line, folder)
        if single.is_file():
            paths.append(single)
        else:
            lexer = shlex.shlex(line, posix=True)
            lexer.whitespace_split = True
            lexer.commenters = ""
            if os.name == "nt":
                lexer.escape = ""
            paths.extend(local_file(part, folder) for part in lexer)
    if not paths:
        raise ValueError("Укажите путь к файлу")
    return list(dict.fromkeys(paths))


@dataclass(frozen=True)
class Entry:
    path: Path
    depth: int
    parent: Path | None


@dataclass(frozen=True)
class Snapshot:
    entries: list[Entry]
    markdown: str
    byte_count: int
    reached: int

    @property
    def estimated_tokens(self) -> int:
        return (self.byte_count + 3) // 4


class Project:
    def __init__(self, root: Path):
        self.root = root.resolve()
        if not self.root.is_dir():
            raise ValueError(f"Каталог проекта не найден: {root}")
        self.index: ScalaIndex | None = None
        self.blocks: dict[Path, str] = {}

    def check_file(self, path: Path) -> None:
        if not path.is_relative_to(self.root):
            raise ValueError(f"Файл за пределами проекта {self.root}: {path}")
        if not path.is_file():
            raise ValueError(f"Файл не найден: {path}")
        with path.open("rb") as stream:
            if b"\0" in stream.read(8192):
                raise ValueError(f"Двоичный файл: {path.name}")

    def context(self, paths: list[Path], depth: int) -> list[Entry]:
        if depth < 0:
            raise ValueError("Глубина должна быть ≥ 0")
        seen = set(paths)
        queue = deque(Entry(p, 0, None) for p in dict.fromkeys(paths))
        result = []
        while queue:
            entry = queue.popleft()
            result.append(entry)
            if entry.depth >= depth or entry.path.suffix != ".scala":
                continue
            if self.index is None:
                self.index = ScalaIndex(scala_sources(self.root))
            for dep in self.index.dependencies(entry.path):
                if dep not in seen:
                    seen.add(dep)
                    queue.append(Entry(dep, entry.depth + 1, entry.path))
        return result

    def markdown(self, entries: list[Entry]) -> str:
        # Retain only the current selection so a long browsing session stays bounded.
        self.blocks = {e.path: self.blocks[e.path] if e.path in self.blocks else self.block(e.path)
                       for e in entries}
        return "\n".join(self.blocks.values())

    def block(self, path: Path) -> str:
        self.check_file(path.resolve())
        try:
            content = path.read_text(encoding="utf-8-sig")
        except UnicodeDecodeError as exc:
            raise ValueError(f"Требуется текст в UTF-8: {path.name}") from exc
        runs = re.finditer(r"\x60{3,}", content)
        width = max((m.end() - m.start() for m in runs), default=2) + 1
        fence = chr(96) * width
        suffix = path.suffix.lower()
        lang = LANGUAGES.get(suffix, suffix[1:] if suffix[1:].isalnum() else "")
        name = path.relative_to(self.root).as_posix()
        newline = "" if content.endswith("\n") else "\n"
        return f"## {name}\n\n{fence}{lang}\n{content}{newline}{fence}\n"

    def snapshot(self, paths: list[Path], depth: int) -> Snapshot:
        entries = self.context(paths, depth)
        markdown = self.markdown(entries)
        return Snapshot(entries, markdown, len(markdown.encode("utf-8")),
                        max((e.depth for e in entries), default=0))
