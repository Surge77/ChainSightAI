"""Packing an artefacts directory, and refusing an archive that is not the one asked for.

No test here reaches the network. `install` is the only function that does, and it is
exercised by handing it an archive that is already on disk through the one seam that
matters — the hash check, which runs before anything is written.

The traversal tests build their archives by hand. A tar member whose name escapes the
target is not something `pack` can produce, which is exactly why the check has to be tested
against something else: the archive this code guards against is one somebody else wrote.
"""

from __future__ import annotations

import tarfile
from pathlib import Path

import pytest
from fetch_artefacts import (
    REGISTRY_NAME,
    ArtefactError,
    checked_members,
    extract,
    install,
    pack,
    sha256_of,
    unpack,
)


@pytest.fixture
def artefacts(tmp_path: Path) -> Path:
    """A directory shaped like a real one: a registry, a manifest, and an artefact."""
    directory = tmp_path / "artifacts"
    directory.mkdir()
    (directory / REGISTRY_NAME).write_text('{"current": 1, "versions": []}', encoding="utf-8")
    (directory / "a-model.json").write_text('{"model_name": "a model"}', encoding="utf-8")
    (directory / "a-model.joblib").write_bytes(b"not really a model, but it is bytes")
    return directory


class TestPacking:
    def test_the_archive_holds_every_file_in_the_directory(
        self, artefacts: Path, tmp_path: Path
    ) -> None:
        archive = pack(artefacts, tmp_path / "dist")
        with tarfile.open(archive, "r:gz") as tar:
            assert sorted(tar.getnames()) == ["a-model.joblib", "a-model.json", REGISTRY_NAME]

    def test_names_are_flat_so_unpacking_cannot_nest_a_directory(
        self, artefacts: Path, tmp_path: Path
    ) -> None:
        archive = pack(artefacts, tmp_path / "dist")
        with tarfile.open(archive, "r:gz") as tar:
            assert all("/" not in name for name in tar.getnames())

    def test_a_directory_with_no_registry_is_refused(self, tmp_path: Path) -> None:
        """An archive without one unpacks into a directory the application will still call
        empty, which is a build that looks like it worked and a Space that says otherwise.
        """
        empty = tmp_path / "nothing"
        empty.mkdir()
        with pytest.raises(ArtefactError, match=REGISTRY_NAME):
            pack(empty, tmp_path / "dist")

    def test_packing_then_extracting_returns_the_same_bytes(
        self, artefacts: Path, tmp_path: Path
    ) -> None:
        archive = pack(artefacts, tmp_path / "dist")
        restored = tmp_path / "restored"
        extract(archive, restored)
        assert (restored / "a-model.joblib").read_bytes() == (
            artefacts / "a-model.joblib"
        ).read_bytes()


class TestTheHashIsCheckedFirst:
    def test_a_matching_hash_unpacks(self, artefacts: Path, tmp_path: Path) -> None:
        archive = pack(artefacts, tmp_path / "dist")
        names = unpack(archive, sha256_of(archive), tmp_path / "into")
        assert sorted(names) == ["a-model.joblib", "a-model.json", REGISTRY_NAME]

    def test_a_wrong_hash_writes_nothing(self, artefacts: Path, tmp_path: Path) -> None:
        """Not merely "raises": the directory is never created, because the check runs
        before the first write rather than alongside it.
        """
        archive = pack(artefacts, tmp_path / "dist")
        into = tmp_path / "into"
        with pytest.raises(ArtefactError, match="sha256"):
            unpack(archive, "0" * 64, into)
        assert not into.exists()

    def test_the_hash_is_compared_case_insensitively(self, artefacts: Path, tmp_path: Path) -> None:
        archive = pack(artefacts, tmp_path / "dist")
        assert unpack(archive, sha256_of(archive).upper(), tmp_path / "into")


class TestMembersThatWantToEscape:
    def _archive(self, tmp_path: Path, build: object) -> Path:
        archive = tmp_path / "hostile.tar.gz"
        with tarfile.open(archive, "w:gz") as tar:
            build(tar)  # type: ignore[operator]
        return archive

    def _refuses(self, tmp_path: Path, build: object) -> None:
        with (
            tarfile.open(self._archive(tmp_path, build), "r:gz") as tar,
            pytest.raises(ArtefactError),
        ):
            checked_members(tar)

    def test_a_parent_directory_in_the_name_is_refused(self, tmp_path: Path) -> None:
        payload = tmp_path / "payload"
        payload.write_bytes(b"somewhere else")

        def build(tar: tarfile.TarFile) -> None:
            tar.add(payload, arcname="../escaped.joblib")

        self._refuses(tmp_path, build)

    def test_an_absolute_name_is_refused(self, tmp_path: Path) -> None:
        """Written through `TarInfo` rather than `add`, because `add` quietly strips the
        leading separator — so an archive that keeps one did not come from this script.
        """

        def build(tar: tarfile.TarFile) -> None:
            tar.addfile(tarfile.TarInfo("/etc/chainsight.joblib"))

        self._refuses(tmp_path, build)

    def test_a_symlink_is_refused_rather_than_followed(self, tmp_path: Path) -> None:
        """A link named `registry.json` pointing anywhere else turns the next write into a
        write somewhere nobody asked for.
        """

        def build(tar: tarfile.TarFile) -> None:
            link = tarfile.TarInfo(REGISTRY_NAME)
            link.type = tarfile.SYMTYPE
            link.linkname = "/etc/passwd"
            tar.addfile(link)

        self._refuses(tmp_path, build)

    def test_a_directory_member_is_refused(self, tmp_path: Path) -> None:
        """`pack` writes a flat archive, so a directory in one means it came from elsewhere."""

        def build(tar: tarfile.TarFile) -> None:
            nested = tarfile.TarInfo("nested")
            nested.type = tarfile.DIRTYPE
            tar.addfile(nested)

        self._refuses(tmp_path, build)


class TestTheScheme:
    def test_a_plain_http_url_is_refused_before_anything_is_fetched(self, tmp_path: Path) -> None:
        with pytest.raises(ArtefactError, match="https"):
            install("http://example.invalid/artefacts.tar.gz", "0" * 64, tmp_path / "into")
