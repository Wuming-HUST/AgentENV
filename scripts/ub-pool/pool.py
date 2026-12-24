#!/usr/bin/env python3
"""Control or read a multi-snapshot, single-trust-domain UB pool."""
import argparse
import contextlib
import hashlib
import json
import os
from pathlib import Path
import signal
import socket
import struct
import subprocess
import sys
import time
import threading
import uuid

from pool_store import (Backend, BLOCK, MIB, Store, atomic_write, flush_dir,
                        load_index, lock, private_dir, reconcile, require, summary, token_of)

REQUEST = struct.Struct("!16s16sI")  # allocation, snapshot UUID, block number
ERRORS = (OSError, ValueError, TypeError, KeyError, RuntimeError, subprocess.SubprocessError)


def snapshot_id(value):
    return str(uuid.UUID(value))


def emit(value):
    print(json.dumps(value, sort_keys=True), flush=True)


def catalog(args, repo):
    """Read committed snapshots through AgentENV's POSIX catalog."""
    result = subprocess.run([str(args.server.resolve(strict=True)), "snapshot", "ub-catalog",
                             "--config", str(args.config.resolve(strict=True))],
                            check=True, stdout=subprocess.PIPE, timeout=60)
    cat = json.loads(result.stdout)
    require(cat["version"] == 1 and cat["repository"] == str(repo)
            and isinstance(cat["snapshots"], list), "wrong snapshot catalog or repository")
    active = {snapshot_id(s) for s in cat["snapshots"]}
    if args.allowlist:
        allow = {snapshot_id(s.strip()) for s in args.allowlist.read_text().splitlines() if s.strip()}
        active &= allow
    return active


def update(args, state):
    path = state / "index.json"
    pending = state / "pending.json"
    if args.cmd == "reconcile":
        with lock(state / "readers.lock"):
            reconcile(state, args.operation, args.bridge)
        emit(dict(reconciled=args.operation))
        return
    if pending.exists():
        if args.cmd == "status":
            emit(dict(pending=json.loads(pending.read_bytes()), writes_fenced=True))
            return
        raise ValueError("check pending.json before further writes")
    if args.cmd in ("publish", "sync"):
        repo = args.repository.resolve(strict=True)
        require(args.budget_mib > 0, "positive budget required")
        settings = dict(backend=args.backend, provider=args.provider, repository=str(repo),
                        role=args.role, mode=args.cmd)
        if path.exists():
            index, _ = load_index(path)
            require(all(index[k] == v for k, v in settings.items()),
                    "backend, provider, repository, role and control mode are fixed per pool")
        else:
            index = dict(version=2, generation=uuid.uuid4().hex, entries=[], retired=[], **settings)
    else:
        index, _ = load_index(path)

    if args.cmd == "status":
        emit(dict(summary(index), objects=[dict(role=e["role"], digest=e["digest"], token=e["token"],
                  refs=len(e["snapshots"]), snapshots=e["snapshots"]) for e in index["entries"]]))
        return

    rejected = []
    with contextlib.closing(Backend(state, index, args.bridge)) as backend:
        if args.cmd == "audit":
            require(index["entries"], "no published allocations")
            emit(dict(summary(index), node=socket.gethostname(),
                      exports=[backend.audit(e) for e in index["entries"]]))
            return
        store = Store(state, index, backend)
        if args.cmd == "destroy":
            require(args.drained_generation == index["generation"], "generation mismatch")
            with lock(state / "readers.lock"):
                store.retire(set(summary(index)["snapshots"]))
                store.collect()
                require(not index["retired"], "mapping pins remain, check provider and retry gc")
                path.unlink()
                flush_dir(state)
            emit({"destroyed": args.drained_generation})
            return
        if args.cmd == "publish":
            store.publish(args.snapshot, args.budget_mib * MIB, args.role)
        elif args.cmd == "sync":
            active = catalog(args, repo)
            current = set(summary(index)["snapshots"])
            # Admit independently. One oversized, missing or ineligible
            # snapshot must not block revocation or other snapshots.
            store.collect()
            if not path.exists():
                store.commit()
            for snapshot in sorted(active - current):
                try:
                    store.publish([snapshot], args.budget_mib * MIB, args.role)
                except ERRORS as exc:
                    if store.pending.exists():
                        raise
                    store.index, _ = load_index(path)
                    rejected.append(dict(snapshot=snapshot, error=str(exc)))
            # Attach children first to preserve their inherited allocation IDs.
            store.retire(current - active)
            store.collect()
        elif args.cmd == "retire":
            require(index["mode"] == "publish", "edit the sync allowlist or source catalog")
            store.retire(set(args.snapshot))
        elif args.cmd == "gc":
            store.collect()
        emit(dict(summary(store.index), rejected=rejected))
        require(not rejected, "some snapshots were not admitted")


