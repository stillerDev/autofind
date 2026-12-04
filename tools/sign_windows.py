"""Authenticode-sign the Windows executable, when a certificate exists.

A real signature needs a code-signing certificate (OV/EV or Azure Trusted
Signing). This tool does not create trust out of nothing: it runs the same
`signtool` command a release engineer would run, finds the tool in the Windows
SDK, and fails loudly when no certificate is configured.

Usage:
    python tools/sign_windows.py --verify dist/AutoFind.exe
    python tools/sign_windows.py dist/AutoFind.exe --pfx cert.pfx --password ...
    python tools/sign_windows.py dist/AutoFind.exe --thumbprint ABC123...

Certificate sources, cheapest first:
  * Azure Trusted Signing — subscription + identity validation, no USB token.
  * SignPath.io — free for public open-source projects.
  * Certum "Open Source Code Signing" — cheap OV certificate for OSS.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

TIMESTAMP_URL = "http://timestamp.digicert.com"


def find_signtool() -> Path | None:
    explicit = os.environ.get("AUTOFIND_SIGNTOOL")
    if explicit and Path(explicit).is_file():
        return Path(explicit)
    roots = [
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Windows Kits" / "10" / "bin",
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Windows Kits" / "10" / "bin",
    ]
    found: list[Path] = []
    for root in roots:
        if not root.is_dir():
            continue
        found.extend(root.glob("*/x64/signtool.exe"))
    if not found:
        return None
    # Version directories sort lexicographically well enough for 10.0.x.
    return sorted(found)[-1]


def run(command: list[str]) -> int:
    print(" ".join(str(part) for part in command))
    return subprocess.call([str(part) for part in command])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", type=Path, help="exe to sign or verify")
    parser.add_argument("--pfx", type=Path, help="PKCS#12 file with the certificate")
    parser.add_argument("--password", default=os.environ.get("AUTOFIND_PFX_PASSWORD", ""))
    parser.add_argument("--thumbprint", help="certificate thumbprint in the user store")
    parser.add_argument("--timestamp", default=TIMESTAMP_URL)
    parser.add_argument("--verify", action="store_true", help="verify instead of sign")
    args = parser.parse_args()

    if not args.target.is_file():
        print(f"target not found: {args.target}", file=sys.stderr)
        return 2
    signtool = find_signtool()
    if signtool is None:
        print(
            "signtool.exe not found. Install the Windows SDK, or set "
            "AUTOFIND_SIGNTOOL to its full path.",
            file=sys.stderr,
        )
        return 2

    if args.verify:
        return run([signtool, "verify", "/pa", "/v", args.target])

    if args.pfx:
        if not args.pfx.is_file():
            print(f"certificate not found: {args.pfx}", file=sys.stderr)
            return 2
        command = [signtool, "sign", "/fd", "SHA256", "/f", args.pfx]
        if args.password:
            command += ["/p", args.password]
    elif args.thumbprint:
        command = [signtool, "sign", "/fd", "SHA256", "/sha1", args.thumbprint]
    else:
        print(
            "no certificate configured.\n"
            "  pass --pfx <file> [--password ...] or --thumbprint <sha1>.\n"
            "  without a code-signing certificate Windows will keep showing "
            "the SmartScreen warning, and no tool can change that.",
            file=sys.stderr,
        )
        return 2

    if args.timestamp:
        command += ["/tr", args.timestamp, "/td", "SHA256"]
    command.append(args.target)
    code = run(command)
    if code == 0:
        print("signed; verify with --verify")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
