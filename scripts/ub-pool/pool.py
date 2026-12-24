#!/usr/bin/env python3
"""One immutable snapshot generation. Run as the node service account."""
import argparse
import contextlib
import ctypes as ct
import fcntl
import hashlib
import json
import mmap
import os
from pathlib import Path
import re
import signal
import socket
import struct
import sys
import tempfile
import uuid

BLOCK = 65536
MIB = 1 << 20
MAX_INDEX = 32 * MIB
REQUEST = struct.Struct("!16sII")


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def private_dir(path):
    path.mkdir(mode=0o700, exist_ok=True)
    st = path.lstat()
    require(path.is_dir() and not path.is_symlink() and st.st_uid == os.geteuid()
            and not st.st_mode & 0o077, "use a private directory owned by this user")
    return path.resolve()


def atomic_write(path, data):
    require(len(data) <= MAX_INDEX, "index too large")
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


class Segment:
    """One SDK allocation and one whole-object mapping per process."""

    def __init__(self, state, index, bridge):
        generation = uuid.UUID(hex=index["generation"])
        require(generation.hex == index["generation"], "invalid generation")
        self.name = ("aenv_" + generation.hex).encode()
        self.size = index["allocated"]
        require(0 < self.size <= (1 << 40) and self.size % (4 * MIB) == 0, "invalid allocation")
        self.file = state / self.name.decode()
        self.lib = None
        if index["backend"] == "ub":
            require(bridge and bridge.is_absolute(), "--bridge must name an absolute SDK bridge path")
            self.lib = ct.CDLL(str(bridge))
            self.lib.pool_init.argtypes = []
            self.lib.pool_allocate.argtypes = [ct.c_char_p, ct.c_size_t, ct.c_char_p]
            self.lib.pool_map.argtypes = [ct.c_char_p, ct.c_size_t, ct.c_int, ct.POINTER(ct.c_void_p)]
            self.lib.pool_unmap.argtypes = [ct.c_char_p, ct.c_size_t, ct.c_void_p]
            self.lib.pool_free.argtypes = [ct.c_char_p]
            self.lib.pool_finish.argtypes = []
            self.call("pool_init")
        else:
            require(index["backend"] == "file", "unknown backend")

    def call(self, fn, *args):
        rc = getattr(self.lib, fn)(*args)
        if rc:
            raise RuntimeError(f"{fn} failed ({rc}) for {self.name.decode()}")

    def close(self):
        if self.lib:
            self.call("pool_finish")

    def allocate(self, provider):
        if self.lib:
            self.call("pool_allocate", self.name, self.size, provider.encode())
        else:
            with self.file.open("xb") as f:
                try:
                    f.truncate(self.size)
                except BaseException:
                    self.file.unlink()
                    raise

    def destroy(self):
        if self.lib:
            self.call("pool_free", self.name)
        else:
            self.file.unlink()

    @contextlib.contextmanager
    def mapping(self, write=False):
        if not self.lib:
            access = mmap.ACCESS_WRITE if write else mmap.ACCESS_READ
            with self.file.open("r+b" if write else "rb") as f:
                with mmap.mmap(f.fileno(), self.size, access=access) as data:
                    yield data
            return
        ptr = ct.c_void_p()
        self.call("pool_map", self.name, self.size, write, ct.byref(ptr))
        try:
            array = (ct.c_ubyte * self.size).from_address(ptr.value)
            with memoryview(array).cast("B") as view:
                yield view
        finally:
            self.call("pool_unmap", self.name, self.size, ptr)


def layer_path(repo, digest):
    require(re.fullmatch(r"sha256:[0-9a-f]{64}", digest), "invalid managed digest")
    return repo / "managed-layers" / (digest.replace(":", "_") + ".overlaybd.commit")


