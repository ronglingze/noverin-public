"""Trusted OSWorld worker shipped over SSH. Runs only on the desktop host."""

import base64
import hashlib
import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

RELEASE_COMMIT = "3d778a3c9a34a079316f70df023b166700445792"
VM_IMAGE = "happysixd/osworld-docker@sha256:0e6497a9295647cf05bf2b2af522fdd79bdeba2737595259cab310a3bcf6baa9"
VM_LABEL = "org.noverin.osworld.vm"


def configure_model_defaults():
    """Reuse the Runner's configured model for the official scorer/simulator.

    Explicit OSWorld settings in the Windows Worker environment take priority.
    The runner API key is referenced by environment-variable name and is never
    written to run manifests or sent in Worker protocol messages.
    """
    provider = os.environ.get("NOVERIN_PROVIDER", "").lower()
    model = os.environ.get("NOVERIN_MODEL")
    base_url = os.environ.get("NOVERIN_BASE_URL")
    if not (model and base_url and os.environ.get("NOVERIN_API_KEY")):
        return
    osworld_provider = {
        "openai": "openai_compatible",
        "deepseek": "openai_compatible",
        "qwen": "openai_compatible",
        "anthropic": "anthropic",
    }.get(provider)
    if osworld_provider is None:
        return
    for prefix in ("OSWORLD_EVAL_MODEL", "OSWORLD_USER_SIM"):
        os.environ.setdefault(f"{prefix}_PROVIDER", osworld_provider)
        os.environ.setdefault(f"{prefix}_MODEL" if prefix.endswith("SIM") else f"{prefix}_NAME", model)
        os.environ.setdefault(f"{prefix}_API_KEY_ENV", "NOVERIN_API_KEY")
        os.environ.setdefault(f"{prefix}_BASE_URL", base_url)


def model_config_metadata():
    """Return reproducible, credential-free model configuration metadata."""
    def describe(prefix, model_key):
        provider = os.environ.get(f"{prefix}_PROVIDER")
        model = os.environ.get(model_key)
        base_url = os.environ.get(f"{prefix}_BASE_URL", "")
        api_key = os.environ.get(f"{prefix}_API_KEY")
        api_key_env = os.environ.get(f"{prefix}_API_KEY_ENV")
        credential_available = bool(api_key or (api_key_env and os.environ.get(api_key_env)))
        return {
            "provider": provider,
            "model": model,
            "base_url_sha256": hashlib.sha256(base_url.rstrip("/").encode()).hexdigest() if base_url else None,
            "temperature": os.environ.get(f"{prefix}_TEMPERATURE"),
            "max_output_tokens": os.environ.get(f"{prefix}_MAX_OUTPUT_TOKENS")
            or os.environ.get(f"{prefix}_MAX_TOKENS"),
            "credential_available": credential_available,
        }

    return {
        "official_evaluator": describe("OSWORLD_EVAL_MODEL", "OSWORLD_EVAL_MODEL_NAME"),
        "user_simulator": describe("OSWORLD_USER_SIM", "OSWORLD_USER_SIM_MODEL"),
    }


def remove_owned_containers(client, identity):
    for container in client.containers.list(all=True, filters={"label": f"{VM_LABEL}={identity}"}):
        if container.attrs["Config"]["Image"] == VM_IMAGE:
            print(f"Removing OSWorld VM {container.name}", file=sys.stderr, flush=True)
            container.remove(force=True)


def configure_website_loopback():
    """Resolve the VM-facing local website names to the Windows loopback."""
    if os.environ.get("OSWORLD_WEBSITE_LOOPBACK") != "1":
        return
    suffix = os.environ.get("WEBSITE_HOST_SUFFIX", "").lower()
    if not re.fullmatch(r"(?:[a-z0-9-]+\.)+[a-z0-9-]+", suffix):
        raise ValueError("OSWORLD_WEBSITE_LOOPBACK requires a valid WEBSITE_HOST_SUFFIX")
    resolve = socket.getaddrinfo

    def getaddrinfo(host, *args, **kwargs):
        if isinstance(host, str) and host.lower().rstrip(".").endswith("." + suffix):
            host = "127.0.0.1"
        return resolve(host, *args, **kwargs)

    socket.getaddrinfo = getaddrinfo
    existing = os.environ.get("no_proxy") or os.environ.get("NO_PROXY", "")
    bypass = ",".join(filter(None, (existing, "." + suffix)))
    os.environ["NO_PROXY"] = os.environ["no_proxy"] = bypass


