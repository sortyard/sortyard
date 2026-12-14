"""Acceptance (SY-DEC-047, I130): distributions publish the Apache-2.0 terms and NOTICE.

Build an sdist and then a wheel from that sdist, away from checkout build caches. Assertions
on their metadata and bundled licences exercise what a packager receives. The standalone
spec/ licence must agree with the shipped Apache text. Checkout configuration guards are
supplementary and do not establish distribution contents.
The dev extra provisions a pinned backend; acceptance builds cannot fetch dependencies.
"""

from __future__ import annotations

import hashlib
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tarfile
import tomllib
import zipfile
from dataclasses import dataclass
from email.message import Message
from email.parser import BytesParser
from importlib.metadata import version

ROOT = pathlib.Path(__file__).resolve().parent.parent

# The complete Apache License 2.0 text, unchanged since it was LICENSE before the FSL change
# (c68a500d) and LICENSE-APACHE after it.
APACHE_SHA256 = "b07da1d97928b26514b1761e055d8603b6951e61ac73a6fa7b2ca36652122855"

NOTICE_TEXT = (
    "Sortyard is licensed under the Apache License, Version 2.0; see LICENSE. Versions of this "
    "repository from commit c68a500d up to the commit that added this notice were published "
    "under the Functional Source License, Version 1.1, ALv2 Future License (FSL-1.1-ALv2); they "
    "are now also available under the Apache License, Version 2.0. The spec/ directory stayed "
    "under the Apache License, Version 2.0 throughout. Versions published before commit "
    "c68a500d were published under the Apache License, Version 2.0 and remain available under "
    "it. Third-party files included in the repository keep their own licences, as their "
    "provenance records state."
)

# The FSL terms are named only in the relicensing statement; no restriction they carried may
# reappear in what is published.
FSL_RESTRICTIONS = re.compile(r"source[\s-]+available|competing\s+use", re.IGNORECASE)
LICENCE_FILES = {"LICENSE", "NOTICE"}
# Removed by the relicensing (SY-DEC-047): neither may come back into a distribution.
RETIRED_LICENCE_FILES = {"LICENSE.md", "LICENSE-APACHE"}


@dataclass(frozen=True)
class Distribution:
    metadata: Message
    licences: dict[str, bytes]


def build_distributions(work: pathlib.Path) -> dict[str, Distribution]:
    source = work / "source"
    shutil.copytree(
        ROOT,
        source,
        ignore=shutil.ignore_patterns(
            ".git", ".venv", "venv", "dist", "build", "*.egg-info", "__pycache__", ".*cache"
        ),
    )
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "build",
            "--no-isolation",
            "--outdir",
            str(work / "dist"),
            str(source),
        ],
        cwd=work,
        # A package-index install during acceptance is a failure, even with a warm cache.
        env={
            **os.environ,
            "PIP_NO_INDEX": "1",
            "PIP_FIND_LINKS": "",
            "PIP_CONFIG_FILE": os.devnull,
        },
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    # The default build command builds the wheel from the sdist, so missing sdist files
    # cannot be supplied accidentally by the original checkout.
    (sdist,) = (work / "dist").glob("*.tar.gz")
    with tarfile.open(sdist) as archive:
        files: dict[str, bytes] = {}
        for member in archive.getmembers():
            if member.isfile():
                stream = archive.extractfile(member)
                assert stream is not None
                files[member.name.split("/", 1)[1]] = stream.read()
    source_distribution = Distribution(
        BytesParser().parsebytes(files["PKG-INFO"]),
        {name: files[name] for name in LICENCE_FILES | RETIRED_LICENCE_FILES if name in files},
    )
    (wheel,) = (work / "dist").glob("*.whl")
    with zipfile.ZipFile(wheel) as archive:
        (metadata_name,) = (
            name for name in archive.namelist() if name.endswith(".dist-info/METADATA")
        )
        licence_prefix = metadata_name.removesuffix("METADATA") + "licenses/"
        wheel_distribution = Distribution(
            BytesParser().parsebytes(archive.read(metadata_name)),
            {
                name.removeprefix(licence_prefix): archive.read(name)
                for name in archive.namelist()
                if name.startswith(licence_prefix) and not name.endswith("/")
            },
        )
    return {"sdist": source_distribution, "wheel": wheel_distribution}


