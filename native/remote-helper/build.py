"""Compile one explicit scratch artifact; never install or execute it."""

import argparse
import os
import plistlib
import re
import shutil
import subprocess
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--swiftc", type=Path, required=True)
    outputs = parser.add_mutually_exclusive_group(required=True)
    outputs.add_argument("--output", type=Path)
    outputs.add_argument("--bundle-output", type=Path)
    parser.add_argument("--sdk", type=Path, required=True)
    parser.add_argument("--target", required=True)
    parser.add_argument("--test-loopback", action="store_true")
    args = parser.parse_args()
    destination = (args.bundle_output or args.output).absolute()
    if os.path.lexists(destination):
        parser.error("output already exists")
    if args.bundle_output and (
        destination.suffix != ".app"
        or not re.fullmatch(r"(?:arm64|x86_64)-apple-macosx15\.0", args.target)
    ):
        parser.error("bundle output requires an app path and a macOS 15.0 target")
    # Swift dispatches by argv[0]; resolving swiftc's symlink selects frontend.
    compiler = args.swiftc.absolute()
    subprocess.run([compiler, "--version"], check=True)
    flags = ["-D", "FENRIC_TEST_LOOPBACK"] if args.test_loopback else []
    bundle_created = False
    try:
        if args.bundle_output:
            destination.mkdir()
            bundle_created = True
            macos = destination / "Contents/MacOS"
            macos.mkdir(parents=True)
            output = macos / "FenricHelper"
            (destination / "Contents/Info.plist").write_bytes(
                plistlib.dumps(
                    {
                        "CFBundleIdentifier": "com.wolfmcnally.fenric.helper",
                        "CFBundleExecutable": "FenricHelper",
                        "CFBundlePackageType": "APPL",
                        "CFBundleName": "FenricHelper",
                        "CFBundleVersion": "1",
                        "LSMinimumSystemVersion": "15.0",
                    },
                    sort_keys=True,
                )
            )
        else:
            output = destination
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
                output,
            ],
            check=True,
        )
    except BaseException:
        if bundle_created:
            shutil.rmtree(destination)
        elif not args.bundle_output:
            destination.unlink(missing_ok=True)
        raise


if __name__ == "__main__":
    main()
