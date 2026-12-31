"""Read-only mapping of verified numeric arrays in uncompressed BM25 metadata."""
from __future__ import annotations

import mmap
import os
import struct
import zipfile
from pathlib import Path

from .lazynp import np

_MIN_BYTES = 4 * 1024 * 1024
_LOCAL_HEADER = struct.Struct('<4s5H3I2H')
_EXPECTED = {
    'ids': 'int32', 'doc_len': 'float32', 'avgdl': 'float64',
    'vocab_blob': 'uint8', 'vocab_offsets': 'int32', 'indptr': 'int32',
    'build_seconds': 'float64', 'fingerprint': 'int64',
}


def _stamp(file):
    stat = os.fstat(file.fileno())
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


def map_bm25_metadata(path: str | Path) -> dict[str, np.ndarray] | None:
    """Use the existing stored NPZ file, or decline to the ordinary loader.

    ZipExtFile reads and checks every used member's CRC in bounded blocks before
    any mmap is published. Only current native, one-dimensional numeric arrays
    are mapped; older dtypes/compressed/unsupported archives use np.load.
    Mapping the same open descriptor avoids path replacement between validation
    and mapping. No new on-disk files or sidecar format changes are needed.
    """
    try:
        with open(path, 'rb') as raw:
            stamp = _stamp(raw)
            if stamp[2] < _MIN_BYTES:
                return None
            descriptors = {}
            with zipfile.ZipFile(raw) as archive:
                infos = archive.infolist()
                if len({entry.filename for entry in infos}) != len(infos):
                    return None
                for name, dtype_name in _EXPECTED.items():
                    filename = name + '.npy'
                    if filename not in archive.namelist():
                        return None
                    info = archive.getinfo(filename)
                    if (info.compress_type != zipfile.ZIP_STORED or info.flag_bits & 1
                            or info.compress_size != info.file_size):
                        return None
                    raw.seek(info.header_offset)
                    local = _LOCAL_HEADER.unpack(raw.read(_LOCAL_HEADER.size))
                    if local[0] != b'PK\x03\x04':
                        return None
                    start = info.header_offset + _LOCAL_HEADER.size + local[-2] + local[-1]
                    if start < 0 or start + info.file_size > stamp[2]:
                        return None
                    with archive.open(info) as member:
                        version = np.lib.format.read_magic(member)
                        if version == (1, 0):
                            shape, _, dtype = np.lib.format.read_array_header_1_0(member)
                        elif version == (2, 0):
                            shape, _, dtype = np.lib.format.read_array_header_2_0(member)
                        else:
                            return None
                        if len(shape) != 1 or dtype != np.dtype(dtype_name) or dtype.hasobject:
                            return None
                        offset = member.tell()
                        if offset + shape[0] * dtype.itemsize != info.file_size:
                            return None
                        # Reading to EOF verifies the ZIP CRC, including the
                        # NPY header, without materializing the full array.
                        while member.read(1024 * 1024):
                            pass
                    descriptors[name] = (shape, dtype, start + offset)
            if _stamp(raw) != stamp:
                return None
            mapped = mmap.mmap(raw.fileno(), 0, access=mmap.ACCESS_READ)
            if _stamp(raw) != stamp:
                mapped.close()
                return None
            arrays = {name: np.ndarray(shape, dtype=dtype, buffer=mapped, offset=offset)
                      for name, (shape, dtype, offset) in descriptors.items()}
            if (len(arrays['ids']) != len(arrays['doc_len'])
                    or len(arrays['avgdl']) != 1 or len(arrays['build_seconds']) != 1
                    or len(arrays['vocab_offsets']) != len(arrays['indptr'])
                    or not len(arrays['vocab_offsets'])
                    or int(arrays['vocab_offsets'][0]) != 0
                    or int(arrays['vocab_offsets'][-1]) != len(arrays['vocab_blob'])
                    or int(arrays['indptr'][0]) != 0):
                return None
            # Views retain the mapping as their base; release is naturally
            # tied to the ranker's lifetime, just like the postings memmaps.
            return arrays
    except (OSError, ValueError, TypeError, EOFError, zipfile.BadZipFile, RuntimeError, struct.error, OverflowError):
        return None
