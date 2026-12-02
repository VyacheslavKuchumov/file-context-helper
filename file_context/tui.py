from __future__ import annotations

import curses
import os
import shutil
import subprocess
import sys
import time
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path

from .project import IGNORE_DIRS, Project, Snapshot, dropped_files, selection_root, visible


def windows_clipboard(script: str, contents: str = "") -> str:
    command = [
        "powershell.exe", "-NoProfile", "-NonInteractive", "-STA", "-Command",
        "$ErrorActionPreference = 'Stop'; "
        "[Console]::InputEncoding = [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false); "
        + script,
    ]
    try:
        result = subprocess.run(command, input=contents.encode("utf-8"), capture_output=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError("Буфер обмена Windows недоступен.") from exc
    if result.returncode:
        raise ValueError("Не удалось обратиться к буферу обмена Windows.")
    return result.stdout.decode("utf-8")


def clipboard(contents: str) -> None:
    if sys.platform == "win32":
        windows_clipboard("Set-Clipboard -Value ([Console]::In.ReadToEnd())", contents)
        return
    options = [
        (sys.platform == "darwin", ["pbcopy"]),
        (os.getenv("WAYLAND_DISPLAY"), ["wl-copy"]),
        (os.getenv("DISPLAY"), ["xclip", "-selection", "clipboard"]),
        (os.getenv("DISPLAY"), ["xsel", "--clipboard", "--input"]),
    ]
    for available, command in options:
        if available and shutil.which(command[0]):
            try:
                result = subprocess.run(command, input=contents.encode(), stdout=subprocess.DEVNULL,
                                        stderr=subprocess.DEVNULL, timeout=5)
                if result.returncode == 0:
                    return
            except subprocess.TimeoutExpired:
                continue
    raise ValueError("Буфер обмена недоступен. F6 сохраняет Markdown в файл.")


def clipboard_paths() -> str:
    if sys.platform == "win32":
        return windows_clipboard(
            "$files = Get-Clipboard -Format FileDropList; "
            "if ($files) { $files | ForEach-Object { [Console]::WriteLine($_.FullName) } } "
            "else { [Console]::Write((Get-Clipboard -Raw)) }"
        )
    commands = []
    formats = ["text/uri-list", "x-special/gnome-copied-files", "text/plain;charset=utf-8", "text/plain"]
    if os.getenv("WAYLAND_DISPLAY"):
        commands.extend(["wl-paste", "--type", fmt] for fmt in formats)
    if os.getenv("DISPLAY"):
        commands.extend(["xclip", "-selection", "clipboard", "-o", "-t", fmt] for fmt in [*formats, "UTF8_STRING"])
        commands.append(["xsel", "--clipboard", "--output"])
    if sys.platform == "darwin":
        commands.append(["pbpaste"])
    for command in commands:
        if shutil.which(command[0]):
            try:
                result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=1)
            except subprocess.TimeoutExpired:
                continue
            if result.returncode == 0 and result.stdout.strip():
                return result.stdout.decode("utf-8-sig")
    raise ValueError("В буфере нет списка файлов. Вставьте пути через терминал.")


def paint_term():
    if curses.has_colors():
        curses.start_color()
        try:
            curses.use_default_colors()
            background = -1
        except curses.error:
            background = curses.COLOR_BLACK
        for n, fg in enumerate((curses.COLOR_CYAN, curses.COLOR_GREEN, curses.COLOR_YELLOW), 1):
            curses.init_pair(n, fg, background)


def shorten(value: str, width: int) -> str:
    if len(value) <= width:
        return value
    return "…" + value[-max(0, width - 1):] if width > 1 else "…"


