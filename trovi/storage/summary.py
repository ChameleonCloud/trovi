import json
import re
import tarfile
import tempfile
import zipfile
import zlib
from functools import partial
from itertools import islice
from logging import getLogger
from pathlib import PurePosixPath
from typing import IO, Callable, Iterable, Optional
from urllib.parse import urlparse

import requests
from django.conf import settings

from trovi.models import ArtifactVersion, ArtifactVersionSummary
from trovi.storage.backends import get_backend
from util.urn import parse_contents_urn

LOG = getLogger(__name__)

SKIPPED_DIRS = {".git", "__MACOSX", ".ipynb_checkpoints"}
EXCERPT_SUFFIXES = {".sh", ".py", ".yaml", ".yml"}
EXCERPT_NAMES = {"Makefile", "requirements.txt"}
# Credentials authors leave in artifacts, like Chameleon's app-cred-*-openrc.sh,
# which shouldn't be sent to the LLM provider
SECRET_NAMES = {".env", "clouds.yaml", "clouds.yml", "secure.yaml"}
SECRET_VALUES = re.compile(
    r"((?:PASSWORD|SECRET|TOKEN|API_KEY)\w*[\"'\]]*\s*[=:]\s*)\S+", re.IGNORECASE
)
EXCERPT_CHARS = 4096
PROMPT_EXCERPT_CHARS = 40960
PROMPT_MAX_FILES = 500
# http contents URNs are set by users, so they're only downloaded from these hosts,
# where crawled artifacts' archives are, to keep Trovi from requesting internal
# services. The other backends build their URLs from fixed hosts.
HTTP_HOSTS = {"zenodo.org"}

SYSTEM_PROMPT = (
    "You summarize research artifacts shared on Chameleon Cloud's Trovi, for users "
    "deciding whether to launch one. Given an artifact's metadata from its "
    "authors, its launch options, its file listing and excerpts of its key files, "
    "write a Markdown summary in under 150 words: one or two sentences on what the "
    "experiment does and what launching it does, then a bulleted list under "
    "**Entry points** naming its main notebooks or scripts in `code` with what "
    "each does, then a bulleted list under **Uses** of the tools, software or "
    "hardware it needs. Launching only does what its launch options say, like "
    "opening the files in JupyterLab, so don't describe what the code would deploy "
    "as happening on launch. If it has no launch options, say so. The authors' "
    "description is shown next to the summary, so use it for context but describe "
    "what the files contain instead of restating it. Only state what the files or "
    "metadata show. Don't use headings, links or images, and don't name any people."
)

# What each environment setup type does, matching the artifact page
LAUNCH_TYPES = {
    "jupyterhub": "Launch on Chameleon: opens the files in JupyterLab on Chameleon",
    "source_code": "Launch on Chameleon: opens the files in JupyterLab on Chameleon",
    "single_node": "Bare Metal Launch: reserves a Chameleon bare metal node, boots "
    "it, and copies the files onto it",
    "image": "Disk image users can boot on Chameleon, listed apart from launching",
    "heat_template": "Heat template users can deploy on Chameleon, listed apart "
    "from launching",
}

# (path, size, excerpt)
Entry = tuple[str, int, Optional[str]]
# (path, size, open)
Member = tuple[str, int, Callable[[], IO[bytes]]]


class Unavailable(Exception):
    """The contents can't be summarized, and trying again won't change that"""


def summarize(version: ArtifactVersion):
    """
    Fills in a version's summary from its archived contents. Its files are only
    sent to the LLM provider if the artifact is public or its authors agreed.
    """
    summary = version.summary
    summary.error = ""
    try:
        with tempfile.TemporaryFile() as f:
            download(version, f)
            entries = strip_root(list_archive(f))
        summary.files = sorted(
            [path, size]
            for path, size, _ in entries[: settings.TROVI_SUMMARY_MAX_FILES]
        )
        summary.truncated = len(entries) > settings.TROVI_SUMMARY_MAX_FILES
        if entries and summary.may_describe():
            summary.description = describe(version, entries)
        summary.status = ArtifactVersionSummary.Status.READY
    except (Unavailable, zipfile.BadZipFile, tarfile.TarError) as e:
        summary.status = ArtifactVersionSummary.Status.UNAVAILABLE
        summary.error = str(e)
    except Exception as e:
        LOG.exception(
            f"Could not summarize version {version.slug} of artifact "
            f"{version.artifact_id}"
        )
        summary.status = ArtifactVersionSummary.Status.FAILED
        summary.error = f"{type(e).__name__}: {e}"
    # Leaves the authors' choices alone, since they can make them while this runs
    summary.save(
        update_fields=[
            "status",
            "error",
            "files",
            "truncated",
            "description",
            "updated_at",
        ]
    )


