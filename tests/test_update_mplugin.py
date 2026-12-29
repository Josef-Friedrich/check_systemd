from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from scripts import update_mplugin

SOURCE = """\
import typing_extensions

def helper():
    return 42

def unused():
    return 0

class Included:
    def value(self, unused):
        return helper() + unused

    def clone(self) -> typing_extensions.Self:
        return self
"""


def test_extracts_transitive_globals_and_rewrites_self(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(update_mplugin, "ROOTS", {"Included"})
    result = update_mplugin.extract(SOURCE)
    assert "def helper" in result
    assert "def unused" not in result
    assert "typing_extensions" not in result
    assert "def clone(self) -> Included:" in result
    namespace: dict[str, Any] = {}
    exec("from __future__ import annotations\n" + result, namespace)  # noqa: S102
    assert namespace["Included"]().value(1) == 43


def test_extracted_runtime_constructor_is_not_rewritten_by_ruff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(update_mplugin, "ROOTS", {"_Runtime"})
    source = """\
import typing_extensions
class _Runtime:
    def __new__(cls) -> typing_extensions.Self:
        return super().__new__(cls)
"""
    result = update_mplugin.extract(source)
    assert "def __new__(cls) -> _Runtime:  # noqa: PYI034" in result
    assert "typing_extensions" not in result


def test_rejects_missing_or_external_dependencies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(update_mplugin, "ROOTS", {"Included"})
    with pytest.raises(ValueError, match="Unresolved mplugin global: missing"):
        update_mplugin.extract("class Included:\n    def run(self): return missing()\n")
    with pytest.raises(ValueError, match="Non-standard-library"):
        update_mplugin.extract(
            "import external_package\nclass Included:\n    def run(self): return external_package.run()\n"
        )
    with pytest.raises(ValueError, match="Unresolved mplugin annotation: Missing"):
        update_mplugin.extract("class Included:\n    def run(self, x: Missing): pass\n")


def test_download_uses_resolved_commit(monkeypatch: pytest.MonkeyPatch) -> None:
    commit = "a" * 40
    urls: list[str] = []

    def fetch(url: str) -> bytes:
        urls.append(url)
        if len(urls) == 1:
            return json.dumps({"sha": commit}).encode()
        return SOURCE.encode()

    monkeypatch.setattr(update_mplugin, "fetch", fetch)
    assert update_mplugin.download("feature/example") == (commit, SOURCE)
    assert urls[0].endswith("/commits/feature%2Fexample")
    assert urls[1].endswith(f"/{commit}/src/mplugin/__init__.py")


def test_patch_is_idempotent_and_preserves_surroundings() -> None:
    original = (
        "before = 1\n# BEGIN EMBEDDED MPLUGIN\nold\n# END EMBEDDED MPLUGIN\nafter = 2\n"
    )
    updated = update_mplugin.patch(original, "a" * 40, "embedded = 3\n")
    assert updated.startswith("before = 1\n")
    assert updated.endswith("# END EMBEDDED MPLUGIN\nafter = 2\n")
    assert "# Git commit: " + "a" * 40 in updated
    assert update_mplugin.patch(updated, "a" * 40, "embedded = 3\n") == updated


def test_refresh_preserves_importable_check_systemd(tmp_path: Path) -> None:
    target = update_mplugin.TARGET.read_text(encoding="utf-8")
    embedded = target.split(update_mplugin.BEGIN, 1)[1].split(update_mplugin.END, 1)[0]
    code = update_mplugin.extract(embedded.replace("  # noqa: PYI034", ""))
    refreshed = update_mplugin.patch(target, "a" * 40, code)
    (tmp_path / "check_systemd.py").write_text(refreshed, encoding="utf-8")
    script = f"import sys; sys.path.insert(0, {str(tmp_path)!r}); import check_systemd"
    subprocess.run([sys.executable, "-I", "-S", "-c", script], check=True)


def test_rejects_update_that_removes_project_globals() -> None:
    target = (
        "# BEGIN EMBEDDED MPLUGIN\n"
        "import json\n"
        "# END EMBEDDED MPLUGIN\n"
        "def use_json(): return json.dumps({})\n"
    )
    with pytest.raises(ValueError, match="Unresolved check_systemd global: json"):
        update_mplugin.patch(target, "a" * 40, "")


def test_rejects_explicit_reference_to_compiler_generated_name() -> None:
    with pytest.raises(
        ValueError, match="Unresolved test global: __conditional_annotations__"
    ):
        update_mplugin.check_global_names(
            "def missing(): return __conditional_annotations__", "test"
        )


@pytest.mark.parametrize(
    "target",
    [
        "no markers\n",
        "# END EMBEDDED MPLUGIN\n# BEGIN EMBEDDED MPLUGIN\n",
        "# BEGIN EMBEDDED MPLUGIN\n# BEGIN EMBEDDED MPLUGIN\n# END EMBEDDED MPLUGIN\n",
        "collision = 1\n# BEGIN EMBEDDED MPLUGIN\n# END EMBEDDED MPLUGIN\n",
    ],
)
def test_rejects_bad_markers_and_collisions(target: str) -> None:
    with pytest.raises(ValueError):
        update_mplugin.patch(target, "a" * 40, "collision = 2\n")


def test_failed_update_does_not_change_target(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    target = tmp_path / "__init__.py"
    original = "# BEGIN EMBEDDED MPLUGIN\n# END EMBEDDED MPLUGIN\n"
    target.write_text(original)
    monkeypatch.setattr(update_mplugin, "TARGET", target)
    monkeypatch.setattr(update_mplugin, "ROOTS", {"Included"})
    monkeypatch.setattr(
        update_mplugin,
        "download",
        lambda ref: (
            "a" * 40,
            "class Included:\n    def run(self): return missing()\n",
        ),
    )
    monkeypatch.setattr(sys, "argv", ["update_mplugin.py"])
    with pytest.raises(SystemExit) as exc:
        update_mplugin.main()
    assert exc.value.code == 1
    assert target.read_text() == original


def test_plugin_runs_without_external_python_packages() -> None:
    root = Path(__file__).resolve().parents[1]
    script = f"""
import importlib.util
import sys
sys.path[:0] = [{str(root)!r}, {str(root / "src")!r}]
assert all(importlib.util.find_spec(name) is None for name in ('nagiosplugin', 'mplugin', 'typing_extensions'))
from tests.helper import execute_main
result = execute_main(['--no-performance-data'])
assert result.exitcode == 0, result.output
assert result.first_line == 'SYSTEMD OK - all', result.output
"""
    subprocess.run([sys.executable, "-I", "-S", "-c", script], check=True)
