"""A lexical index of local Scala declarations and references."""

from __future__ import annotations

import re
from collections import defaultdict
from pathlib import Path
from typing import Iterable, Iterator

Name = tuple[str, ...]
IDENT = r"(?:[^\W\d]|[$_])[\w$]*|\x60[^\x60\n]+\x60"
IDENTIFIER = re.compile(IDENT)
LEX = re.compile(
    r'//[^\n]*|/\*|""".*?(?:"""|\Z)|"(?:\\.|[^"\\\n])*"|'
    r"'(?:\\.|[^'\\\n])'|(?:\r?\n)[ \t]*|"
    + IDENT + r"|=>|[^\s]", re.DOTALL
)
COMMENTS = re.compile(r"/\*|\*/")
DECLARATIONS = {"class", "trait", "object", "enum", "type", "def", "val", "var", "given"}


def tokens(source: str) -> list[str]:
    result = []
    pos = 0
    while match := LEX.search(source, pos):
        tok = match[0]
        pos = match.end()
        if tok == "/*":
            level = 1
            for delim in COMMENTS.finditer(source, pos):
                level += 1 if delim[0] == "/*" else -1
                if level == 0:
                    pos = delim.end()
                    break
            else:
                pos = len(source)
            if "\n" in source[match.start():pos]:
                result.append("\n")
        elif tok.startswith("//") or tok.startswith(('"', "'")) and len(tok) > 1:
            continue
        else:
            result.append(tok.replace("\r\n", "\n") if tok.startswith("\r") else tok)
    return result


def identifier(tok: str) -> bool:
    return IDENTIFIER.fullmatch(tok) is not None


def name_at(items: list[str], start: int) -> tuple[Name, int]:
    if start >= len(items) or not identifier(items[start]):
        return (), start
    name = [items[start].strip(chr(96))]
    end = start + 1
    while end + 1 < len(items) and items[end] == "." and identifier(items[end + 1]):
        name.append(items[end + 1].strip(chr(96)))
        end += 2
    return tuple(name), end


def matching_brace(items: list[str], start: int) -> int:
    level = 1
    for i in range(start + 1, len(items)):
        if items[i] == "{":
            level += 1
        elif items[i] == "}":
            level -= 1
            if level == 0:
                return i
    return len(items)


def sections(items: list[str], package: Name = ()) -> Iterator[tuple[Name, list[str]]]:
    """Partition chained, braced and indented package clauses."""
    start = i = 0
    while i < len(items):
        if items[i] != "package":
            i += 1
            continue
        if start < i:
            yield package, items[start:i]
        package_object = items[i + 1:i + 2] == ["object"]
        name, end = name_at(items, i + 1 + int(package_object))
        if not name:
            i += 1
            start = i
            continue
        nested = package + name
        if items[end:end + 1] == ["{"]:
            close = matching_brace(items, end)
            yield from sections(items[end + 1:close], nested)
            i = close + 1
        elif items[end:end + 1] == [":"]:
            # An outdent ends the package. Keep the newline for the outer scope.
            line_start = i - 1
            while line_start >= 0 and not items[line_start].startswith("\n"):
                line_start -= 1
            indent = len(items[line_start].expandtabs()) - 1 if line_start >= 0 else 0
            close = end + 1
            while close < len(items):
                t = items[close]
                following = items[close + 1:close + 2]
                if (t.startswith("\n") and len(t.expandtabs()) - 1 <= indent
                        and following and not following[0].startswith("\n")):
                    break
                close += 1
            yield from sections(items[end + 1:close], nested)
            i = close
        else:
            package = nested
            i = end
        start = i
    if start < len(items):
        yield package, items[start:]


def declarations(items: list[str]) -> Iterator[str]:
    level = 0
    indent = 0
    base = None
    for i, tok in enumerate(items):
        if tok.startswith("\n"):
            indent = len(tok.expandtabs()) - 1
        elif tok in ("{", "(", "["):
            level += 1
        elif tok in ("}", ")", "]"):
            level = max(0, level - 1)
        elif level == 0 and tok != ";":
            base = indent if base is None else min(base, indent)
            if tok in DECLARATIONS and indent == base and i + 1 < len(items):
                symbol = items[i + 1]
                if identifier(symbol) and (tok != "given" or items[i + 2:i + 3] in ([":"], ["["])):
                    yield symbol.strip(chr(96))


