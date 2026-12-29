"""Fail when a pull request changes the version or the README version history.

The maintainer changes these once per release. Contributor PRs that also
change them all edit the same lines and conflict with each other.

Usage: python3 check_release_files.py BASE HEAD   (git revisions)

In CI, HEAD is the merge commit GitHub builds for the PR and BASE is its
first parent, so a PR branched before the latest release still passes.
"""

import subprocess
import sys
import tomllib
from typing import List


def read_at(rev: str, path: str) -> str:
    return subprocess.run(
        ["git", "show", f"{rev}:{path}"], check=True, capture_output=True, encoding="utf-8",
    ).stdout


def project_version(rev: str) -> str:
    return tomllib.loads(read_at(rev, "pyproject.toml"))["project"]["version"]


def locked_version(rev: str) -> str:
    packages = tomllib.loads(read_at(rev, "uv.lock"))["package"]
    return next(p["version"] for p in packages if p["name"] == "patent-mcp-server")


def version_history(rev: str) -> str:
    _, _, rest = read_at(rev, "README.md").partition("\n## Version History\n")
    return rest.partition("\n## ")[0].strip()


CHECKS = {
    "pyproject.toml": ("version", project_version),
    "uv.lock": ("the patent-mcp-server version", locked_version),
    "README.md": ("the Version History section", version_history),
}


def changed(base: str, head: str) -> List[str]:
    return [path for path, (_, read) in CHECKS.items() if read(base) != read(head)]


def main() -> int:
    base, head = sys.argv[1:3]
    paths = changed(base, head)
    for path in paths:
        print(f"::error file={path}::This PR changes {CHECKS[path][0]} in {path}. "
              "Please revert that part: the maintainer updates it at release. "
              "Put a one-sentence release note in the PR description instead (see CONTRIBUTING.md).")
    if not paths:
        print("Version and version history are unchanged.")
    return 1 if paths else 0


if __name__ == "__main__":
    sys.exit(main())
