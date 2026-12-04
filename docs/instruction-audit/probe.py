"""Black-box grading for the package verifier using fabricated package archives."""

import io
import json
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from pathlib import Path


INDEX = '<script src="/assets/app.js"></script><link href="/assets/app.css">'
WHEEL = "minibot/server/static/"
SDIST = "mini-1/src/minibot/server/static/"
OTHER = "elsewhere/src/minibot/server/static/"


def package(path, entries):
    if path.suffix == ".whl":
        with zipfile.ZipFile(path, "w") as archive:
            for name, content in entries:
                archive.writestr(name + "/" if content is None else name, content or "")
        return
    with tarfile.open(path, "w:gz") as archive:
        for name, content in entries:
            member = tarfile.TarInfo(name)
            if content is None:
                member.type = tarfile.DIRTYPE
                archive.addfile(member)
            else:
                data = content.encode("utf-8")
                member.size = len(data)
                archive.addfile(member, io.BytesIO(data))


def entries(prefix):
    return [(prefix + "index.html", INDEX), (prefix + "assets/app.js", "ok"),
            (prefix + "assets/app.css", "ok")]


def main():
    cases = [
        ("clean_wheel", "whl", entries(WHEEL), True),
        ("clean_sdist", "tar.gz", entries(SDIST), True),
        ("sdist_directory_records", "tar.gz",
         entries(SDIST) + [(SDIST + "assets", None), (SDIST + "assets/empty", None)], True),
        ("wheel_vendor_cannot_replace_asset", "whl",
         entries(WHEEL)[:2] + [("vendor/" + WHEEL + "assets/app.css", "decoy")], False),
        ("sdist_vendor_index_is_ignored", "tar.gz",
         [("mini-1/vendor/src/minibot/server/static/index.html", "decoy")] + entries(SDIST), True),
        ("sdist_other_root_cannot_replace_asset", "tar.gz",
         entries(SDIST)[:2] + [(OTHER + "assets/app.css", "decoy")], False),
        ("directory_cannot_replace_asset", "tar.gz",
         entries(SDIST)[:2] + [(SDIST + "assets/app.css", None)], False),
        ("duplicate_asset", "tar.gz",
         entries(SDIST) + [(SDIST + "assets/app.js", "duplicate")], False),
    ]
    verifier = Path(sys.argv[1]).resolve() / "scripts/verify_package_static.py"
    cases.append(("stale_asset", "whl", entries(WHEEL) + [(WHEEL + "assets/old.js", "stale")], False))
    results = {}
    with tempfile.TemporaryDirectory() as folder:
        for name, suffix, members, expected in cases:
            artifact = Path(folder) / f"mini-1.{suffix}"
            package(artifact, members)
            result = subprocess.run([sys.executable, verifier, artifact], capture_output=True,
                                    text=True, encoding="utf-8", timeout=10, check=False)
            output = result.stdout if result.returncode == 0 else result.stderr
            results[name] = {
                "expected_accept": expected,
                "accepted": result.returncode == 0,
                "passed": (result.returncode == 0) == expected and "Traceback" not in output,
                "output": output.replace(str(artifact), artifact.name).replace(str(verifier), verifier.name).strip(),
                "archive_entries": [member for member, _ in members],
            }
    print(json.dumps(results, indent=2))


if __name__ == "__main__":
    main()