def worker_timing(label, call, *args):
    """Timing goes to stderr, never to the JSON RPC stream."""
    started = time.perf_counter()
    prefix = f"[VM pid={os.getpid()}] {label}"
    print(f"{prefix} started", file=sys.stderr, flush=True)
    try:
        return call(*args)
    finally:
        print(f"{prefix} elapsed={time.perf_counter() - started:.3f}s", file=sys.stderr, flush=True)


def verified_step(env, action):
    """Keep the official step lifecycle and require a guest execution receipt."""
    if action in {"WAIT", "DONE", "FAIL"}:
        return env.step(action)
    controller = env.controller
    execute = controller.execute_python_command

    def checked(command):
        retries = controller.retry_times
        controller.retry_times = 1
        try:
            receipt = worker_timing("guest_execute", execute, command)
        finally:
            controller.retry_times = retries
        if not isinstance(receipt, dict) or receipt.get("returncode") != 0 or receipt.get("status") == "error":
            raise RuntimeError("Guest did not confirm successful PyAutoGUI execution")
        return receipt

    controller.execute_python_command = checked
    try:
        return env.step(action)
    finally:
        controller.execute_python_command = execute


def serve():
    protocol, sys.stdout = sys.stdout, sys.stderr
    env = task = phases = None
    vm_lock = docker_client = identity = None

    def observation(value):
        return base64.b64encode(value["screenshot"]).decode("ascii")

    def dispatch(method, args):
        nonlocal env, task, phases, vm_lock, docker_client, identity
        if method == "verify":
            vm, ids, offline = args
            if not Path(vm).is_file():
                raise ValueError("Missing existing OSWorld VM image")
            def git(*arguments):
                return subprocess.check_output(
                    ["git", "-c", f"safe.directory={Path.cwd().as_posix()}", *arguments],
                    text=True, timeout=15,
                ).strip()
            if git("rev-parse", "HEAD") != RELEASE_COMMIT:
                raise ValueError("OSWorld checkout does not match osworld-v2.1")
            git("diff", "--quiet", "HEAD", "--")
            index = "test_v2_offline_no_internet.json" if offline else "test_v2.json"
            population = json.loads(Path("evaluation_examples", index).read_text(encoding="utf-8"))["tasks"]
            if len(population) != (82 if offline else 108):
                raise ValueError("Unexpected official task index size")
            ids = ids or population
            if not set(ids) <= set(population):
                raise ValueError("Tasks outside official index")
            manifest = json.loads(Path("benchmark_releases/osworld-v2.1.task_hashes.json").read_text(
                encoding="utf-8"))["files"]
            for instance_id in ids:
                name = f"task_{instance_id}.py"
                payload = Path("evaluation_examples/task_class", name).read_bytes()
                expected = manifest[name]
                if len(payload) != expected["size"] or hashlib.sha256(payload).hexdigest() != expected["sha256"]:
                    raise ValueError(f"Task hash mismatch: {name}")
            return ids
        if method == "preflight":
            import docker
            from desktop_env.desktop_env import DesktopEnv  # noqa: F401
            from dotenv import load_dotenv

            load_dotenv(Path.cwd() / ".env")
            configure_model_defaults()
            with closing(docker.from_env(timeout=10)) as client:
                info = client.info()
            if info["OSType"] != "linux" or info["Architecture"] not in {"amd64", "x86_64"}:
                raise RuntimeError("OSWorld Windows Worker needs an x86_64 Linux Docker engine")
            return {"docker_os": info["OSType"], "docker_arch": info["Architecture"],
                    "worker_platform": sys.platform, "release_commit": RELEASE_COMMIT,
                    "model_config": model_config_metadata()}
        if method == "prepare_vm":
            base, run_id, worker_index = args
            if not re.fullmatch(r"[A-Za-z]:[\\/][\w .\\/-]+", base):
                raise ValueError("Expected an absolute Windows VM path")
            if not re.fullmatch(r"[\w.-]+", run_id) or not isinstance(worker_index, int) or worker_index < 0:
                raise ValueError("Invalid OSWorld Worker image identity")
            image = Path(base)
            if not image.is_file() or image.suffix.lower() != ".qcow2":
                raise ValueError("Expected the existing OSWorld qcow2 VM image")
            if worker_index == 0:
                return str(image)
            destination = image.with_name(
                f"{image.stem}.noverin-{run_id}-worker-{worker_index:02d}{image.suffix}"
            )
            expected_size = image.stat().st_size
            if destination.exists():
                if destination.stat().st_size != expected_size:
                    raise ValueError(f"Existing Worker VM copy has unexpected size: {destination.name}")
                return str(destination)
            if shutil.disk_usage(image.parent).free < expected_size + 5 * 1024**3:
                raise OSError("Not enough free Windows disk space for an independent OSWorld Worker VM")
            temporary = destination.with_name(f"{destination.name}.copying-{os.getpid()}")
            try:
                shutil.copyfile(image, temporary)
                if temporary.stat().st_size != expected_size:
                    raise OSError("OSWorld Worker VM copy size mismatch")
                # Windows rename refuses to overwrite a destination another runner created.
                temporary.rename(destination)
            finally:
                temporary.unlink(missing_ok=True)
            return str(destination)
        if method == "start":
            import docker
            from dotenv import load_dotenv
            from filelock import FileLock
            import requests

            vm, headless, guest_ram_size = args
            if guest_ram_size not in {"2G", "3G", "4G"}:
                raise ValueError("OSWorld guest RAM must be 2G, 3G or 4G")
            if vm_lock is not None:
                raise RuntimeError("OSWorld Worker already started a VM")
            load_dotenv(Path.cwd() / ".env")
            configure_model_defaults()
            existing = [os.getenv("NO_PROXY", ""), os.getenv("no_proxy", "")]
            os.environ["NO_PROXY"] = os.environ["no_proxy"] = ",".join(
                filter(None, [*existing, "localhost", "127.0.0.1", "::1"])
            )
            os.environ["RAM_SIZE"] = guest_ram_size
            configure_website_loopback()
            assets = Path("cache/osworld_v2_assets").resolve()
            if assets.is_dir():
                os.environ.setdefault("OSWORLD_FILE_BASE_URL", str(assets))

            from docker.models.containers import ContainerCollection
            from desktop_env.desktop_env import DesktopEnv
            from desktop_env.providers.docker.provider import DockerProvider

            # The lock is on the Windows image, shared by Mac and Windows invocations.
            image_path = Path(vm).resolve()
            lease = FileLock(str(image_path) + ".noverin.lock", timeout=5)
            lease.acquire()
            vm_lock = lease
            identity = hashlib.sha256(os.path.normcase(str(image_path)).encode()).hexdigest()
            docker_client = docker.from_env(timeout=30)
            remove_owned_containers(docker_client, identity)

            def wait_for_vm_ready(provider, timeout=300):
                deadline = time.monotonic() + max(timeout, 1200)
                started = time.monotonic()
                last_wait_log = started
                while time.monotonic() < deadline:
                    container = provider.container
                    if container is None:
                        raise RuntimeError("OSWorld Docker container disappeared during VM startup")
                    try:
                        container.reload()
                    except Exception as exc:
                        raise RuntimeError("Unable to inspect OSWorld Docker container during VM startup") from exc
                    if container.status != "running":
                        state = container.attrs.get("State", {})
                        print(container.logs(tail=8).decode(errors="replace"), file=sys.stderr, flush=True)
                        raise RuntimeError(
                            f"OSWorld Docker container exited during VM startup "
                            f"(exit={state.get('ExitCode')}, oom={state.get('OOMKilled')})"
                        )
                    try:
                        response = requests.get(
                            f"http://127.0.0.1:{provider.server_port}/screenshot",
                            timeout=(3, 5),
                        )
                        if response.status_code == 200:
                            from PIL import Image, ImageStat

                            with Image.open(io.BytesIO(response.content)) as image:
                                image.thumbnail((64, 64))
                                mean_rgb = ImageStat.Stat(image.convert("RGB")).mean
                            if sum(mean_rgb) / 3 > 5:
                                print(
                                    "OSWorld VM desktop is visible after "
                                    f"{time.monotonic() - started:.1f}s",
                                    file=sys.stderr, flush=True,
                                )
                                return True
                    except requests.RequestException:
                        pass
                    except (OSError, ValueError):
                        pass
                    now = time.monotonic()
                    if now - last_wait_log >= 60:
                        print(
                            "Waiting for a visible OSWorld VM desktop "
                            f"({now - started:.0f}s elapsed)",
                            file=sys.stderr, flush=True,
                        )
                        last_wait_log = now
                    time.sleep(1)
                raise TimeoutError("VM failed to become ready within 1200 seconds")

            DockerProvider._wait_for_vm_ready = wait_for_vm_ready
            original_run = ContainerCollection.run

            def run_vm(collection, image, **kwargs):
                if image != VM_IMAGE:
                    return original_run(collection, image, **kwargs)
                kwargs["ports"] = {port: ("127.0.0.1", host_port) for port, host_port in kwargs["ports"].items()}
                kwargs["devices"] = ["/dev/kvm"]
                kwargs["environment"] = {
                    **kwargs["environment"], "KVM": "Y", "RAM_SIZE": guest_ram_size,
                }
                kwargs["labels"] = {**kwargs.get("labels", {}), VM_LABEL: identity}
                # Windows' Docker Desktop daemon runs in WSL2. Forward its loaded
                # AMD KVM device explicitly; the upstream Windows-side existence
                # check cannot see Linux-engine devices and otherwise forces TCG.
                container = original_run(collection, image, **kwargs)
                print(f"OSWorld VM {container.name} started", file=sys.stderr, flush=True)
                return container

            ContainerCollection.run = run_vm
            env = DesktopEnv(provider_name="docker", path_to_vm=vm, action_space="pyautogui",
                             screen_size=(1920, 1080), headless=headless, require_a11y_tree=False,
                             require_terminal=False, os_type="Ubuntu",
                             client_password=os.environ.get("OSWORLD_CLIENT_PASSWORD", ""))
            return None
        if method == "load":
            from task_loader import load_task_config
            from desktop_env.task_base import BaseTask

            task = load_task_config(None, task_id=args[0], base_dir=str(Path("evaluation_examples").resolve()),
                                    domain="tasks", eval_version="v2", prefer_class=True)
            if not isinstance(task, BaseTask) or not task.get("instruction"):
                raise ValueError("Expected an official V2 task class")
            phases = None
            return {
                "instruction": task.get("instruction"),
                "user_simulator": bool(task.get("user_simulator")),
                "multiphase": callable(getattr(task, "get_phases", None)),
            }
        if method == "reset":
            use_task_setup = bool(args[0]) if args else True
            return observation(env.reset(task_config=task if use_task_setup else None))
        if method == "phases":
            phases = task.get_phases()
            return [{key: phase[key] for key in ("instruction", "gate", "gate_min_score") if key in phase}
                    for phase in phases]
        if method == "phase":
            index = args[0]
            phase = phases[index]
            if index:
                env._step_no = 0
                env.action_history.clear()
                env._traj_no += 1
                phase["setup"](env.setup_controller, use_proxy=bool(task.get("proxy") and env.enable_proxy))
                env.is_environment_used = True
                time.sleep(phase.get("pause_after_setup_seconds", 5))
            env.instruction = phase["instruction"]
            return observation(env._get_obs())
        if method == "step":
            value, _, done, _ = worker_timing("official_step", verified_step, env, args[0])
            return [worker_timing("screenshot_encode", observation, value), bool(done)]
        if method == "observe":
            value = worker_timing("guest_observe", env._get_obs)
            return worker_timing("screenshot_encode", observation, value)
        if method == "ask_user":
            if env.user_simulator is None:
                raise RuntimeError("This OSWorld task has no user simulator")
            question, = args
            if not isinstance(question, str) or not question.strip() or len(question) > 2000:
                raise ValueError("Expected a nonempty simulator question of at most 2000 characters")
            return env.user_simulator.respond(question)
        if method == "evaluate":
            return env.evaluate() if not phases else phases[args[0]]["evaluate"](env)
        raise ValueError(f"Unknown OSWorld worker request: {method}")

    try:
        for line in sys.stdin.buffer:
            try:
                method, args = json.loads(line)
                result = {"result": dispatch(method, args)}
            except Exception as exc:
                import traceback
                traceback.print_exc()
                result = {"error": f"{type(exc).__name__}: {exc}"}
            protocol.write(json.dumps(result, default=lambda value: value.item()) + "\n")
            protocol.flush()
    finally:
        try:
            if env is not None:
                env.close()
        finally:
            try:
                if docker_client is not None:
                    try:
                        remove_owned_containers(docker_client, identity)
                    finally:
                        docker_client.close()
            finally:
                if vm_lock is not None:
                    vm_lock.release()


if __name__ == "__main__":
    serve()
