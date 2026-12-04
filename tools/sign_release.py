"""Sign or verify the release checksum file.

The Windows installer cannot get an Authenticode signature here (that needs a
paid certificate), but the update channel can be authenticated: this tool
signs ``SHA256SUMS`` with an Ed25519 release key, and the updater refuses a
checksum file whose signature does not match the pinned public key.

Usage:
    python tools/sign_release.py --generate            # new key + public half
    python tools/sign_release.py --sign dist/SHA256SUMS
    python tools/sign_release.py --verify dist/SHA256SUMS

The private key defaults to ``~/.autofind/release-key.pem`` — outside the
repository on purpose. Publish ``SHA256SUMS`` and ``SHA256SUMS.sig`` next to
the installer.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core import release_key, release_sign  # noqa: E402

DEFAULT_KEY = Path.home() / ".autofind" / release_sign.KEY_FILE


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--key", type=Path, default=DEFAULT_KEY)
    parser.add_argument("--generate", action="store_true", help="create a new key pair")
    parser.add_argument("--sign", type=Path, metavar="SUMS", help="write SUMS.sig")
    parser.add_argument("--verify", type=Path, metavar="SUMS", help="check SUMS.sig")
    args = parser.parse_args()

    if args.generate:
        if args.key.exists():
            print(f"refusing to overwrite an existing key: {args.key}", file=sys.stderr)
            return 2
        public = release_sign.generate(args.key)
        print(f"private key: {args.key}")
        print("public key (paste into core/release_key.py):")
        print(f'PUBLIC_KEY_B64 = "{public}"')
        return 0

    if args.sign:
        if not args.key.exists():
            print(f"no release key at {args.key}; run --generate first", file=sys.stderr)
            return 2
        if not args.sign.is_file():
            print(f"checksum file not found: {args.sign}", file=sys.stderr)
            return 2
        signature = release_sign.sign_bytes(args.sign.read_bytes(), args.key)
        target = args.sign.with_name(args.sign.name + ".sig")
        target.write_text(signature + "\n", encoding="ascii")
        print(f"signed {args.sign.name} -> {target.name}")
        return 0

    if args.verify:
        signature_path = args.verify.with_name(args.verify.name + ".sig")
        if not signature_path.is_file():
            print(f"signature not found: {signature_path}", file=sys.stderr)
            return 1
        ok = release_sign.verify_sums(
            args.verify.read_bytes(),
            signature_path.read_text(encoding="ascii").strip(),
            release_key.PUBLIC_KEY_B64,
        )
        print("verified" if ok else "signature does not match the pinned key")
        return 0 if ok else 1

    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