def split_imports(items: list[str]) -> Iterator[list[str]]:
    start = level = 0
    for i, tok in enumerate(items):
        if tok == "{":
            level += 1
        elif tok == "}":
            level -= 1
        elif tok == "," and level == 0:
            yield items[start:i]
            start = i + 1
    if items[start:]:
        yield items[start:]


def imports_and_code(items: list[str]) -> tuple[list[list[str]], list[str]]:
    imports, code = [], []
    i = 0
    while i < len(items):
        if items[i] not in ("import", "export"):
            code.append(items[i])
            i += 1
            continue
        i += 1
        clause: list[str] = []
        level = 0
        while i < len(items):
            tok = items[i]
            if level == 0 and (tok in (";", "}") or tok.startswith("\n") and clause[-1:] not in ([","], ["."])):
                break
            if not tok.startswith("\n"):
                clause.append(tok)
            level += (tok == "{") - (tok == "}")
            i += 1
        imports.extend(split_imports(clause))
    return imports, code


class ScalaIndex:
    def __init__(self, sources: Iterable[Path]):
        self.owners: dict[Name, list[Path]] = defaultdict(list)
        self.cache: dict[Path, tuple[Path, ...]] = {}
        self.skipped: list[Path] = []
        for path in sources:
            try:
                source = path.read_text(encoding="utf-8-sig")
            except (OSError, UnicodeError):
                self.skipped.append(path)
                continue
            for package, body in sections(tokens(source)):
                for symbol in set(declarations(body)):
                    self.owners[package + (symbol,)].append(path)

    def dependencies(self, path: Path) -> tuple[Path, ...]:
        if path not in self.cache:
            found: set[Path] = set()
            source = path.read_text(encoding="utf-8-sig")
            for package, body in sections(tokens(source)):
                self.collect(package, body, found)
            found.discard(path)
            self.cache[path] = tuple(sorted(found))
        return self.cache[path]

    def collect(self, package: Name, body: list[str], found: set[Path]) -> None:
        imports, code = imports_and_code(body)
        prefixes = [package[:i] for i in range(len(package), -1, -1)]
        aliases: dict[str, Name] = {}
        stars: list[tuple[Name, set[str]]] = []

        def resolve(name: Name) -> None:
            if not name:
                return
            if name[0] == "_root_":
                name = name[1:]
                if not name:
                    return
                roots = [()]
            else:
                roots = prefixes
            for root in roots:
                for size in range(len(name), 0, -1):
                    key = root + name[:size]
                    if owners := self.owners.get(key):
                        found.update(owners)
                        return

        for clause in imports:
            prefix, end = name_at(clause, 0)
            if not prefix:
                continue
            if prefix[0] in aliases:
                prefix = aliases[prefix[0]] + prefix[1:]
            if clause[end:end + 2] == [".", "{"]:
                selectors = list(split_imports(clause[end + 2:-1]))
                hidden = {s[0].strip(chr(96)) for s in selectors if len(s) >= 3}
                for selector in selectors:
                    if not selector:
                        continue
                    member = selector[0].strip(chr(96))
                    if member in ("*", "_"):
                        stars.append((prefix, hidden))
                        resolve(prefix)
                    else:
                        fullname = prefix + (member,)
                        if selector[-1] != "_":
                            resolve(fullname)
                            aliases[selector[-1].strip(chr(96))] = fullname
            elif prefix[-1] == "_" or clause[end:] == [".", "*"]:
                owner = prefix[:-1] if prefix[-1] == "_" else prefix
                stars.append((owner, set()))
                resolve(owner)
            else:
                resolve(prefix)
                alias = clause[end + 1] if clause[end:end + 1] == ["as"] and end + 1 < len(clause) else prefix[-1]
                aliases[alias.strip(chr(96))] = prefix

        i = 0
        while i < len(code):
            name, end = name_at(code, i)
            if not name:
                i += 1
                continue
            if name[0] in aliases:
                resolve(aliases[name[0]] + name[1:])
            else:
                resolve(name)
                for prefix, hidden in stars:
                    if name[0] not in hidden:
                        resolve(prefix + name)
            i = end
