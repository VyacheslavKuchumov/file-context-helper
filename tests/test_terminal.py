"""Exercise the actual ncurses entry point in an xterm-compatible PTY."""

import os
import unittest

if os.name != "posix":
    raise unittest.SkipTest("The terminal integration test requires a POSIX PTY")

import pty
import select
import struct
import subprocess
import tempfile
import termios
import time
from fcntl import ioctl
from pathlib import Path

CLI = Path(__file__).resolve().parents[1] / "file-context"


class TerminalTest(unittest.TestCase):
    def test_multi_file_drop_depth_button_and_save(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "build.sbt").touch()
            first = root / "First File.scala"
            first.write_text("package app\nobject First { val m: Model = ??? }")
            second = root / "Another File.txt"
            second.write_text("повестка")
            (root / "Model.scala").write_text("package app\ntrait Model")
            master, slave = pty.openpty()
            self.addCleanup(os.close, master)
            self.addCleanup(os.close, slave)
            ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 28, 100, 0, 0))
            proc = subprocess.Popen([str(CLI), "--root", str(root), "-d", "0"],
                                    stdin=slave, stdout=slave, stderr=slave,
                                    env={**os.environ, "TERM": "xterm-256color"})
            self.addCleanup(self.stop, proc)

            def wait_for(needle):
                data = bytearray()
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    if select.select([master], [], [], .1)[0]:
                        data.extend(os.read(master, 65536))
                    if needle.encode() in data:
                        return
                    if proc.poll() is not None:
                        break
                self.fail(f"Missing {needle!r} in {data.decode(errors='replace')!r}")

            wait_for("перетащите")
            os.write(master, f"\x1b[200~{first}\n{second}\x1b[201~".encode())
            wait_for("Добавлено")
            # SGR left-button press on the [+] control, followed by its release.
            os.write(master, b"\x1b[<0;17;3M\x1b[<0;17;3m")
            wait_for("Model.scala")
            os.write(master, b"\x1b[17~")
            wait_for("context.md")
            os.write(master, b"\r")
            wait_for("Сохранено")
            os.write(master, b"\x1b[21~")
            self.assertEqual(proc.wait(timeout=5), 0)
            md = (root / "context.md").read_text()
            self.assertEqual([s for s in md.splitlines() if s.startswith("## ")],
                             ["## First File.scala", "## Another File.txt", "## Model.scala"])

    @staticmethod
    def stop(proc):
        if proc.poll() is None:
            proc.kill()
            proc.wait()


if __name__ == "__main__":
    unittest.main()