class Screen:
    def __init__(self, win, project, files, depth, fixed_root, worker):
        self.win = win
        self.project: Project = project
        self.fixed_root = fixed_root
        self.seeds = dict.fromkeys(files)
        self.depth = depth
        self.folder = project.root
        self.worker = worker
        self.job: Future | None = None
        self.snapshot: Snapshot | None = None
        self.rows: list[Path] = []
        self.focus = 0
        self.cursor = [0, 0]
        self.offset = [0, 0]
        self.areas = []
        self.buttons = []
        self.mode = "drop"
        self.buffer = ""
        self.last_input = 0.
        self.status = ""
        self.preview_key = None
        self.preview = []
        self.dirty = True
        self.running = True
        self.load_folder()
        self.rebuild()

    @property
    def entries(self):
        return self.snapshot.entries if self.snapshot else []

    def load_folder(self):
        children = [p for p in self.folder.iterdir() if visible(p)
                    and (p.is_file() or p.is_dir() and p.name not in IGNORE_DIRS)]
        children.sort(key=lambda p: (not p.is_dir(), p.name.casefold(), p.name))
        self.rows = ([self.folder.parent] if self.folder != self.project.root else []) + children
        self.cursor[0] = self.offset[0] = 0

    def rebuild(self):
        if self.job:
            self.job.cancel()
        self.snapshot = None
        self.cursor[1] = self.offset[1] = 0
        self.job = self.worker.submit(self.project.snapshot, list(self.seeds), self.depth) if self.seeds else None
        self.dirty = True

    def tick(self):
        if self.job and self.job.done():
            job, self.job = self.job, None
            try:
                self.snapshot = job.result()
                if self.project.index and self.project.index.skipped:
                    self.status = f"Пропущено нечитаемых Scala-файлов: {len(self.project.index.skipped)}"
            except (OSError, ValueError) as exc:
                self.status = str(exc)
            self.dirty = True
        if self.last_input and time.monotonic() - self.last_input >= .25:
            self.last_input = 0.
            if self.mode == "drop" and self.buffer.strip():
                try:
                    paths = dropped_files(self.buffer, self.folder)
                    if paths and all(p.is_file() for p in paths):
                        self.add(paths)
                except (ValueError, OSError):
                    pass

    def add(self, paths):
        project = self.project
        if not self.fixed_root and not self.seeds:
            root = selection_root(paths, project.root)
            if root != project.root:
                project = Project(root)
        for path in paths:
            project.check_file(path)
        if project is not self.project:
            self.project, self.folder = project, project.root
            self.load_folder()
        self.seeds.update(dict.fromkeys(paths))
        self.buffer = ""
        self.status = f"Добавлено: {', '.join(p.name for p in paths)}"
        self.rebuild()

    def activate(self):
        if self.focus == 1 or not self.rows:
            return
        path = self.rows[self.cursor[0]]
        if path.is_dir():
            old = self.folder
            try:
                self.folder = path
                self.load_folder()
            except OSError:
                self.folder = old
                raise
            if old in self.rows:
                self.cursor[0] = self.rows.index(old)
        elif path in self.seeds:
            del self.seeds[path]
            self.status = f"Убран: {path.name}"
            self.rebuild()
        else:
            self.add([path])

    def move(self, amount):
        count = len(self.entries) if self.focus else len(self.rows)
        self.cursor[self.focus] = max(0, min(count - 1, self.cursor[self.focus] + amount))

    def action(self, action):
        if action in ("-", "+"):
            depth = max(0, self.depth + (1 if action == "+" else -1))
            if depth != self.depth:
                self.depth = depth
                self.rebuild()
        elif action == "paste":
            self.add(dropped_files(clipboard_paths(), self.folder))
        elif action == "quit":
            self.running = False
        elif action == "refresh":
            self.project = Project(self.project.root)
            self.load_folder()
            self.preview_key = None
            self.status = "Индекс обновлён"
            self.rebuild()
        elif action in ("copy", "save"):
            if not self.entries:
                self.status = "Дождитесь индекса" if self.job else "Выберите файл"
            elif action == "copy":
                clipboard(self.snapshot.markdown)
                self.status = f"Скопировано файлов: {len(self.entries)}"
            else:
                self.mode, self.buffer = "save", ""
                self.status = "Enter — сохранить, Esc — отменить"

    def submit(self):
        self.last_input = 0.
        if self.mode == "save":
            target = self.project.root / Path(self.buffer.strip() or "context.md").expanduser()
            with target.open("x", encoding="utf-8") as stream:
                stream.write(self.snapshot.markdown)
            self.status = f"Сохранено: {target}"
            self.mode, self.buffer = "drop", ""
        elif self.buffer.strip():
            self.add(dropped_files(self.buffer, self.folder))

    def label(self, y, x, text, width, style=0):
        h, w = self.win.getmaxyx()
        if 0 <= y < h and 0 <= x < w and width > 0:
            try:
                clean = "".join(c if c.isprintable() else " " for c in text)
                self.win.addnstr(y, x, clean, min(width, w - x), style)
            except curses.error:
                pass

    def box(self, x, y, w, h, title, active):
        color = curses.color_pair(1) if active else curses.A_DIM
        self.label(y, x, "╭" + "─" * (w - 2) + "╮", w, color)
        self.label(y, x + 2, f" {title} ", w - 4, color | curses.A_BOLD)
        for row in range(y + 1, y + h - 1):
            self.label(row, x, "│", 1, color)
            self.label(row, x + w - 1, "│", 1, color)
        self.label(y + h - 1, x, "╰" + "─" * (w - 2) + "╯", w, color)

    def pane(self, pane, x, y, w, h):
        browser = pane == 0
        title = "Файлы" if browser else f"Контекст · {len(self.entries)}"
        self.box(x, y, w, h, title, self.focus == pane)
        start = y + 1
        current = self.cursor[pane]
        if browser:
            rel = self.folder.relative_to(self.project.root)
            self.label(start, x + 2, shorten(str(rel) + "/", w - 4), w - 4, curses.color_pair(1))
            start += 1
        count = len(self.rows) if browser else len(self.entries)
        limit = y + h - 1
        if not browser and count and h >= 10:
            limit -= min(7, h // 3)
            entry = self.entries[current]
            reason = "Выбран вручную" if not entry.parent else f"← {entry.parent.relative_to(self.project.root)}"
            self.label(limit, x + 1, "─" * (w - 2), w - 2, curses.A_DIM)
            self.label(limit + 1, x + 2, shorten(reason, w - 4), w - 4, curses.color_pair(2))
            if self.preview_key != entry.path:
                try:
                    with entry.path.open(encoding="utf-8-sig", errors="replace") as stream:
                        self.preview = stream.read(4096).expandtabs(2).splitlines()
                except OSError as exc:
                    self.preview = [str(exc)]
                self.preview_key = entry.path
            for j, line in enumerate(self.preview[:y + h - limit - 3]):
                self.label(limit + 2 + j, x + 2, line, w - 4, curses.A_DIM)
        size = limit - start
        offset = self.offset[pane] = max(0, min(current, max(self.offset[pane], current - size + 1)))
        self.areas.append((pane, x, w, start, limit, offset))
        if not count:
            hint = "Пусто" if browser else ("Индексирую…" if self.job else "Выберите или перетащите файл")
            self.label(start, x + 2, hint, w - 4, curses.A_DIM)
        for i in range(offset, min(offset + size, count)):
            attr = 0
            if browser:
                path = self.rows[i]
                if path == self.folder.parent or path.is_dir():
                    label = "  ../" if path == self.folder.parent else "  " + path.name + "/"
                    attr = curses.color_pair(1)
                else:
                    label = ("● " if path in self.seeds else "  ") + path.name
                    attr = curses.color_pair(2) if path in self.seeds else 0
            else:
                entry = self.entries[i]
                marker = "● " if entry.depth == 0 else f"{entry.depth} "
                label = marker + shorten(str(entry.path.relative_to(self.project.root)), w - 4 - len(marker))
                attr = curses.color_pair(2) if entry.depth == 0 else 0
            if current == i and self.focus == pane:
                attr |= curses.A_REVERSE
            self.label(start + i - offset, x + 2, label.ljust(w - 4), w - 4, attr)

    def metrics(self, width):
        selected = len(self.seeds)
        if self.job:
            return f"Собираю контекст…   Выбрано {selected}   Лимит глубины {self.depth}"
        snap = self.snapshot
        if not snap and selected:
            return f"Контекст недоступен   Выбрано {selected}"
        reached = snap.reached if snap else 0
        tokens = snap.estimated_tokens if snap else 0
        deps = len(self.entries) - selected
        if width < 72:
            return f"≈{tokens} ток. · {selected}+{deps} ф. · глуб. {reached}/{self.depth}"
        size = snap.byte_count if snap else 0
        return (f"≈{tokens:,} токенов   Выбрано {selected} + {deps} завис.   "
                f"Глубина {reached}/{self.depth}   {size:,} Б").replace(",", " ")

    def draw(self):
        self.win.erase()
        h, w = self.win.getmaxyx()
        self.areas, self.buttons = [], []
        if h < 12 or w < 40:
            self.label(0, 0, "Увеличьте терминал до 40×12 · Esc выход", w)
        else:
            self.label(0, 1, "file-context", 12, curses.A_BOLD | curses.color_pair(1))
            self.label(0, 15, shorten(str(self.project.root), w - 16), w - 16, curses.A_DIM)
            x = 1
            for action, label in [("-", "[-]"), (None, f" Глубина {self.depth} "), ("+", "[+]"),
                                  ("paste", " F4 Вставка "), ("copy", " F5 Копия "),
                                  ("save", " F6 Файл "), ("quit", " F10 Выход ")]:
                self.label(2, x, label, w - x, curses.A_REVERSE if action else curses.A_BOLD)
                if action:
                    self.buttons.append((x, x + len(label), action))
                x += len(label) + int(action in ("+", "paste", "copy", "save"))
            if w >= 72:
                left = max(28, w * 2 // 5)
                self.pane(0, 0, 4, left, h - 8)
                self.pane(1, left, 4, w - left, h - 8)
            else:
                self.pane(self.focus, 0, 4, w, h - 8)
            self.label(h - 4, 1, self.metrics(w), w - 2, curses.color_pair(2) | curses.A_BOLD)
            label = "Сохранить › " if self.mode == "save" else "Путь › "
            hint = "context.md" if self.mode == "save" else "перетащите файлы сюда"
            self.label(h - 3, 1, label, len(label), curses.color_pair(1) | curses.A_BOLD)
            self.label(h - 3, 1 + len(label), shorten(self.buffer or hint, w - len(label) - 2),
                       w - len(label) - 2, curses.A_NORMAL if self.buffer else curses.A_DIM)
            self.label(h - 2, 1, self.status, w - 2, curses.color_pair(3))
            self.label(h - 1, 1, "Tab панель · Enter выбор · +/− глубина · F2 обновить · Esc выход", w - 2, curses.A_DIM)
        self.win.refresh()
        self.dirty = False

    def mouse(self):
        try:
            _, x, y, _, state = curses.getmouse()
        except curses.error:
            return
        if self.mode == "save":
            return
        click = state & (curses.BUTTON1_PRESSED | curses.BUTTON1_CLICKED)
        if click and y == 2:
            for start, end, action in self.buttons:
                if start <= x < end:
                    self.action(action)
                    return
        for pane, left, width, start, end, offset in self.areas:
            if left <= x < left + width and start <= y < end:
                self.focus = pane
                if state & curses.BUTTON4_PRESSED:
                    self.move(-3)
                elif state & getattr(curses, "BUTTON5_PRESSED", 0):
                    self.move(3)
                elif click:
                    index = y - start + offset
                    if index < (len(self.entries) if pane else len(self.rows)):
                        self.cursor[pane] = index
                        self.activate()
                return

    def escape(self):
        # ncurses decodes mouse/arrow keys; bracketed paste arrives as an escape sequence.
        seq = ""
        self.win.timeout(30)
        try:
            while len(seq) < 5 and "[200~".startswith(seq):
                try:
                    ch = self.win.get_wch()
                except curses.error:
                    break
                if not isinstance(ch, str):
                    break
                seq += ch
            if seq == "[200~":
                self.win.keypad(False)
                self.win.timeout(1000)
                data = []
                while True:
                    try:
                        ch = self.win.get_wch()
                    except curses.error:
                        break
                    if isinstance(ch, str):
                        data.append(ch)
                        if ch == "~" and "".join(data[-6:]) == "\x1b[201~":
                            del data[-6:]
                            break
                self.buffer += "".join(data)
                if self.mode == "drop":
                    self.submit()
            elif not seq:
                if self.buffer or self.mode == "save":
                    self.buffer, self.mode, self.status = "", "drop", ""
                else:
                    self.running = False
        finally:
            self.win.keypad(True)
            self.win.timeout(80)

    def input(self, ch):
        if ch == "\x1b":
            self.escape()
        elif ch == curses.KEY_MOUSE:
            self.mouse()
        elif ch == curses.KEY_F10:
            self.running = False
        elif ch in (curses.KEY_BACKSPACE, "\x7f", "\b"):
            self.buffer = self.buffer[:-1]
            self.last_input = 0.
        elif ch in ("\n", "\r", curses.KEY_ENTER):
            if self.buffer or self.mode == "save":
                self.submit()
            else:
                self.activate()
        elif self.mode == "drop" and not self.buffer and ch in ("+", "-", "\x16", curses.KEY_F2, curses.KEY_F4, curses.KEY_F5, curses.KEY_F6):
            actions = {curses.KEY_F2: "refresh", curses.KEY_F4: "paste", "\x16": "paste",
                       curses.KEY_F5: "copy", curses.KEY_F6: "save"}
            self.action(actions.get(ch, ch))
        elif ch == "\t" and self.mode == "drop":
            self.focus = 1 - self.focus
        elif ch in (curses.KEY_UP, curses.KEY_DOWN, curses.KEY_PPAGE, curses.KEY_NPAGE):
            page = max(1, self.win.getmaxyx()[0] - 12)
            self.move({curses.KEY_UP: -1, curses.KEY_DOWN: 1, curses.KEY_PPAGE: -page, curses.KEY_NPAGE: page}[ch])
        elif isinstance(ch, str) and ch.isprintable():
            self.buffer += ch
            self.last_input = time.monotonic()
        self.dirty = True


def run(project, files, depth, fixed_root):
    def session(win):
        paint_term()
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        if hasattr(curses, "set_escdelay"):
            curses.set_escdelay(30)
        curses.mouseinterval(0)
        curses.mousemask(curses.ALL_MOUSE_EVENTS)
        win.timeout(80)
        if sys.platform != "win32":
            sys.stdout.write("\x1b[?2004h")
            sys.stdout.flush()
        try:
            with ThreadPoolExecutor(max_workers=1) as worker:
                app = Screen(win, project, files, depth, fixed_root, worker)
                last_draw = 0.
                while app.running:
                    app.tick()
                    if app.dirty and time.monotonic() - last_draw > .025:
                        app.draw()
                        last_draw = time.monotonic()
                    try:
                        key = win.get_wch()
                    except curses.error:
                        continue
                    try:
                        app.input(key)
                    except (OSError, ValueError) as exc:
                        app.status, app.dirty = str(exc), True
        finally:
            if sys.platform != "win32":
                sys.stdout.write("\x1b[?2004l")
                sys.stdout.flush()

    curses.wrapper(session)