class Reader:
    """Serialize changes with reads. Each mapping is pinned until unmap completes."""

    def __init__(self, state, node, backend):
        self.state = state
        self.node = node
        self.backend = backend
        self.stamp = None
        self.mappings = {}
        self.objects = {}

    def refresh(self):
        path = self.state / "index.json"
        st = path.stat()
        stamp = (st.st_dev, st.st_ino, st.st_ctime_ns)
        if stamp == self.stamp:
            return
        index, raw = load_index(path)
        objects = {bytes.fromhex(token_of(e)): e for e in index["entries"]}
        for token in self.mappings.keys() - objects.keys():
            self.mappings.pop(token)[0].close()
        for token, entry in objects.items():
            if token not in self.mappings:
                stack = contextlib.ExitStack()
                view = stack.enter_context(self.backend.pinned(entry))
                self.mappings[token] = stack, view
        self.objects = objects
        atomic_write(self.node / "index.json", raw)
        self.stamp = stamp
        emit(dict(summary(index), ready=socket.gethostname()))

    def read(self, request):
        token, snapshot, number = REQUEST.unpack(request)
        entry = self.objects.get(token)
        if entry is None or str(uuid.UUID(bytes=snapshot)) not in entry["snapshots"]:
            return None
        pos = number * BLOCK
        if pos >= entry["size"]:
            return None
        data = self.mappings[token][1]
        return bytes(data[pos:min(pos + BLOCK, entry["size"])])

    def close(self):
        with contextlib.ExitStack() as cleanup:
            for stack, _ in self.mappings.values():
                cleanup.callback(stack.close)


def serve(args, state):
    node = private_dir(args.node)
    require(node != state, "use a separate node-local directory")
    sock = node / "read.sock"
    stopping = False

    def stop(*_):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    with lock(node / "server.lock"), lock(state / "readers.lock", shared=True):
        index, _ = load_index(state / "index.json")
        with contextlib.closing(Backend(state, index, args.bridge)) as backend, \
                contextlib.closing(Reader(state, node, backend)) as reader, \
                socket.socket(socket.AF_UNIX) as server:
            if sock.is_socket():
                sock.unlink()
            (node / "index.json").unlink(missing_ok=True)
            server.bind(str(sock))
            try:
                server.listen(64)
                server.settimeout(0.25)
                refresh_at = 0
                reads = total = 0
                while not stopping:
                    if time.monotonic() >= refresh_at:
                        reader.refresh()
                        refresh_at = time.monotonic() + 0.25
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
                            block = reader.read(request)
                            if block is not None:
                                conn.sendall(block)
                                reads += 1
                                total += len(block)
                        except OSError:
                            continue
                emit(dict(reads=reads, bytes=total))
            finally:
                sock.unlink(missing_ok=True)
                (node / "index.json").unlink(missing_ok=True)


