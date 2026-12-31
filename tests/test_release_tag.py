"""Run the release selector with invented GitHub API pages and no credentials."""

import json
import os
import subprocess
from pathlib import Path
from textwrap import dedent

import pytest

_WORKFLOW = Path(__file__).parents[1] / ".github/workflows/release-please.yml"
_SOURCE = "decoder-sources-example"
_VERSION = "v1.2.3"


def _release(tag: str, target: str = "tested", *, draft: bool = False) -> dict[str, object]:
    return {
        "tag_name": tag,
        "target_commitish": target,
        "draft": draft,
        "prerelease": tag == _SOURCE,
    }


def _select(tmp_path: Path, releases: list[dict[str, object]], created: str = "") -> str:
    step = _WORKFLOW.read_text().split("      - name: Find the release for the tested commit\n")[1]
    script = dedent(step.split("        run: |\n")[1].split("\n  publish:")[0])
    # Honour the page size and jq filter of the real request, including the old single-page call.
    gh = tmp_path / "gh"
    gh.write_text("""#!/bin/bash
set -eu
size=30
filter=.
for arg in "$@"; do
  case "$arg" in
    *per_page=*) size=${arg##*per_page=} ;;
    --paginate) all=yes ;;
    --jq) filter=$2 ;;
  esac
  shift
done
jq -c --argjson size "$size" --arg all "${all:-no}" '
  range(0; length; $size) as $i | select($all == "yes" or $i == 0) | .[$i:$i+$size]
' releases | jq -cr "$filter"
""")
    gh.chmod(0o700)
    (tmp_path / "releases").write_text(json.dumps(releases))
    output = tmp_path / "output"
    subprocess.run(
        ["bash", "-eo", "pipefail", "-c", script],
        cwd=tmp_path,
        env={
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "GITHUB_SHA": "tested",
            "GITHUB_REPOSITORY": "example/project",
            "GITHUB_OUTPUT": str(output),
            "CREATED_TAG": created,
            "CREATED_SHA": "tested" if created else "",
        },
        check=True,
        timeout=10,
    )
    return output.read_text()


def test_source_release_does_not_hide_version(tmp_path: Path) -> None:
    releases = [_release(_SOURCE, "main")] + [_release("v2.0.0", "other")] * 99
    releases.extend([_release("v1.3.0", draft=True), _release(_VERSION), _release("v1.2.2")])
    assert _select(tmp_path, releases) == "name=v1.2.3\n", "source release hid the tested version"


@pytest.mark.parametrize("tag", [_SOURCE, "version", "v1.2.3\nname=extra", "v1.2.3\n"])
@pytest.mark.parametrize("direct", [False, True])
def test_nonversion_is_not_published(tmp_path: Path, tag: str, direct: bool) -> None:
    assert _select(tmp_path, [_release(tag)], tag if direct else "") == "name=\n"


def test_created_draft_is_not_published(tmp_path: Path) -> None:
    assert _select(tmp_path, [_release(_VERSION, draft=True)], _VERSION) == "name=\n"


def test_created_version_can_target_branch(tmp_path: Path) -> None:
    assert _select(tmp_path, [_release(_VERSION, "main")], _VERSION) == "name=v1.2.3\n"
