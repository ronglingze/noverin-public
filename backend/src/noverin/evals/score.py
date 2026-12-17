"""Compatibility CLI for the SWE-bench adapter's official scorer."""

from .swebench import evaluation_command as evaluation_command
from .swebench import score_main as main


if __name__ == "__main__":
    main()
