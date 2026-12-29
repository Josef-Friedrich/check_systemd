"""Update the mplugin code embedded in check_systemd from GitHub."""

from __future__ import annotations

import argparse
import ast
import builtins
import json
import os
import re
import stat
import symtable
import sys
import tempfile
from datetime import date
from pathlib import Path
from urllib.error import URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

REPOSITORY = "Josef-Friedrich/mplugin"
TARGET = Path(__file__).resolve().parents[1] / "src/check_systemd/__init__.py"
BEGIN = "# BEGIN EMBEDDED MPLUGIN"
END = "# END EMBEDDED MPLUGIN"
ROOTS = {
    "Check",
    "CheckError",
    "Context",
    "Metric",
    "Performance",
    "Range",
    "Resource",
    "Result",
    "Results",
    "ScalarContext",
    "ServiceState",
    "Summary",
    "critical",
    "guarded",
    "ok",
    "warning",
}


def fetch(url: str) -> bytes:
    request = Request(url, headers={"User-Agent": "check-systemd-mplugin-updater"})
    with urlopen(request, timeout=30) as response:
        return response.read()


def download(ref: str) -> tuple[str, str]:
    if not ref.strip():
        raise ValueError("Git revision must not be empty")
    url = f"https://api.github.com/repos/{REPOSITORY}/commits/{quote(ref, safe='')}"
    commit = json.loads(fetch(url))["sha"]
    if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise ValueError("GitHub returned an invalid commit hash")
    source_url = (
        f"https://raw.githubusercontent.com/{REPOSITORY}/{commit}/"
        "src/mplugin/__init__.py"
    )
    return commit, fetch(source_url).decode("utf-8")


def defined_names(node: ast.stmt) -> set[str]:
    if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
        return {node.name}
    if isinstance(node, (ast.Assign, ast.AnnAssign)):
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        if not all(isinstance(target, ast.Name) for target in targets):
            raise ValueError("Unsupported mplugin assignment")
        return {target.id for target in targets if isinstance(target, ast.Name)}
    if isinstance(node, (ast.Import, ast.ImportFrom)):
        if isinstance(node, ast.ImportFrom) and (node.level or not node.module):
            raise ValueError("Relative imports in mplugin are not supported")
        if any(alias.name == "*" for alias in node.names):
            raise ValueError("Star imports in mplugin are not supported")
        return {alias.asname or alias.name.split(".")[0] for alias in node.names}
    return set()


def source_segment(node: ast.stmt, lines: list[str]) -> str:
    first = node.lineno
    if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
        first = min([first, *(decorator.lineno for decorator in node.decorator_list)])
    return "".join(lines[first - 1 : node.end_lineno])


def annotation_expressions(node: ast.AST) -> list[ast.expr]:
    result = [
        child.annotation
        for child in ast.walk(node)
        if isinstance(child, (ast.arg, ast.AnnAssign)) and child.annotation
    ]
    result.extend(
        child.returns
        for child in ast.walk(node)
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) and child.returns
    )
    return result


def referenced_names(node: ast.stmt, lines: list[str]) -> set[str]:
    table = symtable.symtable(
        "from __future__ import annotations\n" + source_segment(node, lines),
        "<mplugin definition>",
        "exec",
    )
    names: set[str] = set()

    def collect(scope: symtable.SymbolTable) -> None:
        names.update(
            symbol.get_name()
            for symbol in scope.get_symbols()
            if symbol.is_referenced() and symbol.is_global()
        )
        for child in scope.get_children():
            collect(child)

    collect(table)
    names.update(
        child.id
        for annotation in annotation_expressions(node)
        for child in ast.walk(annotation)
        if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Load)
    )
    return names


def extract(source: str) -> str:
    tree = ast.parse(source, feature_version=(3, 10))
    lines = source.splitlines(keepends=True)
    definitions: dict[str, ast.stmt] = {}
    for node in tree.body:
        if (
            isinstance(node, ast.Expr)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        ):
            continue
        if not isinstance(
            node,
            (
                ast.Import,
                ast.ImportFrom,
                ast.Assign,
                ast.AnnAssign,
                ast.ClassDef,
                ast.FunctionDef,
                ast.AsyncFunctionDef,
            ),
        ):
            raise TypeError(
                f"Unsupported top-level mplugin statement: {type(node).__name__}"
            )
        if isinstance(node, ast.ImportFrom) and node.module == "__future__":
            continue
        for name in defined_names(node):
            if name in definitions:
                raise ValueError(f"Duplicate mplugin definition: {name}")
            definitions[name] = node

    missing = ROOTS - definitions.keys()
    if missing:
        raise ValueError(f"Missing mplugin definitions: {', '.join(sorted(missing))}")

    selected: set[ast.stmt] = set()
    pending = list(ROOTS)
    while pending:
        name = pending.pop()
        node = definitions[name]
        if node in selected:
            continue
        selected.add(node)
        pending.extend(
            referenced_names(node, lines) & (definitions.keys() - {"typing_extensions"})
        )

    pieces: list[tuple[str, bool]] = []
    for node in tree.body:
        if node not in selected:
            continue
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            modules = (
                [node.module]
                if isinstance(node, ast.ImportFrom)
                else [alias.name for alias in node.names]
            )
            for module in modules:
                if (
                    module is None
                    or module.split(".")[0] not in sys.stdlib_module_names
                ):
                    raise ValueError(f"Non-standard-library mplugin import: {module}")
        text = source_segment(node, lines)
        self_references = [
            child
            for child in ast.walk(node)
            if isinstance(child, ast.Attribute)
            and isinstance(child.value, ast.Name)
            and child.value.id == "typing_extensions"
        ]
        if self_references:
            annotation_nodes = {
                id(child)
                for annotation in annotation_expressions(node)
                for child in ast.walk(annotation)
            }
            if (
                not isinstance(node, ast.ClassDef)
                or any(child.attr != "Self" for child in self_references)
                or any(id(child) not in annotation_nodes for child in self_references)
                or text.count("typing_extensions.Self") != len(self_references)
            ):
                raise ValueError("Unsupported typing_extensions usage")
            text = text.replace("typing_extensions.Self", node.name)
        if isinstance(node, ast.ClassDef) and node.name == "_Runtime":
            signature = "    def __new__(cls) -> _Runtime:"
            if text.count(signature) != 1:
                raise ValueError("Unsupported mplugin _Runtime constructor")
            text = text.replace(signature, signature + "  # noqa: PYI034")
        pieces.append((text.rstrip(), isinstance(node, (ast.Import, ast.ImportFrom))))

    chunks: list[str] = []
    previous_import = False
    for text, is_import in pieces:
        if chunks:
            chunks.append("\n" if previous_import and is_import else "\n\n\n")
        chunks.append(text)
        previous_import = is_import
    code = "".join(chunks) + "\n"
    check_globals(code)
    return code