def plan(args):
    snapshot = str(uuid.UUID(args.snapshot))
    repo = args.repository.resolve(strict=True)
    record_path = repo / "catalog" / "records" / (snapshot + ".json")
    record = json.loads(record_path.read_bytes())
    committed = record.get("committed")
    require(record.get("id") == snapshot and committed and not record.get("deleting", False),
            "snapshot is not an active committed record")
    entries = {}
    used = 0
    for role in ("rootfs", "memory"):
        if args.role not in ("both", role):
            continue
        for item in committed[role + "_layers"]:
            if role == "rootfs":
                if "External" in item:
                    continue
                item = item["Managed"]
            digest, size = item["digest"], item["size"]
            path = layer_path(repo, digest)
            require(path.resolve(strict=True) == path and path.is_file(), "invalid managed path")
            require(type(size) is int and 0 < size == path.stat().st_size, "invalid layer size")
            key = (role, digest)
            if key not in entries:
                entries[key] = dict(role=role, digest=digest, size=size, offset=used, blocks=[])
                used += size
    require(entries, "no eligible managed layers")
    allocated = ((used + 4 * MIB - 1) // (4 * MIB)) * 4 * MIB
    require(allocated <= args.budget_mib * MIB, "pool exceeds budget")
    require(args.backend == "file" or args.provider, "specify the UB provider hostname")
    return dict(version=1, generation=uuid.uuid4().hex, backend=args.backend,
                provider=args.provider, snapshot=snapshot, repository=str(repo),
                allocated=allocated, entries=list(entries.values()))


def fill(index, data):
    for entry in index["entries"]:
        start, size = entry["offset"], entry["size"]
        hasher = hashlib.sha256()
        with layer_path(Path(index["repository"]), entry["digest"]).open("rb") as f:
            for pos in range(0, size, BLOCK):
                length = min(BLOCK, size - pos)
                block = f.read(length)
                require(len(block) == length, "short layer read")
                hasher.update(block)
                entry["blocks"].append(hashlib.sha256(block).hexdigest())
                data[start + pos:start + pos + length] = block
            require(not f.read(1), "layer grew during publish")
        require("sha256:" + hasher.hexdigest() == entry["digest"], "managed digest mismatch")


def publish(args, state):
    path = state / "index.json"
    require(not path.exists(), "drain and destroy this generation first")
    index = plan(args)
    with contextlib.closing(Segment(state, index, args.bridge)) as segment:
        print(f"allocating {segment.name.decode()} bytes={segment.size}", flush=True)
        segment.allocate(index["provider"])
        try:
            with segment.mapping(write=True) as data:
                fill(index, data)
            # Release write ownership and unmap before exposing any metadata.
            atomic_write(path, json.dumps(index, separators=(",", ":")).encode())
        except BaseException:
            if not path.exists():
                segment.destroy()
            raise
    print(f"published {index['generation']} layers={len(index['entries'])}", flush=True)


def read_block(index, generation, data, request):
    token, slot, block = REQUEST.unpack(request)
    if token != generation or slot >= len(index["entries"]):
        return None
    entry = index["entries"][slot]
    pos = block * BLOCK
    if pos >= entry["size"]:
        return None
    start = entry["offset"] + pos
    end = start + min(BLOCK, entry["size"] - pos)
    require(0 <= start < end <= len(data), "invalid segment range")
    return bytes(data[start:end])


def serve(args, state, index, raw):
    node = private_dir(args.node)
    require(node != state, "node directory must be local and distinct from pool state")
    generation = bytes.fromhex(index["generation"])
    sock = node / "read.sock"
    stopping = False

    def stop(*_):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    with (node / "server.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with contextlib.closing(Segment(state, index, args.bridge)) as segment, \
                segment.mapping() as data, socket.socket(socket.AF_UNIX) as server:
            if sock.is_socket():
                sock.unlink()
            server.bind(str(sock))
            try:
                server.listen(64)
                server.settimeout(0.25)
                atomic_write(node / "index.json", raw)
                print(f"ready {index['backend']} {generation.hex()}", flush=True)
                reads = total = 0
                while not stopping:
                    try:
                        conn, _ = server.accept()
                    except socket.timeout:
                        continue
                    with conn:
                        conn.settimeout(0.25)
                        try:
                            with conn.makefile("rb") as stream:
                                request = stream.read(REQUEST.size)
                            if len(request) != REQUEST.size:
                                continue
                            block = read_block(index, generation, data, request)
                            if block is not None:
                                conn.sendall(block)
                                reads += 1
                                total += len(block)
                        except OSError:
                            continue  # Cancelled or timed-out client.
                print(f"served reads={reads} bytes={total}", flush=True)
            finally:
                sock.unlink(missing_ok=True)
                (node / "index.json").unlink(missing_ok=True)


def verify(node, index, raw):
    """Read every block via this node's socket. Never use the original file."""
    node = private_dir(node)
    require((node / "index.json").read_bytes() == raw, "different local generation")
    token = bytes.fromhex(index["generation"])
    totals = {}
    for slot, entry in enumerate(index["entries"]):
        hasher = hashlib.sha256()
        size = entry["size"]
        require(len(entry["blocks"]) == (size + BLOCK - 1) // BLOCK, "bad block count")
        for number, expected in enumerate(entry["blocks"]):
            with socket.socket(socket.AF_UNIX) as conn:
                conn.settimeout(3)
                conn.connect(str(node / "read.sock"))
                conn.sendall(REQUEST.pack(token, slot, number))
                with conn.makefile("rb") as stream:
                    data = stream.read(BLOCK + 1)
            require(len(data) == min(BLOCK, size - number * BLOCK), "wrong response size")
            require(hashlib.sha256(data).hexdigest() == expected, "wrong block digest")
            hasher.update(data)
        require("sha256:" + hasher.hexdigest() == entry["digest"], "wrong layer digest")
        role = entry["role"]
        totals[role] = totals.get(role, 0) + size
    require(totals, "empty pool")
    print(json.dumps(dict(node=socket.gethostname(), generation=index["generation"],
                          backend=index["backend"], provider=index["provider"],
                          snapshot=index["snapshot"], verified_bytes=totals)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, required=True, help="private shared POSIX directory")
    parser.add_argument("--bridge", type=Path, help="absolute path to libaenv_ubs.so for UB")
    commands = parser.add_subparsers(dest="cmd", required=True)
    pub = commands.add_parser("publish")
    pub.add_argument("--backend", choices=["ub", "file"], default="ub")
    pub.add_argument("--provider")
    pub.add_argument("--repository", type=Path, required=True)
    pub.add_argument("--snapshot", required=True, help="committed Distributed snapshot UUID")
    pub.add_argument("--role", choices=["rootfs", "memory", "both"], default="both")
    pub.add_argument("--budget-mib", type=int, required=True)
    commands.add_parser("serve").add_argument("--node", type=Path, required=True)
    commands.add_parser("verify").add_argument("--node", type=Path, required=True)
    commands.add_parser("destroy").add_argument("--drained-generation", required=True)
    args = parser.parse_args()
    os.umask(0o077)
    state = private_dir(args.state)
    with (state / "pool.lock").open("a") as lock:
        mode = fcntl.LOCK_SH if args.cmd in ("serve", "verify") else fcntl.LOCK_EX
        fcntl.flock(lock, mode | fcntl.LOCK_NB)
        if args.cmd == "publish":
            publish(args, state)
            return
        path = state / "index.json"
        raw = path.read_bytes()
        index = json.loads(raw)
        require(index["version"] == 1 and len(raw) <= MAX_INDEX, "invalid index")
        if args.cmd == "serve":
            serve(args, state, index, raw)
        elif args.cmd == "verify":
            verify(args.node, index, raw)
        else:
            require(args.drained_generation == index["generation"], "generation mismatch")
            with contextlib.closing(Segment(state, index, args.bridge)) as segment:
                segment.destroy()
                path.unlink()


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, KeyError, TypeError) as error:
        sys.exit(f"pool error: {error}")
