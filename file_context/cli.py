from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .project import Project, local_file, selection_root


def main() -> int:
    parser = argparse.ArgumentParser(prog="file-context", description="Собрать контекст файлов Scala-проекта для чата.")
    parser.add_argument("files", metavar="FILE", nargs="*", help="исходные файлы")
    parser.add_argument("--root", metavar="DIR", type=Path, help="корень проекта для поиска и относительных путей")
    parser.add_argument("-d", "--depth", type=int, default=1, help="число переходов по зависимостям (по умолчанию 1)")
    export = parser.add_mutually_exclusive_group()
    export.add_argument("--stdout", action="store_true", help="напечатать Markdown без интерфейса")
    export.add_argument("-o", "--output", type=Path, metavar="FILE", help="записать Markdown в новый файл")
    args = parser.parse_args()
    if args.depth < 0:
        parser.error("--depth должен быть ≥ 0")
    batch = args.stdout or args.output or not sys.stdout.isatty() or not sys.stdin.isatty()
    if batch and not args.files:
        parser.error("укажите хотя бы один FILE для экспорта без интерфейса")
    try:
        folder = (args.root or Path.cwd()).expanduser().resolve()
        files = [local_file(s, folder) for s in args.files]
        project = Project(folder if args.root else selection_root(files, folder))
        for path in files:
            project.check_file(path)
        if batch:
            contents = project.markdown(project.context(files, args.depth))
            if args.output:
                with args.output.expanduser().open("x", encoding="utf-8") as stream:
                    stream.write(contents)
            else:
                if sys.platform == "win32" and not sys.stdout.isatty():
                    sys.stdout.reconfigure(encoding="utf-8")
                sys.stdout.write(contents)
        else:
            try:
                import curses
            except ImportError as exc:
                raise ValueError("Для интерфейса нужен curses. На Windows установите пакет через py -m pip install .") from exc
            from .tui import run
            try:
                run(project, files, args.depth, fixed_root=bool(args.root))
            except curses.error as exc:
                raise ValueError(f"Ошибка терминала: {exc}. Доступен режим --stdout.") from exc
    except BrokenPipeError:
        return 0
    except (ValueError, OSError) as exc:
        print(f"file-context: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0
