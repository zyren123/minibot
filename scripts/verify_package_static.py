from __future__ import annotations

import pathlib
import re
import stat
import sys
import tarfile
import zipfile


WHEEL_INDEX = "minibot/server/static/index.html"


def _index_name(archive_path: pathlib.Path, candidates: list[str]) -> str:
    if not candidates:
        raise SystemExit(f"missing WebUI index.html in {archive_path}")
    if len(candidates) > 1:
        raise SystemExit(f"multiple WebUI index.html entries in {archive_path}")
    return candidates[0]


def _is_wheel_file(member: zipfile.ZipInfo) -> bool:
    if member.is_dir():
        return False
    if member.create_system == 3:
        return stat.S_IFMT(member.external_attr >> 16) in (0, stat.S_IFREG)
    return not (member.create_system == 0 and member.external_attr & 0x10)


def _load_archive_members(archive_path: pathlib.Path) -> tuple[list[str], str, str]:
    if archive_path.suffix == ".whl":
        with zipfile.ZipFile(archive_path) as archive:
            entries = [entry for entry in archive.infolist() if _is_wheel_file(entry)]
            index_entries = [entry for entry in entries if entry.filename == WHEEL_INDEX]
            index_name = _index_name(archive_path, [entry.filename for entry in index_entries])
            index_html = archive.read(index_entries[0]).decode("utf-8")
        return [entry.filename for entry in entries], index_name, index_html

    if archive_path.suffixes[-2:] != [".tar", ".gz"]:
        raise SystemExit(f"unsupported archive format: {archive_path}")

    distribution = archive_path.name.removesuffix(".tar.gz")
    expected_index = f"{distribution}/src/{WHEEL_INDEX}"
    with tarfile.open(archive_path, "r:gz") as archive:
        members = [member for member in archive.getmembers() if member.isreg()]
        indices = [member for member in members if member.name == expected_index]
        index_name = _index_name(archive_path, [member.name for member in indices])
        index_member = archive.extractfile(indices[0])
        if index_member is None:
            raise SystemExit(f"unable to read {index_name} in {archive_path}")
        with index_member:
            index_html = index_member.read().decode("utf-8")
    return [member.name for member in members], index_name, index_html


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        raise SystemExit("usage: python scripts/verify_package_static.py <archive> [<archive> ...]")

    for raw_path in argv[1:]:
        archive_path = pathlib.Path(raw_path)
        names, index_name, index_html = _load_archive_members(archive_path)
        refs = sorted(set(re.findall(r'/assets/([^" ]+)', index_html)))
        if not refs:
            raise SystemExit(f"no /assets/ references found in {archive_path}")

        prefix = index_name.removesuffix("index.html") + "assets/"
        assets = sorted(name.removeprefix(prefix) for name in names if name.startswith(prefix))
        if refs != assets:
            raise SystemExit(
                f"asset mismatch in {archive_path}: index references {refs}, archive contains {assets}"
            )

        print(f"{archive_path}: ok ({len(refs)} assets)")

    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
