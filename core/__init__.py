"""AutoFind core: scanner, extractors, chunking, embeddings, storage, search."""

import os

from .__version__ import __version__

# Explicit source-build experiment: the same package import runs before
# CLI/API/store modules and in Windows spawned workers. Default startup
# never imports sqlite3 or the runtime adapter here.
if os.environ.get("AUTOFIND_LOCAL_SQLITE") == "1":
    from .sqlite_runtime import activate

    activate()

# The loopback server's default port, shared by the launcher, CLI and app.
DEFAULT_PORT = 8765

__all__ = ["DEFAULT_PORT", "__version__"]