def check_global_names(code: str, label: str) -> set[str]:
    table = symtable.symtable(code, f"<{label}>", "exec")
    explicit_names = {
        node.id for node in ast.walk(ast.parse(code)) if isinstance(node, ast.Name)
    }
    available = {
        symbol.get_name()
        for symbol in table.get_symbols()
        if symbol.is_assigned() or symbol.is_imported() or symbol.is_namespace()
    } | set(dir(builtins))
    if (
        sys.version_info >= (3, 14)
        and "__conditional_annotations__" not in explicit_names
    ):
        available.add("__conditional_annotations__")

    def check(table: symtable.SymbolTable) -> None:
        for symbol in table.get_symbols():
            if (
                symbol.is_referenced()
                and symbol.is_global()
                and symbol.get_name() not in available
            ):
                raise ValueError(f"Unresolved {label} global: {symbol.get_name()}")
        for child in table.get_children():
            check(child)

    check(table)
    return available


def check_globals(code: str) -> None:
    available = check_global_names(
        "from __future__ import annotations\n" + code, "mplugin"
    )
    for annotation in annotation_expressions(ast.parse(code)):
        for node in ast.walk(annotation):
            if (
                isinstance(node, ast.Name)
                and isinstance(node.ctx, ast.Load)
                and node.id not in available
            ):
                raise ValueError(f"Unresolved mplugin annotation: {node.id}")


def patch(target: str, commit: str, code: str) -> str:
    lines = target.splitlines(keepends=True)
    if (
        sum(line.rstrip("\r\n") == BEGIN for line in lines) != 1
        or sum(line.rstrip("\r\n") == END for line in lines) != 1
    ):
        raise ValueError("Expected exactly one pair of mplugin markers")
    start = next(
        index for index, line in enumerate(lines) if line.rstrip("\r\n") == BEGIN
    )
    end = next(index for index, line in enumerate(lines) if line.rstrip("\r\n") == END)
    if end <= start:
        raise ValueError("Invalid mplugin marker positions")
    before = "".join(lines[:start])
    after = "".join(lines[end + 1 :])
    existing = "".join(lines[start : end + 1]).rstrip("\r\n")
    other_tree = ast.parse(before + after, feature_version=(3, 10))
    generated_tree = ast.parse(code, feature_version=(3, 10))
    other_definitions = {
        name: node for node in other_tree.body for name in defined_names(node)
    }
    collisions = {
        name
        for node in generated_tree.body
        for name in defined_names(node)
        if name in other_definitions
        and not (
            isinstance(node, (ast.Import, ast.ImportFrom))
            and isinstance(other_definitions[name], (ast.Import, ast.ImportFrom))
            and ast.dump(node) == ast.dump(other_definitions[name])
        )
    }
    if collisions:
        raise ValueError(
            f"mplugin definitions collide with check_systemd: {', '.join(sorted(collisions))}"
        )
    changed = date.today().isoformat()
    header = (
        f"{BEGIN}\n"
        f"# Source: https://github.com/{REPOSITORY}\n"
        f"# Git commit: {commit}\n"
        f"# Modified for check_systemd: {changed}; see LICENSE.mplugin.\n"
    )
    replacement = header + "\n" + code + END
    old_date = re.search(
        r"(?m)^# Modified for check_systemd: (\d{4}-\d{2}-\d{2});", existing
    )
    if old_date:
        old_header = header.replace(changed, old_date.group(1))
        if existing == old_header + "\n" + code + END:
            replacement = existing
    result = before + replacement + "\n" + after
    ast.parse(result, feature_version=(3, 10))
    check_global_names(result, "check_systemd")
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--ref",
        default="main",
        help="mplugin Git branch, tag or commit (default: main)",
    )
    args = parser.parse_args()
    try:
        commit, source = download(args.ref)
        code = extract(source)
        original = TARGET.read_text(encoding="utf-8")
        updated = patch(original, commit, code)
        if original == updated:
            print(f"mplugin {commit} is already embedded")
            return
        mode = stat.S_IMODE(TARGET.stat().st_mode)
        temporary: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=TARGET.parent, delete=False
            ) as output:
                temporary = output.name
                output.write(updated)
            os.chmod(temporary, mode)
            os.replace(temporary, TARGET)
            temporary = None
        finally:
            if temporary is not None:
                os.unlink(temporary)
        print(f"Embedded mplugin {commit} in {TARGET}")
    except (OSError, URLError, ValueError, TypeError, SyntaxError, KeyError) as error:
        parser.exit(1, f"mplugin update failed: {error}\n")


if __name__ == "__main__":
    main()