def download(version: ArtifactVersion, f: IO[bytes]):
    """Writes a version's contents to f"""
    urn = parse_contents_urn(version.contents_urn)
    backend = get_backend(urn["provider"], content_id=urn["id"])
    link = backend.get_temporary_download_url()
    if not link:
        raise Unavailable("These contents can't be downloaded over HTTP")
    host = urlparse(link.url).hostname
    if urn["provider"] == "http" and host not in HTTP_HOSTS:
        raise Unavailable(f"Contents hosted at {host} aren't summarized")
    limit = settings.TROVI_SUMMARY_MAX_ARCHIVE_BYTES
    with requests.request(
        link.method, link.url, headers=link.headers, stream=True, timeout=60
    ) as response:
        response.raise_for_status()
        if int(response.headers.get("Content-Length") or 0) > limit:
            raise Unavailable(f"The archive is larger than {limit} bytes")
        for chunk in response.iter_content(chunk_size=1024**2):
            if f.tell() + len(chunk) > limit:
                raise Unavailable(f"The archive is larger than {limit} bytes")
            f.write(chunk)


def list_archive(f: IO[bytes]) -> list[Entry]:
    """Lists the files in a tar or zip archive"""
    limit = settings.TROVI_SUMMARY_MAX_MEMBERS
    too_many = Unavailable(f"The archive has more than {limit} files")
    f.seek(0)
    # Checked before zip, since is_zipfile accepts a tar whose last member is a zip
    if tarfile.is_tarfile(f):
        with tarfile.open(fileobj=f) as archive:
            members = list(islice(archive, limit + 1))
            if len(members) > limit:
                raise too_many
            return read_members(
                (i.name, i.size, partial(archive.extractfile, i))
                for i in members
                if i.isfile()
            )
    f.seek(0)
    if zipfile.is_zipfile(f):
        # ZipFile reads every entry when opened, so the count is checked first
        if zipfile._EndRecData(f)[zipfile._ECD_ENTRIES_TOTAL] > limit:
            raise too_many
        with zipfile.ZipFile(f) as archive:
            return read_members(
                (i.filename, i.file_size, partial(archive.open, i))
                for i in archive.infolist()
                if not i.is_dir()
            )
    raise Unavailable("The contents aren't a zip or tar archive")


def read_members(members: Iterable[Member]) -> list[Entry]:
    """
    Lists the members worth listing, then excerpts the ones the prompt has room
    for. Those are read in archive order, so a compressed tar is only
    decompressed once more.
    """
    listed = [
        (path, size, open_file)
        for path, size, open_file in members
        if not SKIPPED_DIRS.intersection(PurePosixPath(path).parts)
    ]
    chosen = set()
    budget = PROMPT_EXCERPT_CHARS
    for path, size, _ in sorted(
        (m for m in listed if excerptable(m[0], m[1])), key=excerpt_priority
    ):
        if budget <= 0:
            break
        chosen.add(path)
        budget -= min(size, EXCERPT_CHARS)
    return [
        (path, size, excerpt(path, open_file) if path in chosen else None)
        for path, size, open_file in listed
    ]


def excerptable(path: str, size: int) -> bool:
    """Whether a file likely explains what an artifact does and isn't credentials"""
    p = PurePosixPath(path)
    name = p.name.lower()
    if name in SECRET_NAMES or "openrc" in name:
        return False
    if p.suffix == ".ipynb":
        return size <= settings.TROVI_SUMMARY_MAX_NOTEBOOK_BYTES
    return (
        name.startswith("readme")
        or p.suffix in EXCERPT_SUFFIXES
        or p.name in EXCERPT_NAMES
    )


