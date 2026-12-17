"""Prepare pinned upstream tools on the host before benchmark execution."""
from __future__ import annotations

import gzip
import hashlib
import os
import re
import shutil
import io
import subprocess
import tarfile
import tempfile
from pathlib import Path, PureWindowsPath
from urllib.request import urlopen

from ..harness.security.docker import DockerEnvironment
from ..harness.tools.workspace_files import PI_PACKAGE, PI_VERSION
from .adapter import evaluation_root

VERSION = "15.1.0"
ARCHIVE = f"ripgrep-{VERSION}-x86_64-unknown-linux-musl"
URL = f"https://github.com/BurntSushi/ripgrep/releases/download/{VERSION}/{ARCHIVE}.tar.gz"
SHA256 = "1c9297be4a084eea7ecaedf93eb03d058d6faae29bbc57ecdaf5063921491599"
MAX_ARCHIVE = 8 * 1024 * 1024


def cached_ripgrep() -> Path:
    cache = evaluation_root() / ".tools"
    cache.mkdir(parents=True, exist_ok=True)
    archive = cache / (ARCHIVE + ".tar.gz")
    data = archive.read_bytes() if archive.is_file() and archive.stat().st_size <= MAX_ARCHIVE else b""
    if hashlib.sha256(data).hexdigest() != SHA256:
        # Network access is confined to trusted host setup, before model execution.
        with urlopen(URL, timeout=60) as response:
            data = response.read(MAX_ARCHIVE + 1)
        if hashlib.sha256(data).hexdigest() != SHA256:
            raise RuntimeError("Upstream ripgrep archive checksum mismatch")
        with tempfile.NamedTemporaryFile(dir=cache, delete=False) as output:
            output.write(data)
            temporary = Path(output.name)
        try:
            temporary.replace(archive)
        finally:
            temporary.unlink(missing_ok=True)

    # Extract only the expected binary from a verified archive.
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as source:
        member = source.getmember(ARCHIVE + "/rg")
        if not member.isfile() or member.size > 32 * 1024 * 1024:
            raise RuntimeError("Invalid ripgrep binary in archive")
        stream = source.extractfile(member)
        if stream is None:
            raise RuntimeError("Missing ripgrep binary")
        with stream:
            payload = stream.read()
    binary = cache / (ARCHIVE + "-rg")
    if not binary.is_file() or binary.is_symlink() or binary.read_bytes() != payload:
        with tempfile.NamedTemporaryFile(dir=cache, delete=False) as output:
            output.write(payload)
            temporary = Path(output.name)
        try:
            temporary.chmod(0o755)
            temporary.replace(binary)
        finally:
            temporary.unlink(missing_ok=True)
    binary.chmod(0o755)
    return binary


def provision_ripgrep(environment: DockerEnvironment) -> None:
    binary = cached_ripgrep()
    if cache := os.environ.get("NOVERIN_WINDOWS_TOOL_CACHE"):
        install_windows_tool(
            environment, os.environ.get("DOCKER_HOST", ""), cache, binary,
            ["sh", "-c", "cat > /usr/local/bin/rg && chmod 755 /usr/local/bin/rg"],
        )
        return
    subprocess.run(
        ["docker", "cp", str(binary), environment.name + ":/usr/local/bin/rg"],
        capture_output=True, check=True, timeout=30,
    )

PI_ROOT = "/opt/noverin-tools"
PI_NODE_VERSION = "22.19.0"
PI_IMAGE = f"noverin:pi-tools-{PI_VERSION}-node{PI_NODE_VERSION}"


