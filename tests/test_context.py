import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from file_context.project import Project, dropped_files, selection_root
from file_context.scala import ScalaIndex

CLI = Path(__file__).resolve().parents[1] / "file-context"


class ContextTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        (self.root / "build.sbt").touch()
        self.project = Project(self.root)

    def put(self, name, content):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def test_depth_cycle_and_multiple_roots(self):
        a = self.put("Main.scala", "package app\nimport lib.B\nobject Main { val b = B() }")
        b = self.put("B.scala", "package lib\ncase class B(c: C)")
        c = self.put("C.scala", "package lib\nimport app.Main\ncase class C(a: Main.type)")
        self.assertEqual(len(self.project.context([a], 0)), 1)
        self.assertIsNone(self.project.index)
        direct = self.project.context([a], 1)
        self.assertEqual([(e.path, e.depth) for e in direct], [(a, 0), (b, 1)])
        index = self.project.index
        full = self.project.context([a, a], 20)
        self.assertIs(self.project.index, index)
        self.assertEqual([(e.path, e.parent) for e in full], [(a, None), (b, a), (c, b)])
        self.assertEqual([e.depth for e in self.project.context([a, c], 3)], [0, 0, 1])

    def test_imports_scopes_and_wildcards(self):
        a = self.put("Main.scala", """
package main
import data.{
  Apple as Fruit, Hidden as _, *
}
import old.{Pear => P}
import store.Registry.lookup
object Main:
  val b: Berry = ???
  val a: Fruit = ???
  val c = _root_.extra.Cherry()
  val msg = "Unused Hidden Ghost"
  /* Unused /* nested */ Ghost */
""")
        expected = [self.put(f"data/{n}.scala", f"package data\nclass {n}") for n in ("Apple", "Berry")]
        expected += [self.put("Pear.scala", "package old { case class Pear() }"),
                     self.put("Cherry.scala", "package extra:\n  case class Cherry()"),
                     self.put("Reg.scala", "package store\nobject Registry { def lookup = 1 }")]
        for n in ("Unused", "Hidden", "Ghost"):
            self.put(f"data/{n}.scala", f"package data\nclass {n}")
        self.put("wrong/Berry.scala", "package other\nclass Berry")
        self.put("target/Berry.scala", "package data\nclass Berry")
        self.assertEqual({e.path for e in self.project.context([a], 1)}, {a, *expected})

    def test_nested_packages_and_relative_import(self):
        a = self.put("Main.scala", "package com\npackage app\nimport model._\nobject Main { val m: M = ??? }")
        m = self.put("Model.scala", "package com { package app { package model { class M } } }")
        self.put("Other.scala", "package com\npackage app\nobject Other:\n  class M")
        self.assertEqual([e.path for e in self.project.context([a], 1)], [a, m])

    def test_indented_sibling_packages(self):
        model = self.put("Model.scala", "package a:\n  class First\npackage b:\n  class Second\n")
        index = ScalaIndex([model])
        self.assertEqual(set(index.owners), {("a", "First"), ("b", "Second")})

    def test_constructor_fields_are_not_package_members(self):
        a = self.put("A.scala", "package app\nclass A(val next: B)")
        b = self.put("B.scala", "package app\nclass B(val next: Int)")
        self.put("C.scala", "package app\nclass C(val next: Int)")
        self.assertEqual([e.path for e in self.project.context([a], 1)], [a, b])

    def test_drop_paths_with_spaces_and_markdown_fences(self):
        tick = chr(96)
        a = self.put("путь с пробелами.md", tick * 4 + "\ntext")
        b = self.put("b.txt", "Привет\n\n")
        variants = [str(a), f"'{a}'", a.as_uri(), f'"{a}"']
        if os.name != "nt":
            variants.append(str(a).replace(" ", "\\ "))
        for raw in variants:
            self.assertEqual(dropped_files(raw, self.root), [a])
        self.assertEqual(dropped_files(f"'{a}' '{b}'", self.root), [a, b])
        self.assertEqual(dropped_files(f'"{a}" "{b}"', self.root), [a, b])
        self.assertEqual(dropped_files(f"{a}\r\n{b}", self.root), [a, b])
        self.assertEqual(dropped_files(f"copy\n{a.as_uri()}\n{b.as_uri()}\n{a.as_uri()}", self.root), [a, b])
        md = self.project.markdown(self.project.context([a, b], 2))
        self.assertIn(f"{tick * 5}markdown\n{tick * 4}\ntext\n{tick * 5}\n", md)
        self.assertIn(f"Привет\n\n{tick * 3}", md)
        self.assertIsNone(self.project.index)

    def test_cli_export_and_error_paths(self):
        a = self.put("src/Main.scala", "package app\nobject Main { val x: Model = ??? }")
        self.put("lib/Model.scala", "package app\ntrait Model")
        cmd = [sys.executable, os.fspath(CLI), "--stdout", os.fspath(a)]
        p = subprocess.run(cmd, capture_output=True, text=True, cwd=self.root)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("## lib/Model.scala", p.stdout)
        module = subprocess.run(
            [sys.executable, "-m", "file_context", "--stdout", str(a)],
            capture_output=True, text=True, cwd=CLI.parent,
        )
        self.assertEqual(module.returncode, 0, module.stderr)
        self.assertEqual(module.stdout, p.stdout)
        output = self.root / "context.md"
        cmd = [sys.executable, os.fspath(CLI), "--root", str(self.root), "-o", str(output), "src/Main.scala"]
        self.assertEqual(subprocess.run(cmd, capture_output=True).returncode, 0)
        self.assertEqual(output.read_text(), p.stdout)
        self.assertNotEqual(subprocess.run(cmd, capture_output=True).returncode, 0)
        invalid = self.put("binary.dat", "\0")
        for extra in (["-d", "-1", str(a)], [str(invalid)], ["missing.scala"]):
            result = subprocess.run([sys.executable, os.fspath(CLI), "--stdout", *extra], capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(result.stdout)
            self.assertNotIn(b"Traceback", result.stderr)

    def test_stats_cover_exact_export_and_actual_depth(self):
        a = self.put("Main.scala", "package app\nobject Main { val b: B = ??? }")
        self.put("B.scala", "package app\ntrait B")
        b = self.put("agenda.txt", "Прочти этот файл")
        snapshot = self.project.snapshot([a, b], 4)
        self.assertEqual(len(snapshot.entries), 3)
        self.assertEqual(snapshot.reached, 1)
        self.assertEqual(snapshot.byte_count, len(snapshot.markdown.encode("utf-8")))
        self.assertEqual(snapshot.estimated_tokens, (snapshot.byte_count + 3) // 4)

    def test_auto_root_for_drops_across_modules(self):
        a = self.put("nested/module-a/src/A.scala", "class A")
        b = self.put("nested/module-b/src/B.scala", "class B")
        self.put("nested/build.sbt", "")
        self.put("nested/module-a/build.sbt", "")
        self.assertEqual(selection_root([a, b], self.root), self.root / "nested")
        self.assertEqual(selection_root([a], self.root), self.root / "nested/module-a")


if __name__ == "__main__":
    unittest.main()
