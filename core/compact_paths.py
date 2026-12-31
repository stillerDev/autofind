"""Exact path membership with shared prefixes for adjacent directory entries."""
from __future__ import annotations


def _parts(path: str) -> tuple[str, str]:
    # Keep separators in the prefix; even malformed or mixed separators are
    # losslessly represented. This is not casefolding or path normalization.
    split = max(path.rfind('/'), path.rfind('\\')) + 1
    return path[:split], path[split:]


class CompactPathSet:
    """Set semantics for scanner/prune, compressing only repeated prefixes.

    Directory walks yield adjacent files from one directory. Keep isolated
    paths in an ordinary set instead of making a singleton set for each
    directory. Promote an adjacent pair to a shared-prefix bucket, then move
    future entries into it. Arbitrary interleaved insertions remain exact.
    """

    __slots__ = ('_dirs', '_flat', '_last_path', '_last_prefix')

    def __init__(self) -> None:
        self._flat: set[str] = set()
        self._dirs: dict[str, set[str]] = {}
        self._last_prefix: str | None = None
        self._last_path: str | None = None

    def __contains__(self, path: object) -> bool:
        if not isinstance(path, str):
            return False
        if path in self._flat:
            return True
        prefix, name = _parts(path)
        names = self._dirs.get(prefix)
        return names is not None and name in names

    def contains_parts(self, path: str, prefix: str, name: str) -> bool:
        """Use the scanner's already separated, lossless path components."""
        names = self._dirs.get(prefix)
        return path in self._flat or (names is not None and name in names)

    def __len__(self) -> int:
        return len(self._flat) + sum(map(len, self._dirs.values()))

    def __bool__(self) -> bool:
        return bool(self._flat or self._dirs)

    def add(self, path: str) -> None:
        prefix, name = _parts(path)
        self.add_parts(path, prefix, name)

    def add_parts(self, path: str, prefix: str, name: str) -> None:
        names = self._dirs.get(prefix)
        if names is not None:
            self._flat.discard(path)
            names.add(name)
        elif prefix == self._last_prefix and self._last_path is not None and path != self._last_path:
            previous = self._last_path
            self._flat.discard(previous)
            self._flat.discard(path)
            self._dirs[prefix] = {previous[len(prefix):], name}
        else:
            self._flat.add(path)
        self._last_prefix = prefix
        self._last_path = path
