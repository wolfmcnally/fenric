"""Compile one explicit scratch artifact; never install or execute it."""

import argparse
import subprocess
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--swiftc", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--sdk", type=Path, required=True)
    parser.add_argument("--target", required=True)
    parser.add_argument("--test-loopback", action="store_true")
    args = parser.parse_args()
    # Swift dispatches by argv[0]; resolving swiftc's symlink selects frontend.
    compiler = args.swiftc.absolute()
    subprocess.run([compiler, "--version"], check=True)
    flags = ["-D", "FENRIC_TEST_LOOPBACK"] if args.test_loopback else []
    subprocess.run(
        [
            compiler,
            "-warnings-as-errors",
            "-sdk",
            args.sdk,
            "-target",
            args.target,
            *flags,
            Path(__file__).with_name("main.swift"),
            "-o",
            args.output.resolve(),
        ],
        check=True,
    )


if __name__ == "__main__":
    main()
