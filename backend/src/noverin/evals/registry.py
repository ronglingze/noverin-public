"""Explicit registry of benchmark adapters."""

import os
import platform
from pathlib import Path

from dotenv import load_dotenv

from .adapter import BenchmarkAdapter
from .micro import MicroAdapter
from .osworld2 import OSWorld2Adapter
from .osworld_remote_worker import configure_model_defaults
from .swebench import SWEBenchAdapter


class OSWorldAdapter(OSWorld2Adapter):
    """Configure the host before delegating to the pinned OSWorld runner."""

    def run(self, args) -> None:
        if args.ssh_host:
            if args.osworld_root or not all((args.ssh_root, args.ssh_python, args.path_to_vm)):
                raise ValueError("Worker mode requires --ssh-root, --ssh-python and --path-to-vm")
        elif args.osworld_root:
            load_dotenv(args.osworld_root.expanduser().resolve() / ".env")
            configure_model_defaults()
            if args.provider_name == "aws":
                if args.path_to_vm:
                    raise ValueError("AWS uses the OSWorld release AMI; omit --path-to-vm")
                if args.region != "us-east-1":
                    raise ValueError("OSWorld 2.1 pins its AWS AMI to us-east-1")
                required = ("AWS_SUBNET_ID", "AWS_SECURITY_GROUP_ID")
                if missing := [name for name in required if not os.environ.get(name)]:
                    raise ValueError("AWS OSWorld requires " + ", ".join(missing))
                if os.environ.setdefault("AWS_REGION", args.region) != args.region:
                    raise ValueError("AWS_REGION must match --region")
            if args.provider_name == "docker" and (
                platform.system() != "Linux" or not Path("/dev/kvm").exists()
            ):
                raise ValueError("Native Docker OSWorld requires Linux KVM; Windows uses --ssh-host local")
            if args.max_new_tasks is not None or args.task_workers != 1 or args.api_concurrency != 1:
                raise ValueError("Native OSWorld uses one VM; batch and concurrency flags require Worker mode")
        super().run(args)


ADAPTERS: dict[str, type[BenchmarkAdapter]] = {
    adapter.name: adapter for adapter in (SWEBenchAdapter, OSWorldAdapter, MicroAdapter)
}
BENCHMARKS = tuple(ADAPTERS)


def get_adapter(name: str) -> BenchmarkAdapter:
    try:
        return ADAPTERS[name]()
    except KeyError as exc:
        raise ValueError(f"Unknown benchmark: {name}") from exc
