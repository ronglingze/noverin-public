"""Explicit Docker endpoint selection for evaluation CLI and Python SDK."""
import os
import subprocess
from contextlib import contextmanager


def add_docker_arguments(parser):
    parser.add_argument("--docker-mode", choices=["local", "remote"], default="local")
    parser.add_argument("--docker-context", help="SSH Docker context for remote mode")


def _docker_output(*arguments: str) -> str:
    try:
        return subprocess.check_output(["docker", *arguments], text=True, timeout=30).strip()
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError(f"Docker preflight failed ({' '.join(arguments[:2])})") from exc


@contextmanager
def docker_target(args):
    mode = getattr(args, "docker_mode", "local")
    context = getattr(args, "docker_context", None)
    if mode == "remote" and not context:
        raise ValueError("Remote mode requires --docker-context")
    if mode == "local" and context:
        raise ValueError("--docker-context requires remote mode")
    local_context = os.environ.get("DOCKER_CONTEXT")
    endpoint = os.environ.get("DOCKER_HOST") if mode == "local" and not local_context else None
    if not endpoint:
        name = context or local_context or _docker_output("context", "show")
        endpoint = _docker_output("context", "inspect", name, "--format", "{{.Endpoints.docker.Host}}")
    if mode == "remote" and not endpoint.startswith("ssh://"):
        raise ValueError("Remote Docker requires an SSH endpoint")
    if mode == "local" and not endpoint.startswith(("unix://", "npipe://")):
        raise ValueError("Local mode requires a local Docker endpoint")
    keys = ("DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH")
    old = {key: os.environ.pop(key, None) for key in keys}
    try:
        os.environ["DOCKER_HOST"] = endpoint
        if _docker_output("info", "--format", "{{.OSType}}") != "linux":
            raise ValueError("SWE-bench requires a Linux Docker engine")
        yield
    finally:
        for key, value in old.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
