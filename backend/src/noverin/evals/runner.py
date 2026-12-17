"""Common CLI: select a benchmark and delegate to its adapter."""

from __future__ import annotations

import argparse

from .adapter import add_common_arguments, run_adapter
from .registry import BENCHMARKS, get_adapter


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="benchmark", required=True)
    adapters = {}
    for name in BENCHMARKS:
        adapter = get_adapter(name)
        subparser = subparsers.add_parser(name)
        add_common_arguments(subparser)
        adapter.add_arguments(subparser)
        adapters[name] = (adapter, subparser)
    args = parser.parse_args()
    adapter, subparser = adapters[args.benchmark]
    run_adapter(adapter, subparser, args)


if __name__ == "__main__":
    main()