def excerpt(path: str, open_file: Callable[[], IO[bytes]]) -> Optional[str]:
    """Reads the start of a file, leaving out credentials"""
    try:
        with open_file() as f:
            text = (
                notebook_sources(f)
                if path.endswith(".ipynb")
                else f.read(EXCERPT_CHARS).decode(errors="replace")
            )
    # A corrupt or encrypted file, or a malformed notebook, is listed without one
    except (
        OSError,
        RuntimeError,
        EOFError,
        ValueError,
        KeyError,
        TypeError,
        zipfile.BadZipFile,
        tarfile.TarError,
        zlib.error,
    ):
        return None
    return SECRET_VALUES.sub(r"\1<redacted>", text[:EXCERPT_CHARS])


def notebook_sources(f: IO[bytes]) -> str:
    """A notebook's text and code, without outputs, which are mostly base64 images"""
    return "\n\n".join(
        "".join(cell["source"])
        for cell in json.load(f)["cells"]
        if cell["cell_type"] in ("markdown", "code")
    )


def strip_root(entries: list[Entry]) -> list[Entry]:
    """
    Strips the directories everything is inside, like GitHub's repo-<sha>/ or an
    uploader's home/<user>/work/, and sorts top-level files first, so a truncated
    listing still shows the layout
    """
    entries = [(PurePosixPath(path).parts, size, text) for path, size, text in entries]
    while len({parts[0] for parts, _, _ in entries}) == 1 and all(
        len(parts) > 1 for parts, _, _ in entries
    ):
        entries = [(parts[1:], size, text) for parts, size, text in entries]
    return [
        ("/".join(parts), size, text)
        for parts, size, text in sorted(entries, key=lambda e: (len(e[0]), e[0]))
    ]


def excerpt_priority(entry: Entry | Member) -> tuple[int, int]:
    """READMEs first, then notebooks, then anything else, shallowest first"""
    path = PurePosixPath(entry[0])
    if path.name.lower().startswith("readme"):
        kind = 0
    elif path.suffix == ".ipynb":
        kind = 1
    else:
        kind = 2
    return kind, len(path.parts)


def describe(version: ArtifactVersion, entries: list[Entry]) -> str:
    """Asks the LLM what an artifact does, from its metadata, files and excerpts"""
    artifact = version.artifact
    launch_options = [
        f"- {LAUNCH_TYPES.get(s.type, s.type)}"
        + (f" ({s.label})" if s.label else "")
        + (f": {json.dumps(s.arguments)[:EXCERPT_CHARS]}" if s.arguments else "")
        for s in version.setupSteps.all()
    ]
    prompt = [
        f"Title: {artifact.title}",
        f"Short description: {artifact.short_description}",
        f"Tags: {', '.join(artifact.tags.values_list('tag', flat=True))}",
        f"Description:\n{(artifact.long_description or '')[:EXCERPT_CHARS]}",
        "\nLaunch options:",
        *(launch_options or ["None"]),
        "\nFiles:",
        *(path for path, _, _ in entries[:PROMPT_MAX_FILES]),
    ]
    budget = PROMPT_EXCERPT_CHARS
    for path, _, text in sorted((e for e in entries if e[2]), key=excerpt_priority):
        if budget <= 0:
            break
        prompt.append(f"\n--- {path} ---\n{text[:budget]}")
        budget -= len(text)
    response = requests.post(
        f"{settings.OPENAI_API_BASE_URL.rstrip('/')}/chat/completions",
        headers={"Authorization": f"Bearer {settings.OPENAI_API_KEY}"},
        json={
            "model": settings.OPENAI_MODEL_NAME,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": "\n".join(prompt)},
            ],
        },
        timeout=120,
    )
    if not response.ok:
        raise requests.HTTPError(
            f"The LLM responded {response.status_code}: {response.text[:500]}"
        )
    description = (response.json()["choices"][0]["message"]["content"] or "").strip()
    if not description:
        raise ValueError("The LLM returned an empty description")
    return description
