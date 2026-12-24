"""Disposable ublk devices created by the ignored AgentENV kernel test."""
import mmap
import os
import sys

size = int(sys.argv[1])
with open(sys.argv[2], 'rb') as mem:
    with mmap.mmap(mem.fileno(), size, access=mmap.ACCESS_COPY) as a, \
            mmap.mmap(mem.fileno(), size, access=mmap.ACCESS_COPY) as b:
        assert a[:] == b[:] == b'\x22' * size
        a[0] = 0x33
        assert a[0] == 0x33 and b[0] == 0x22 and os.pread(mem.fileno(), 1, 0) == b'\x22'
with open(sys.argv[3], 'r+b', buffering=0) as a, open(sys.argv[4], 'r+b', buffering=0) as b:
    assert a.read(size) == b.read(size) == b'\x11' * size
    for f, byte in [(a, b'A'), (b, b'B')]:
        assert os.pwrite(f.fileno(), byte * 4096, 0) == 4096
        os.fsync(f.fileno())
    assert os.pread(a.fileno(), 4096, 0) == b'A' * 4096
    assert os.pread(b.fileno(), 4096, 0) == b'B' * 4096
print('Verified private memory mappings and two writable roots', sys.argv[2:])
