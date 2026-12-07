"""Download contest attachments into a DOMjudge-style samples archive."""

import io
import os
import re
import shutil
import stat
import tempfile
import zipfile
from pathlib import Path, PurePosixPath
from urllib.parse import urlencode, urlparse

import requests

from .client import QojError
from .curl_adapter import MAX_DOWNLOAD_BYTES

MAX_FILES = 1000
MAX_BYTES = 512 * 1024 * 1024
CHUNK_BYTES = 1024 * 1024


def attachment_files(data, *, directory=None):
    try:
        archive = zipfile.ZipFile(io.BytesIO(data) if isinstance(data, bytes) else data)
    except zipfile.BadZipFile as exc:
        raise QojError("Attachment is not a ZIP archive") from exc
    files = {}
    with archive:
        infos = archive.infolist()
        if len(infos) > MAX_FILES or sum(info.file_size for info in infos) > MAX_BYTES:
            raise QojError("Attachment exceeds safe extraction limits")
        for index, info in enumerate(infos):
            if info.is_dir():
                continue
            name = info.orig_filename
            path = PurePosixPath(name)
            mode = info.external_attr >> 16
            if ("\\" in name or ":" in name or any(ord(char) < 32 for char in name)
                    or path.is_absolute() or ".." in path.parts
                    or stat.S_ISLNK(mode) or name in files):
                raise QojError("Attachment contains unsafe or duplicate paths")
            if directory is None:
                files[name] = archive.read(info)
            else:
                target = directory / str(index)
                with archive.open(info) as source, target.open("xb") as output:
                    shutil.copyfileobj(source, output, CHUNK_BYTES)
                files[name] = target
    return files


def natural_key(name):
    return [int(part) if part.isdigit() else part.lower() for part in re.split(r"(\d+)", name)]


def organize(files):
    inputs = {name[:-3]: content for name, content in files.items() if name.lower().endswith(".in")}
    answers = {name[:-4]: content for name, content in files.items() if name.lower().endswith(".ans")}
    samples = {}
    for index, stem in enumerate(sorted(inputs, key=natural_key), 1):
        samples[f"{index}.in"] = inputs[stem]
        if stem in answers:
            samples[f"{index}.ans"] = answers[stem]
    paired = set(inputs) == set(answers)
    extra_files = [name for name in files if not name.lower().endswith((".in", ".ans"))]
    special = not inputs or not paired or bool(extra_files)
    return samples, special, len(inputs), sum(stem in answers for stem in inputs)


def fetch_attachment(client, query, destination):
    for attempt in range(2):
        try:
            with client.get("/download.php?" + query, allow_404=True, stream=True) as response:
                if urlparse(response.url).path.startswith("/login"):
                    raise QojError("Login required or session expired; run qoj login")
                if response.status_code == 404:
                    return False
                if response.status_code != 200:
                    raise QojError(f"Unexpected attachment response HTTP {response.status_code}")
                size = 0
                with destination.open("wb") as output:
                    for chunk in response.iter_content(CHUNK_BYTES):
                        size += len(chunk)
                        if size > MAX_DOWNLOAD_BYTES:
                            raise QojError("Attachment exceeds download size limit")
                        output.write(chunk)
                return True
        except (requests.exceptions.ChunkedEncodingError, requests.Timeout, requests.ConnectionError) as exc:
            if attempt or isinstance(exc, requests.exceptions.SSLError):
                raise QojError(f"Attachment download interrupted: {type(exc).__name__}") from exc


def download(client, contest, workspace=None):
    if workspace is None:
        with tempfile.TemporaryDirectory(prefix="qoj-samples-") as directory:
            samples, extras, warnings = download(client, contest, Path(directory))
            return ({name: path.read_bytes() for name, path in samples.items()},
                    {name: path.read_bytes() for name, path in extras.items()}, warnings)
    samples, extras, warnings = {}, {}, []
    for label, problem in contest["problems"].items():
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9]*", label) or not str(problem["id"]).isdigit():
            raise QojError("Invalid problem mapping in contest configuration")
        query = urlencode({"type": "problem", "id": problem["id"], "contest_id": contest["id"]})
        directory = workspace / label
        directory.mkdir()
        archive_path = directory / "attachment"
        try:
            found = fetch_attachment(client, query, archive_path)
        except QojError as exc:
            raise QojError(f"{label}: {exc}") from exc
        if not found:
            warnings.append(f"{label}: no attachment (HTTP 404)")
            continue
        if not zipfile.is_zipfile(archive_path):
            with archive_path.open("rb") as stream:
                prefix = stream.read(4096).lstrip().lower()
            if prefix.startswith((b"<!doctype html", b"<html")):
                raise QojError(f"{label}: site returned HTML instead of an attachment")
            if prefix.startswith(b"pk"):
                raise QojError(f"{label}: invalid or incomplete ZIP attachment")
            extras[f"attachment-extras/problem-{label}/attachment.bin"] = archive_path
            warnings.append(f"{label}: non-ZIP attachment saved as extra")
            continue
        try:
            files = attachment_files(archive_path, directory=directory)
            organized, special, count, pairs = organize(files)
        except (OSError, RuntimeError, zipfile.BadZipFile, QojError) as exc:
            raise QojError(f"{label}: invalid attachment: {exc}") from exc
        archive_path.unlink()
        for name, content in organized.items():
            samples[f"samples-{label}/{name}"] = content
        if special:
            for name, content in files.items():
                extras[f"attachment-extras/problem-{label}/{name}"] = content
            warnings.append(f"{label}: {count} inputs, {pairs} paired answers; extra or incomplete attachment")
        print(f"{label}: {count} inputs, {pairs} answers")
    return samples, extras, warnings


def zip_bytes(files):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return output.getvalue()


def write_archives(output, samples, extras, force=False):
    if not samples:
        raise QojError("No sample inputs found; no samples.zip was written")
    output = Path(output)
    if not output.is_dir():
        raise QojError(f"Output directory does not exist: {output}")
    targets = [(output / "samples.zip", samples)]
    if extras:
        targets.append((output / "attachment-extras.zip", extras))
    for path, _ in targets:
        if path.exists() and not force:
            raise QojError(f"{path} already exists; use --force to replace it")
    with tempfile.TemporaryDirectory(dir=output, prefix=".qoj-samples-") as directory:
        staging = Path(directory)
        for path, files in targets:
            with zipfile.ZipFile(staging / path.name, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                for name, data in files.items():
                    if isinstance(data, Path):
                        archive.write(data, name)
                    else:
                        archive.writestr(name, data)
        for path, _ in targets:
            if force:
                os.replace(staging / path.name, path)
            else:
                target = path.open("xb")
                try:
                    with target, (staging / path.name).open("rb") as source:
                        shutil.copyfileobj(source, target, CHUNK_BYTES)
                except BaseException:
                    path.unlink()
                    raise
    return [path for path, _ in targets]
