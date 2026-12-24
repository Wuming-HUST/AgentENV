"""Disposable ublk devices created by the ignored AgentENV kernel test."""
import mmap
import os
import sys

size = int(sys.argv[1])
with open(sys.argv[2], 'rb') as mem, open(sys.argv[3], 'rb') as child:
    with mmap.mmap(mem.fileno(), size, access=mmap.ACCESS_COPY) as a, \
            mmap.mmap(mem.fileno(), size, access=mmap.ACCESS_COPY) as b, \
            mmap.mmap(child.fileno(), size, access=mmap.ACCESS_COPY) as c:
        assert a[:] == b[:] == b'\x22' * size
        assert c[:4096] == b'\x66' * 4096 and c[4096:] == a[4096:]
        a[0] = 0x33
        c[4096] = 0x44
        assert a[0] == 0x33 and b[0] == 0x22 and os.pread(mem.fileno(), 1, 0) == b'\x22'
        assert a[4096] == b[4096] == 0x22 and os.pread(child.fileno(), 1, 4096) == b'\x22'
        assert c[0] == 0x66 and c[4096] == 0x44
with open(sys.argv[4], 'r+b', buffering=0) as a, open(sys.argv[5], 'r+b', buffering=0) as b, \
        open(sys.argv[6], 'r+b', buffering=0) as c:
    assert a.read(size) == b.read(size) == b'\x11' * size
    assert c.read(size) == b'\x55' * 4096 + b'\x11' * (size - 4096)
    writes = [(a, b'A'), (b, b'B'), (c, b'C')]
    for f, byte in writes:
        assert os.pwrite(f.fileno(), byte * 4096, 0) == 4096
        os.fsync(f.fileno())
    for f, byte in writes:
        assert os.pread(f.fileno(), 4096, 0) == byte * 4096
print('Verified two generations, private memory mappings and three writable roots', sys.argv[2:])
