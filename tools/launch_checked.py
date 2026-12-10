"""Run the console fallback with the dependency check in the same process."""

import os
import runpy
import subprocess
import sys
from pathlib import Path


def main() -> None:
    launcher = Path(__file__).resolve().parents[1] / "run.py"
    args = sys.argv[1:]
    try:
        # Keep the same import check as AutoFind.bat.
        import numpy  # noqa: F401
        import PIL  # noqa: F401
    except Exception:
        print("Устанавливаются зависимости AutoFind…", flush=True)
        subprocess.run(
            [sys.executable, "-m", "pip", "install", "-r", str(launcher.with_name("requirements.txt"))],
            check=True,
        )
        # Restart after install so partially imported modules cannot leak.
        raise SystemExit(subprocess.call([sys.executable, str(launcher), *args])) from None

    sys.path[0] = os.fspath(launcher.parent)
    sys.argv = [os.fspath(launcher), *args]
    runpy.run_path(os.fspath(launcher), run_name="__main__")


if __name__ == "__main__":
    main()