def _flat(text: str) -> str:
    """Collapse line wrapping so wrapped prose compares equal to the one-line statement."""
    return " ".join(text.split())


def test_build_backend_is_provisioned_at_a_pinned_version() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    assert "setuptools==80.9.0" in project["optional-dependencies"]["dev"]
    assert version("setuptools") == "80.9.0"


def _distribution_publishes_apache_metadata_and_all_licence_files(
    distributions: dict[str, Distribution],
) -> None:
    for distribution in distributions.values():
        assert distribution.metadata["License-Expression"] == "Apache-2.0"
        assert set(distribution.metadata.get_all("License-File", [])) == LICENCE_FILES
        assert set(distribution.licences) == LICENCE_FILES
        assert distribution.metadata["License"] is None
        assert not FSL_RESTRICTIONS.search(str(distribution.metadata["Summary"]))


def _license_is_the_exact_apache_text(distributions: dict[str, Distribution]) -> None:
    for distribution in distributions.values():
        data = distribution.licences["LICENSE"]
        assert hashlib.sha256(data).hexdigest() == APACHE_SHA256
        assert (ROOT / "spec" / "LICENSE").read_bytes() == data
        apache = data.decode()
        assert "Apache License" in apache and "Version 2.0, January 2004" in apache
        assert "END OF TERMS AND CONDITIONS" in apache


def _notice_states_the_licence_and_the_relicensed_versions(
    distributions: dict[str, Distribution],
) -> None:
    for distribution in distributions.values():
        raw = distribution.licences["NOTICE"].decode()
        assert raw.startswith("Sortyard\nCopyright 2026 NONCE LOGIC LLC\n")
        notice = _flat(raw)
        assert NOTICE_TEXT in notice
        for phrase in (
            "licensed under the Apache License, Version 2.0; see LICENSE",
            "from commit c68a500d up to the commit that added this notice",
            "FSL-1.1-ALv2",
            "now also available under the Apache License, Version 2.0",
            "The spec/ directory stayed under the Apache License, Version 2.0 throughout",
            "before commit c68a500d",
            "remain available under it",
        ):
            assert phrase in notice, phrase
        assert not FSL_RESTRICTIONS.search(notice)


def _published_readme_carries_notice_and_says_open_source(
    distributions: dict[str, Distribution],
) -> None:
    for distribution in distributions.values():
        assert distribution.metadata["Description-Content-Type"] == "text/markdown"
        readme = distribution.metadata.get_payload()
        assert isinstance(readme, str)
        assert "## Licence" in readme
        section = readme.split("## Licence", 1)[1].split("\n## ", 1)[0]
        assert NOTICE_TEXT in _flat(section)
        assert "open-source delivery harness" in readme
        assert not FSL_RESTRICTIONS.search(readme)


def test_checkout_licence_configuration() -> None:
    """Supplementary configuration guard; distribution tests establish shipped contents."""
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    assert project["license"] == "Apache-2.0"
    assert set(project["license-files"]) == LICENCE_FILES
    assert not FSL_RESTRICTIONS.search(project["description"])
    assert not FSL_RESTRICTIONS.search((ROOT / "AGENTS.md").read_text())
    for retired in RETIRED_LICENCE_FILES:
        assert not (ROOT / retired).exists(), retired
    copied = re.search(r"^COPY pyproject\.toml .*$", (ROOT / "Dockerfile").read_text(), re.M)
    assert copied is not None
    assert set(copied.group(0).split()) >= LICENCE_FILES
    assert not RETIRED_LICENCE_FILES & set(copied.group(0).split())


def test_the_sdist_and_the_wheel_built_from_it_publish_the_apache_terms_and_licence_files(
    tmp_path: pathlib.Path,
) -> None:
    """One build, one test: each check below runs on both distributions (I103: the build was
    made again on every parallel worker that ran one of the checks)."""
    distributions = build_distributions(tmp_path)
    for check in (
        _distribution_publishes_apache_metadata_and_all_licence_files,
        _license_is_the_exact_apache_text,
        _notice_states_the_licence_and_the_relicensed_versions,
        _published_readme_carries_notice_and_says_open_source,
    ):
        check(distributions)