def verify(args, state):
    """Check every requested block through the node socket, without any origin."""
    node = private_dir(args.node)
    index, raw = load_index(state / "index.json")
    require((node / "index.json").read_bytes() == raw, "different local generation")
    totals = {}
    for entry in index["entries"]:
        if args.snapshot and args.snapshot not in entry["snapshots"]:
            continue
        snapshot = uuid.UUID(args.snapshot or entry["snapshots"][0])
        hasher = hashlib.sha256()
        size = entry["size"]
        for number, expected in enumerate(entry["blocks"]):
            with socket.socket(socket.AF_UNIX) as conn:
                conn.settimeout(3)
                conn.connect(str(node / "read.sock"))
                conn.sendall(REQUEST.pack(bytes.fromhex(entry["token"]), snapshot.bytes, number))
                with conn.makefile("rb") as stream:
                    data = stream.read(BLOCK + 1)
            require(len(data) == min(BLOCK, size - number * BLOCK), "wrong response size")
            require(hashlib.sha256(data).hexdigest() == expected, "wrong block digest")
            hasher.update(data)
        require("sha256:" + hasher.hexdigest() == entry["digest"], "wrong layer digest")
        role = entry["role"]
        totals[role] = totals.get(role, 0) + size
    require(totals, "no matching layers")
    require((state / "index.json").read_bytes() == raw, "index changed during verification")
    emit(dict(summary(index), node=socket.gethostname(), verified_snapshot=args.snapshot,
              verified_bytes=totals))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, required=True, help="private shared POSIX directory")
    parser.add_argument("--bridge", type=Path, help="absolute path to libaenv_ubs.so for UB")
    commands = parser.add_subparsers(dest="cmd", required=True)
    pub = commands.add_parser("publish", help="add approved snapshots to a manual pool")
    sync = commands.add_parser("sync", help="mirror approved committed POSIX snapshots")
    for cmd in (pub, sync):
        cmd.add_argument("--backend", choices=["ub", "file"], default="ub")
        cmd.add_argument("--provider")
        cmd.add_argument("--repository", type=Path, required=True)
        cmd.add_argument("--role", choices=["rootfs", "memory", "both"], default="both")
        cmd.add_argument("--budget-mib", type=int, required=True)
    for cmd in (pub, commands.add_parser("retire")):
        cmd.add_argument("--snapshot", action="append", type=snapshot_id, required=True)
    sync.add_argument("--server", type=Path, required=True)
    sync.add_argument("--config", type=Path, required=True)
    sync.add_argument("--interval", type=int, default=0, help="poll seconds, 0 for one pass")
    selection = sync.add_mutually_exclusive_group(required=True)
    selection.add_argument("--allowlist", type=Path, help="approved UUIDs, one per line")
    selection.add_argument("--all-distributed", action="store_true", help="isolated single-domain lab only")
    commands.add_parser("serve").add_argument("--node", type=Path, required=True)
    check = commands.add_parser("verify")
    check.add_argument("--node", type=Path, required=True)
    check.add_argument("--snapshot", type=snapshot_id)
    commands.add_parser("status")
    commands.add_parser("audit", help="query each UB allocation through the SDK")
    commands.add_parser("reconcile").add_argument("--operation", required=True)
    commands.add_parser("gc")
    commands.add_parser("destroy").add_argument("--drained-generation", required=True)
    args = parser.parse_args()
    os.umask(0o077)
    state = private_dir(args.state)
    if args.cmd == "serve":
        return serve(args, state)
    if args.cmd == "verify":
        return verify(args, state)
    interval = getattr(args, "interval", 0)
    require(interval >= 0, "negative interval")
    stopping = threading.Event()
    if interval:
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, lambda *_: stopping.set())
    while not stopping.is_set():
        try:
            with lock(state / "pool.lock", shared=args.cmd in ("status", "audit")):
                update(args, state)
        except ERRORS as exc:
            if not interval:
                raise
            print(f"sync error: {exc}", file=sys.stderr, flush=True)
        if not interval:
            return
        stopping.wait(interval)


if __name__ == "__main__":
    try:
        main()
    except ERRORS as error:
        sys.exit(f"pool error: {error}")
