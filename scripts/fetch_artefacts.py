"""Put a trained model inside a container, and prove it is the one that was meant.

    python scripts/fetch_artefacts.py --pack                     # build the archive to upload
    python scripts/fetch_artefacts.py --url URL --sha256 HASH    # fetch it during a build

`artifacts/` is not in the repository and should not be: `.gitignore` says so, and the
reason it says so is that loading a `.joblib` executes whatever is inside it. A checkout is
therefore a checkout with no model in it, and a container built from one has nothing to
predict with — `ModelService.live` raises, and the admin pages say so honestly.

So the model travels separately, as one archive rather than three loose files. One archive
means one hash, and one hash means `registry.json` and the artefact it points at cannot
arrive from different builds — a promotion recorded against bytes that were never shipped
is exactly the drift this project keeps a registry to avoid.

**The hash is checked before anything is extracted, and the archive is deleted if it does
not match.** The alternative — unpack first, verify after — has already written a file that
somebody's next command might load, and the file being verified is one that runs code when
it is read. There is no safe order other than this one.

The member checks after that are belt and braces. A verified archive cannot contain a
surprise, because the hash pins every byte; they are there for the build where somebody
pasted the wrong hash next to the right URL, which is the mistake a human actually makes.
"""

from __future__ import annotations

import argparse
import hashlib
import shutil
import sys
import tarfile
import tempfile
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
ARTEFACTS = REPO_ROOT / "artifacts"

#: Where `--pack` writes. Gitignored, because the archive is a build input and not a source.
DIST = REPO_ROOT / "dist"

#: The file whose presence means an artefacts directory is already populated.
REGISTRY_NAME = "registry.json"

READ_SIZE = 1 << 20

#: Plain HTTP would let anyone on the path serve different bytes, and while the hash would
#: catch that, an error at the end of a download is a worse answer than never starting it.
ALLOWED_SCHEMES = ("https://",)


class ArtefactError(RuntimeError):
    """The archive is not the one that was asked for, or is not safe to unpack."""


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(READ_SIZE), b""):
            digest.update(chunk)
    return digest.hexdigest()


def pack(source: Path, into: Path) -> Path:
    """Archive an artefacts directory, returning the file written.

    Deterministic ordering, so packing the same directory twice gives the same listing.
    The bytes still differ between runs because gzip records a timestamp, which is why the
    hash is printed by the caller rather than committed anywhere.
    """
    if not (source / REGISTRY_NAME).is_file():
        raise ArtefactError(f"{source}/{REGISTRY_NAME} is missing, so there is nothing to pack.")

    into.mkdir(parents=True, exist_ok=True)
    archive = into / "chainsight-artefacts.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        for member in sorted(source.iterdir()):
            if member.is_file():
                tar.add(member, arcname=member.name)
    return archive


def checked_members(tar: tarfile.TarFile) -> list[tarfile.TarInfo]:
    """Every member, once each has been shown to write inside the directory it is given.

    Rejects rather than skips. An archive holding something that wants to escape is not an
    archive to take the good half of.
    """
    members: list[tarfile.TarInfo] = []
    for member in tar.getmembers():
        name = member.name
        if not member.isfile():
            raise ArtefactError(f"{name}: only regular files belong in this archive.")
        if name.startswith("/") or ".." in Path(name).parts or Path(name).is_absolute():
            raise ArtefactError(f"{name}: refuses to write outside the target directory.")
        members.append(member)
    return members


def extract(archive: Path, into: Path) -> list[str]:
    """Unpack a verified archive, returning the names written."""
    into.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive, "r:gz") as tar:
        members = checked_members(tar)
        tar.extractall(into, members=members)
    return [member.name for member in members]


def download(url: str, into: Path) -> Path:
    """Fetch the archive to a temporary file. Nothing is verified here; the caller does it."""
    if not url.startswith(ALLOWED_SCHEMES):
        raise ArtefactError(f"{url}: only https is fetched from.")

    into.mkdir(parents=True, exist_ok=True)
    target = into / "download.tar.gz"
    with urllib.request.urlopen(url) as response, target.open("wb") as handle:
        shutil.copyfileobj(response, handle)
    return target


def unpack(archive: Path, expected: str, into: Path) -> list[str]:
    """Check the hash, then unpack. Nothing is written when the two disagree.

    Split out from `install` so that the order — hash first, disk second — is a property a
    test can hold a real archive against, rather than one that only exists inside a
    function that also needs the network.
    """
    actual = sha256_of(archive)
    if actual != expected.strip().lower():
        raise ArtefactError(
            f"sha256 is {actual}, and {expected.strip().lower()} was expected. "
            "Nothing was unpacked. Either the archive was replaced or the hash beside the "
            "URL is stale; both are worth finding out about before a model that executes "
            "on load is written to disk."
        )
    return extract(archive, into)


def install(url: str, expected: str, into: Path) -> list[str]:
    """Download, verify, and unpack — in that order, and stopping at the first failure."""
    with tempfile.TemporaryDirectory() as scratch:
        return unpack(download(url, Path(scratch)), expected, into)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pack", action="store_true", help="build the archive to upload")
    parser.add_argument("--url", default="", help="where the archive is published")
    parser.add_argument("--sha256", default="", help="what its sha256 must be")
    parser.add_argument("--into", type=Path, default=ARTEFACTS, help="where to unpack it")
    parser.add_argument("--from", dest="source", type=Path, default=ARTEFACTS, help="what to pack")
    parser.add_argument("--force", action="store_true", help="unpack over a populated directory")
    args = parser.parse_args(argv)

    try:
        if args.pack:
            archive = pack(args.source, DIST)
            print(f"{archive.relative_to(REPO_ROOT)}  {archive.stat().st_size:,} bytes")
            print(f"sha256  {sha256_of(archive)}")
            return 0

        # An image built without an archive is a legitimate thing to build: the application
        # starts, every page renders, and the admin pages say no model has been promoted.
        # Failing the build here would make the missing model a mystery instead of a message.
        if not args.url or not args.sha256:
            print("no artefacts URL and hash given; the image will ship without a model.")
            return 0

        if (args.into / REGISTRY_NAME).is_file() and not args.force:
            print(f"{args.into}/{REGISTRY_NAME} is already here; pass --force to replace it.")
            return 0

        for name in install(args.url, args.sha256, args.into):
            print(f"unpacked {name}")
        return 0
    except ArtefactError as refused:
        print(refused, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
