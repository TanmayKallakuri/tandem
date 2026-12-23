"""Checks, on any computer, that what the Mac modules take from Apple's frameworks exists.

    python packaging/mac/check_names.py SITE [--wheels WHEELS] [--selectors] [FILE ...]

SITE is a folder with pyobjc's own .py files (``<Framework>/_metadata.py``), WHEELS one with its
wheels (by default ``wheels`` next to SITE), for the few names that only the compiled parts know.
Everything there is only read, never run. For each FILE (by default src/tandem/mac and tests/mac):

- names of functions, constants and classes that the framework doesn't have;
- C functions called with the wrong number of arguments (an output argument takes a None);
- Objective-C methods whose underscores don't fit their arguments;
- frameworks that packaging/mac/requirements.txt doesn't install.

``--selectors`` also lists the method names and "AX..." texts pyobjc doesn't mention. Most are
fine: it only mentions those that need special care. Look them up in Apple's documentation.
"""

from __future__ import annotations

import argparse
import ast
import keyword
import re
import sys
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
# Classes that pyobjc's files don't mention because nothing about them is special. Add one only
# after finding it in Apple's documentation.
CLASSES = frozenset({"NSSecureTextField"})
# Which package brings a framework, where the names differ, and what comes along with others.
PACKAGES = {"AppKit": "cocoa", "Foundation": "cocoa", "CoreFoundation": "cocoa",
            "HIServices": "applicationservices", "PrintCore": "applicationservices",
            "CoreText": "applicationservices", "CoreAudio": "avfoundation",
            "AVFAudio": "avfoundation"}
METHOD = re.compile(r"[a-z][A-Za-z0-9]*_(?:[A-Za-z0-9]+_)*")


# --------------------------------------------------------------------------- the frameworks


@dataclass
class Framework:
    names: set[str] = field(default_factory=set)
    functions: dict[str, int] = field(default_factory=dict)  # how many arguments
    parents: set[str] = field(default_factory=set)
    texts: set[str] = field(default_factory=set)  # the values of text constants


def arguments(signature: bytes) -> int:
    """How many arguments a type encoding like ``b"i^{__AXUIElement=}^{__CFString=}^@"`` has."""
    text, count, at = signature.decode("latin-1"), 0, 0
    while at < len(text):
        while text[at] in "^rnNoORVAj":  # pointer to, const, in, inout...
            at += 1
        if text[at] in "{([":
            closing = {"{": "}", "(": ")", "[": "]"}[text[at]]
            opening, depth = text[at], 0
            while True:
                depth += (text[at] == opening) - (text[at] == closing)
                at += 1
                if not depth:
                    break
        elif text[at:at + 2] == "@?":
            at += 2
        else:
            at += 1
        while at < len(text) and text[at].isdigit():
            at += 1
        count += 1
    return count - 1  # the first one is what it returns


def _strings(node: ast.AST) -> Iterator[str]:
    for n in ast.walk(node):
        if isinstance(n, ast.Constant) and isinstance(n.value, str):
            yield n.value


