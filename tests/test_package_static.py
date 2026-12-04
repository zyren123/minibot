"""Exercise the package verifier using the independent archive fixtures."""

import io
import json
from pathlib import Path
import stat
import subprocess
import sys
import tarfile
import zipfile

import pytest


ROOT = Path(__file__).resolve().parents[1]
WHEEL_STATIC = "minibot/server/static/"
INDEX = '<script src="/assets/app.js"></script>'


def _verify(artifact):
    return subprocess.run(
        [sys.executable, ROOT / "scripts/verify_package_static.py", artifact],
        capture_output=True, encoding="utf-8", check=False,
    )


def _zip_symlink(name):
    member = zipfile.ZipInfo(name)
    member.create_system = 3
    member.external_attr = (stat.S_IFLNK | 0o777) << 16
    return member


def test_archive_verifier_accepts_only_the_expected_packaged_assets():
    output = subprocess.check_output(
        [sys.executable, ROOT / "docs/instruction-audit/probe.py", ROOT],
        encoding="utf-8",
    )
    results = json.loads(output)
    assert len(results) == 9
    assert {name: details for name, details in results.items() if not details["passed"]} == {}


def test_wheel_symlink_cannot_stand_in_for_required_asset(tmp_path):
    artifact = tmp_path / "mini-1.whl"
    with zipfile.ZipFile(artifact, "w") as archive:
        archive.writestr(WHEEL_STATIC + "index.html", INDEX)
        archive.writestr(_zip_symlink(WHEEL_STATIC + "assets/app.js"), "../target.js")

    result = _verify(artifact)
    assert result.returncode == 1
    assert "asset mismatch" in result.stderr


def test_wheel_reads_the_regular_index_when_a_link_has_the_same_name(tmp_path):
    artifact = tmp_path / "mini-1.whl"
    index_path = WHEEL_STATIC + "index.html"
    with zipfile.ZipFile(artifact, "w") as archive:
        archive.writestr(index_path, INDEX)
        archive.writestr(WHEEL_STATIC + "assets/app.js", "content")
        with pytest.warns(UserWarning, match="Duplicate name"):
            archive.writestr(_zip_symlink(index_path), "../other.html")

    result = _verify(artifact)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("has_distribution_root", [True, False])
def test_sdist_ignores_an_index_and_assets_from_another_root(tmp_path, has_distribution_root):
    artifact = tmp_path / "mini-1.0.tar.gz"
    roots = ["other-1.0", "mini-1.0"] if has_distribution_root else ["other-1.0"]
    with tarfile.open(artifact, "w:gz") as archive:
        for root in roots:
            static = f"{root}/src/minibot/server/static/"
            for name, data in {"index.html": INDEX.encode("utf-8"), "assets/app.js": b"content"}.items():
                member = tarfile.TarInfo(static + name)
                member.size = len(data)
                archive.addfile(member, io.BytesIO(data))

    result = _verify(artifact)
    assert result.returncode == (0 if has_distribution_root else 1), (result.stdout, result.stderr)