def cached_pi_tools() -> Path:
    """Cache a linux/amd64 tar bundle, preserving npm symlinks on every host."""
    cache = evaluation_root() / ".tools"
    cache.mkdir(parents=True, exist_ok=True)
    archive = cache / f"pi-tools-{PI_VERSION}-node{PI_NODE_VERSION}-linux-amd64.tar"
    if archive.is_file() and not archive.is_symlink() and archive.stat().st_size > 0:
        return archive
    dockerfile = (
        f"FROM node:{PI_NODE_VERSION}-bookworm-slim\n"
        f"RUN npm install -g --prefix {PI_ROOT} {PI_PACKAGE}@{PI_VERSION} "
        f"&& cp /usr/local/bin/node {PI_ROOT}/bin/node\n"
    )
    subprocess.run(
        ["docker", "build", "--platform", "linux/amd64", "-t", PI_IMAGE, "-"],
        input=dockerfile, text=True, check=True, timeout=1800,
    )
    helper = subprocess.check_output(
        ["docker", "create", "--platform", "linux/amd64", PI_IMAGE],
        text=True, timeout=60,
    ).strip()
    try:
        with tempfile.NamedTemporaryFile(dir=cache, delete=False) as output:
            temporary = Path(output.name)
            try:
                subprocess.run(["docker", "cp", f"{helper}:{PI_ROOT}", "-"],
                               stdout=output, check=True, timeout=300)
            except BaseException:
                output.close()
                temporary.unlink(missing_ok=True)
                raise
        try:
            temporary.replace(archive)
        finally:
            temporary.unlink(missing_ok=True)
    finally:
        subprocess.run(["docker", "rm", "-f", helper], capture_output=True, timeout=30, check=False)
    return archive


def compressed_pi_tools(archive: Path) -> Path:
    """Cache a compressed transport bundle, preserving the original tar layout."""
    target = archive.with_suffix(".tar.gz")
    if (target.is_file() and not target.is_symlink() and target.stat().st_size > 0
            and target.stat().st_mtime_ns >= archive.stat().st_mtime_ns):
        return target
    with tempfile.NamedTemporaryFile(dir=archive.parent, delete=False) as output:
        temporary = Path(output.name)
        try:
            with archive.open("rb") as source, gzip.GzipFile(fileobj=output, mode="wb", compresslevel=1) as stream:
                shutil.copyfileobj(source, stream, length=1024 * 1024)
            output.close()
            temporary.replace(target)
        finally:
            temporary.unlink(missing_ok=True)
    return target


def provision_pi_tools(environment: DockerEnvironment) -> None:
    archive = cached_pi_tools()
    endpoint = os.environ.get("DOCKER_HOST", "")
    if cache := os.environ.get("NOVERIN_WINDOWS_TOOL_CACHE"):
        install_windows_tool(environment, endpoint, cache, compressed_pi_tools(archive),
                             ["tar", "-xzf", "-", "-C", "/opt", "--no-same-owner"])
    elif endpoint.startswith("ssh://"):
        # Trusted pre-agent setup. No new mounts, network access or image changes.
        with compressed_pi_tools(archive).open("rb") as bundle:
            subprocess.run(environment.command("tar -xzf - -C /opt --no-same-owner", activate=False),
                           stdin=bundle, capture_output=True, check=True, timeout=300)
    else:
        with archive.open("rb") as bundle:
            subprocess.run(["docker", "cp", "-", environment.name + ":/opt"],
                           stdin=bundle, capture_output=True, check=True, timeout=300)


def install_windows_tool(
    environment: DockerEnvironment, endpoint: str, cache: str, bundle: Path, command: list[str],
) -> None:
    """Install the verified, pre-staged bundle over the Windows-local Docker connection."""
    if not re.fullmatch(r"ssh://[A-Za-z0-9][A-Za-z0-9_.-]*", endpoint):
        raise ValueError("Windows tool cache requires an SSH Docker host alias")
    if not re.fullmatch(r"[A-Za-z]:[\\/][\w .\\/-]+", cache):
        raise ValueError("Expected an absolute Windows tool cache path")
    path = PureWindowsPath(cache) / bundle.name
    with bundle.open("rb") as source:
        digest = hashlib.file_digest(source, "sha256").hexdigest()
    script = (
        "import hashlib,subprocess,sys;"
        "f=open(sys.argv[1],'rb');"
        "hashlib.file_digest(f,'sha256').hexdigest()==sys.argv[2] or sys.exit('Tool cache checksum mismatch');"
        "f.seek(0);"
        f"subprocess.run(['docker','exec','-i',sys.argv[3],*{command!r}],"
        "stdin=f,check=True,timeout=120)"
    )
    subprocess.run(
        ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ControlPath=none",
         "-o", "ConnectTimeout=10", endpoint.removeprefix("ssh://"),
         f'python -c "{script}" "{path}" {digest} {environment.name}'],
        capture_output=True, check=True, timeout=150,
    )
