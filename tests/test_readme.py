import os
import subprocess
import sys
import tarfile
from email import policy
from email.parser import Parser
from pathlib import Path
from zipfile import ZipFile

from readme_renderer.markdown import render

ROOT = Path(__file__).resolve().parents[1]


def test_readme_renders_as_markdown() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    rendered = render(readme)

    assert rendered is not None
    assert "<h1>check_systemd</h1>" in rendered
    assert '<pre lang="text">usage: check_systemd' in rendered
    assert "<img " in rendered
    assert "{{" not in readme


def test_distribution_descriptions(tmp_path: Path) -> None:
    env = os.environ.copy()
    env["PATH"] = str(Path(sys.executable).parent) + os.pathsep + env.get("PATH", "")
    subprocess.run(
        [sys.executable, "-m", "build", "--no-isolation", "--outdir", str(tmp_path)],
        cwd=ROOT,
        env=env,
        check=True,
    )
    wheel = next(tmp_path.glob("*.whl"))
    sdist = next(tmp_path.glob("*.tar.gz"))
    subprocess.run(
        [sys.executable, "-m", "twine", "check", "--strict", str(wheel), str(sdist)],
        cwd=ROOT,
        check=True,
    )

    with ZipFile(wheel) as archive:
        filename = next(
            name for name in archive.namelist() if name.endswith(".dist-info/METADATA")
        )
        wheel_metadata = archive.read(filename)
    with tarfile.open(sdist, "r:gz") as archive:
        filename = next(
            name
            for name in archive.getnames()
            if name.endswith("/PKG-INFO") and name.count("/") == 1
        )
        metadata_file = archive.extractfile(filename)
        assert metadata_file is not None
        sdist_metadata = metadata_file.read()

    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    for metadata in (wheel_metadata, sdist_metadata):
        message = Parser(policy=policy.default).parsestr(metadata.decode("utf-8"))
        assert message["Description-Content-Type"] == "text/markdown"
        assert message.get_payload() == readme