class Frameworks:
    def __init__(self, site: Path, wheels: Path | None) -> None:
        self.site = site
        self.wheels = wheels
        self.selectors: set[str] = set()
        self._known: dict[str, Framework | None] = {}

    def get(self, name: str) -> Framework | None:
        """``name`` as it is imported, "Quartz" or "Quartz.CoreGraphics"."""
        if name not in self._known:
            folder = self.site.joinpath(*name.split("."))
            self._known[name] = self._read(name, folder) if folder.is_dir() else None
        return self._known[name]

    def _read(self, name: str, folder: Path) -> Framework:
        found = Framework()
        for path in sorted(folder.glob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            if path.name == "_metadata.py":
                self._metadata(tree, found)
            else:
                self._code(name, folder, tree, found)
        return found

    def _metadata(self, tree: ast.Module, found: Framework) -> None:
        for node in tree.body:
            target = node.targets[0] if isinstance(node, ast.Assign) else None
            if isinstance(target, ast.Name) and isinstance(node, ast.Assign):
                self._table(target.id, node.value, found)
            elif isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
                for arg in node.value.args:
                    if isinstance(arg, ast.Dict):
                        self._table("misc", arg, found)
        self._classes(tree, found)

    @staticmethod
    def _table(kind: str, value: ast.expr, found: Framework) -> None:
        if kind in ("constants", "enums"):
            for text in _strings(value):
                found.names.update(part.split("@")[0] for part in text.split("$") if part)
        elif kind == "cftypes" and isinstance(value, ast.List):
            for entry in value.elts:
                found.names.add(next(_strings(entry)))
        elif isinstance(value, ast.Dict):
            for key, what in zip(value.keys, value.values, strict=True):
                if not (isinstance(key, ast.Constant) and isinstance(key.value, str)):
                    continue
                found.names.add(key.value)
                if isinstance(what, ast.Constant) and isinstance(what.value, str):
                    found.texts.add(what.value)
                if (kind == "functions" and isinstance(what, ast.Tuple)
                        and isinstance(what.elts[0], ast.Constant)
                        and isinstance(what.elts[0].value, bytes)
                        and "variadic" not in set(_strings(what))):
                    found.functions[key.value] = arguments(what.elts[0].value)

    def _classes(self, tree: ast.AST, found: Framework) -> None:
        """r(b"NSCell", b"isOpaque", ...) and objc.registerNewKeywordsFromSelector("NSCell", ...)"""
        for node in ast.walk(tree):
            if not isinstance(node, (ast.Call, ast.Tuple)):
                continue
            words = node.args if isinstance(node, ast.Call) else node.elts
            if (len(words) < 2 or not all(isinstance(w, ast.Constant) for w in words[:2])):
                continue
            name, selector = (w.value for w in words[:2] if isinstance(w, ast.Constant))
            if isinstance(selector, bytes) and isinstance(name, (str, bytes)):
                found.names.add(name if isinstance(name, str) else name.decode())
                self.selectors.add(selector.decode().replace(":", "_"))

    def _code(self, name: str, folder: Path, tree: ast.Module, found: Framework) -> None:
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
                found.names.add(node.name)
            elif isinstance(node, ast.Global):
                found.names.update(node.names)
            elif isinstance(node, ast.keyword) and node.arg == "parents":
                for parent in ast.walk(node.value):
                    if isinstance(parent, ast.Name) and not parent.id.startswith("_"):
                        inside = (folder / parent.id).is_dir()
                        found.parents.add(f"{name}.{parent.id}" if inside else parent.id)
        for node in tree.body:
            if isinstance(node, ast.Assign):
                found.names.update(t.id for t in node.targets if isinstance(t, ast.Name))
        if name == "Cocoa":  # which imports the others some other way
            found.parents.update({"AppKit", "Foundation", "CoreFoundation"})
        if name == "Foundation":
            found.parents.add("CoreFoundation")
        self._classes(tree, found)

    def family(self, name: str) -> list[tuple[str, Framework]]:
        """The framework and everything it passes on."""
        todo, seen = [name], dict[str, Framework]()
        while todo:
            one = todo.pop(0)
            found = self.get(one)
            if found is not None and one not in seen:
                seen[one] = found
                todo.extend(sorted(found.parents))
        return list(seen.items())

    @cached_property
    def compiled(self) -> dict[str, bytes]:
        """Framework -> its compiled parts, whose texts hold the names they define."""
        parts: dict[str, bytes] = {}
        for wheel in sorted(self.wheels.glob("pyobjc*.whl")) if self.wheels else []:
            with zipfile.ZipFile(wheel) as z:
                for entry in z.namelist():
                    if entry.endswith(".so"):
                        name = ".".join(entry.split("/")[:-1])
                        parts[name] = parts.get(name, b"") + z.read(entry)
        return parts

    def is_compiled(self, framework: str, name: str) -> bool:
        return b"\0" + name.encode() + b"\0" in self.compiled.get(framework, b"")

    def has(self, framework: str, name: str) -> bool:
        return name in CLASSES or any(
            name in found.names or self.is_compiled(one, name)
            for one, found in self.family(framework))

    def takes(self, framework: str, name: str) -> int | None:
        """How many arguments; None if that isn't known."""
        for one, found in self.family(framework):
            if self.is_compiled(one, name):  # written by hand, perhaps with other arguments
                return None
            if name in found.functions:
                return found.functions[name]
        return None

    @cached_property
    def ax_texts(self) -> set[str]:
        found = self.get("HIServices")
        return found.texts if found is not None else set()


# --------------------------------------------------------------------------- tandem's files


@dataclass
class Report:
    problems: list[tuple[int, str]] = field(default_factory=list)
    look_up: list[tuple[int, str]] = field(default_factory=list)


class _File(ast.NodeVisitor):
    def __init__(self, frameworks: Frameworks, installed: set[str]) -> None:
        self.frameworks = frameworks
        self.installed = installed
        self.report = Report()
        self.modules: dict[str, str] = {}  # what the file calls it -> the framework
        self.taken: dict[str, tuple[str, str]] = {}  # name -> (framework, its name there)

    def _wrong(self, node: ast.AST, what: str) -> None:
        self.report.problems.append((getattr(node, "lineno", 0), what))

    def _is_framework(self, node: ast.AST, name: str) -> bool:
        top = name.split(".")[0]
        if self.frameworks.get(top) is None or top in ("objc", "PyObjCTools"):
            return False
        if PACKAGES.get(top, top.lower()) not in self.installed:
            self._wrong(node, f"{top} isn't installed by packaging/mac/requirements.txt")
        return True

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            if self._is_framework(node, alias.name):
                full = alias.name if alias.asname else alias.name.split(".")[0]
                self.modules[alias.asname or full] = full

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.level or not node.module or not self._is_framework(node, node.module):
            return
        for alias in node.names:
            self.taken[alias.asname or alias.name] = (node.module, alias.name)
            self._look(node, node.module, alias.name)

    def _look(self, node: ast.AST, framework: str, name: str) -> None:
        if not self.frameworks.has(framework, name):
            self._wrong(node, f"{framework}.{name} isn't there")

    def _origin(self, node: ast.expr) -> tuple[str, str] | None:
        if isinstance(node, ast.Name):
            return self.taken.get(node.id)
        if (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
                and node.value.id in self.modules):
            return self.modules[node.value.id], node.attr
        return None

    def visit_Attribute(self, node: ast.Attribute) -> None:
        origin = self._origin(node)
        if origin is not None:
            self._look(node, *origin)
        elif (METHOD.fullmatch(node.attr) and node.attr not in self.frameworks.selectors
                and (self.modules or self.taken)):
            self.report.look_up.append((node.lineno, node.attr.replace("_", ":")))
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        plain = not node.keywords and not any(isinstance(a, ast.Starred) for a in node.args)
        origin = self._origin(node.func)
        if plain and origin is not None:
            wants = self.frameworks.takes(*origin)
            if wants is not None and wants != len(node.args):
                self._wrong(node, f"{'.'.join(origin)} takes {wants} arguments, "
                                  f"not {len(node.args)}")
        elif (plain and isinstance(node.func, ast.Attribute) and (self.modules or self.taken)
                and METHOD.fullmatch(node.func.attr)
                and not keyword.iskeyword(node.func.attr[:-1])  # Qt's raise_()
                and node.func.attr.count("_") != len(node.args)):
            self._wrong(node, f"{node.func.attr} has {node.func.attr.count('_')} underscores "
                              f"for {len(node.args)} arguments")
        self.generic_visit(node)

    def visit_Constant(self, node: ast.Constant) -> None:
        if (isinstance(node.value, str) and re.fullmatch(r"AX[A-Z]\w+", node.value)
                and node.value not in self.frameworks.ax_texts):
            self.report.look_up.append((node.lineno, repr(node.value)))


def check(source: str, frameworks: Frameworks, installed: set[str]) -> Report:
    file = _File(frameworks, installed)
    file.visit(ast.parse(source))
    file.report.problems.sort()
    return file.report


def installed_packages(requirements: Path) -> set[str]:
    names = re.findall(r"(?mi)^pyobjc-framework-(\w+)", requirements.read_text(encoding="utf-8"))
    return {name.lower() for name in names}


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("site", type=Path)
    parser.add_argument("files", type=Path, nargs="*")
    parser.add_argument("--wheels", type=Path)
    parser.add_argument("--selectors", action="store_true")
    args = parser.parse_args()
    if not (args.site / "AppKit" / "_metadata.py").is_file():
        parser.error(f"no pyobjc files in {args.site}")
    wheels = args.wheels or args.site.parent / "wheels"
    frameworks = Frameworks(args.site, wheels if wheels.is_dir() else None)
    installed = installed_packages(Path(__file__).with_name("requirements.txt"))
    files = args.files or [*sorted((ROOT / "src" / "tandem" / "mac").glob("*.py")),
                           *sorted((ROOT / "tests" / "mac").glob("*.py"))]
    wrong = 0
    for path in files:
        report = check(path.read_text(encoding="utf-8"), frameworks, installed)
        where = path.resolve()
        shown = where.relative_to(ROOT) if where.is_relative_to(ROOT) else where
        for line, what in report.problems:
            print(f"{shown.as_posix()}:{line}: {what}")
        if args.selectors:
            for what in sorted({what for _, what in report.look_up}):
                print(f"{shown.as_posix()}: look up {what}")
        wrong += len(report.problems)
    print(f"{len(files)} files, {wrong} problems")
    return int(wrong > 0)


if __name__ == "__main__":
    sys.exit(main())
