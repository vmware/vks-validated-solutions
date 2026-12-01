"""Versioned, bounded filesystem sample. This module also runs inside the reader Pod."""

import hashlib
import json
import os
import stat
import sys

ALGORITHM = "vks-file-sample-v1"
MAX_FILES = 8
CHUNK = 4096
MAX_BYTES = MAX_FILES * 3 * CHUNK
MAX_ENTRIES = 4096
MAX_DEPTH = 32


def regions(size):
    if size <= 3 * CHUNK:
        return [(0, size)]
    return [(0, CHUNK), ((size - CHUNK) // 2, CHUNK), (size - CHUNK, CHUNK)]


class Sample:
    def __init__(self):
        self.digest = hashlib.sha256(ALGORITHM.encode("ascii") + b"\0")
        self.files = 0
        self.bytes_read = 0
        self.entries = 0

    def number(self, value):
        # Fixed-width lengths and offsets make paths and binary data unambiguous.
        self.digest.update(value.to_bytes(8, "big"))

    def read_file(self, fd, path, info):
        self.number(len(path))
        self.digest.update(path)
        self.number(info.st_size)
        for offset, length in regions(info.st_size):
            data = os.pread(fd, length, offset)
            if len(data) != length:
                raise ValueError("A sampled file changed during verification")
            self.number(offset)
            self.number(length)
            self.digest.update(data)
            self.bytes_read += length
        after = os.fstat(fd)
        if (after.st_size, after.st_mtime_ns) != (info.st_size, info.st_mtime_ns):
            raise ValueError("A sampled file changed during verification")
        self.files += 1

    def walk(self, directory, prefix, device, depth=0):
        # Directory iteration order varies. Bound the number of entries before
        # sorting by raw filename bytes so locale and mount path cannot affect selection.
        names = []
        with os.scandir(directory) as entries:
            for entry in entries:
                self.entries += 1
                if self.entries > MAX_ENTRIES:
                    raise ValueError("The deterministic sample exceeded its directory entry budget")
                names.append(os.fsencode(entry.name))
        for name in sorted(names):
            try:
                info = os.stat(name, dir_fd=directory, follow_symlinks=False)
            except PermissionError:
                continue
            if info.st_dev != device:
                continue
            is_dir = stat.S_ISDIR(info.st_mode)
            if is_dir and depth >= MAX_DEPTH:
                continue
            if not is_dir and not (stat.S_ISREG(info.st_mode) and info.st_size):
                continue
            # Resolve every component beneath an open directory on the PVC.
            # O_NONBLOCK also avoids blocking if a regular file is replaced by a FIFO.
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            try:
                fd = os.open(name, flags | (os.O_DIRECTORY if is_dir else 0), dir_fd=directory)
            except PermissionError:
                continue
            try:
                opened = os.fstat(fd)
                if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                    raise ValueError("A directory entry changed during verification")
                path = prefix + name
                if is_dir:
                    self.walk(fd, path + b"/", device, depth + 1)
                else:
                    if opened.st_size != info.st_size:
                        raise ValueError("A sampled file changed during verification")
                    self.read_file(fd, path, opened)
            finally:
                os.close(fd)
            if self.files == MAX_FILES:
                break


def fingerprint(root):
    sample = Sample()
    directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        sample.walk(directory, b"", os.fstat(directory).st_dev)
    finally:
        os.close(directory)
    if not sample.files:
        raise ValueError("No readable non-empty regular files were available for the sample")
    return {"algorithm": ALGORITHM, "sha256": sample.digest.hexdigest(),
            "files": sample.files, "bytes": sample.bytes_read}


if __name__ == "__main__":
    print(json.dumps(fingerprint(sys.argv[1])))
