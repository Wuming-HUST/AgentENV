"""Immutable UBS-Mem allocations and the single-writer v2 snapshot catalog."""
import contextlib
import ctypes as ct
import errno
import fcntl
import hashlib
import json
import mmap
import os
from pathlib import Path
import re
import socket
import tempfile
import uuid

BLOCK = 65536
MIB = 1 << 20
ALIGN = 4 * MIB
MAX_INDEX = 32 * MIB


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def private_dir(path):
    path.mkdir(mode=0o700, exist_ok=True)
    st = path.lstat()
    require(path.is_dir() and not path.is_symlink() and st.st_uid == os.geteuid()
            and not st.st_mode & 0o077, "use a private directory owned by this user")
    return path.resolve()


@contextlib.contextmanager
def lock(path, shared=False):
    with path.open("a") as file:
        mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
        fcntl.flock(file, mode | fcntl.LOCK_NB)
        yield


def flush_dir(path):
    fd = os.open(path, os.O_DIRECTORY | os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_write(path, data):
    require(len(data) <= MAX_INDEX, "index too large")
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
            os.replace(tmp, path)
            flush_dir(path.parent)
        finally:
            tmp.unlink(missing_ok=True)


def encode(value):
    return json.dumps(value, separators=(",", ":")).encode()


def layer_path(repo, digest):
    require(re.fullmatch(r"sha256:[0-9a-f]{64}", digest), "invalid managed digest")
    return repo / "managed-layers" / (digest.replace(":", "_") + ".overlaybd.commit")


def token_of(entry):
    token = entry["token"]
    require(uuid.UUID(hex=token).hex == token, "invalid allocation token")
    return token


def load_index(path):
    with path.open("rb") as f:
        raw = f.read(MAX_INDEX + 1)
    require(len(raw) <= MAX_INDEX, "index too large")
    index = json.loads(raw)
    require(index["version"] == 2, "use a fresh v2 state directory")
    require(uuid.UUID(hex=index["generation"]).hex == index["generation"], "bad generation")
    require(index["backend"] in ("ub", "file") and Path(index["repository"]).is_absolute(),
            "invalid backend or repository")
    tokens = set()
    for item in index["entries"] + index["retired"]:
        token = token_of(item)
        require(token not in tokens, "duplicate allocation")
        tokens.add(token)
        size = item["allocated"]
        require(0 < size <= 1 << 40 and size % ALIGN == 0, "invalid allocation size")
    keys = set()
    for entry in index["entries"]:
        key = entry["role"], entry["digest"]
        layer_path(Path(index["repository"]), entry["digest"])
        require(key not in keys and key[0] in ("rootfs", "memory"), "invalid layer")
        keys.add(key)
        require(0 < entry["size"] <= entry["allocated"] and
                len(entry["blocks"]) == (entry["size"] + BLOCK - 1) // BLOCK, "invalid length")
        require(entry["snapshots"] and all(str(uuid.UUID(s)) == s for s in entry["snapshots"]),
                "invalid snapshot membership")
    return index, raw


class Backend:
    """One SDK context per command or sync pass, shared by all its mappings."""

    def __init__(self, state, index, bridge):
        self.state = state
        self.lib = None
        self.provider = index["provider"]
        if index["backend"] == "file":
            return
        require(index["backend"] == "ub" and self.provider, "UB provider required")
        require(bridge and bridge.is_absolute(), "absolute --bridge required for UB")
        self.lib = ct.CDLL(str(bridge))
        self.lib.pool_init.argtypes = []
        self.lib.pool_allocate.argtypes = [ct.c_char_p, ct.c_size_t, ct.c_char_p]
        self.lib.pool_map.argtypes = [ct.c_char_p, ct.c_size_t, ct.c_int, ct.POINTER(ct.c_void_p)]
        self.lib.pool_unmap.argtypes = [ct.c_char_p, ct.c_size_t, ct.c_void_p]
        self.lib.pool_free.argtypes = [ct.c_char_p]
        self.lib.pool_finish.argtypes = []
        self.lib.pool_lookup.argtypes = [ct.c_char_p, ct.c_size_t, ct.POINTER(ct.c_uint64),
                                         ct.c_size_t, ct.POINTER(ct.c_uint32), ct.POINTER(ct.c_uint64)]
        self.lib.pool_require_absent.argtypes = [ct.c_char_p]
        self.call("pool_init")

    def call(self, fn, *args):
        rc = getattr(self.lib, fn)(*args)
        if rc:
            raise RuntimeError(f"{fn} failed ({rc})")

    def close(self):
        if self.lib:
            self.call("pool_finish")

    def audit(self, entry):
        require(self.lib, "audit requires an actual UB backend and SDK")
        name = "aenv_" + token_of(entry)
        count, unit = ct.c_uint32(), ct.c_uint64()
        ids = (ct.c_uint64 * 2048)()
        self.call("pool_lookup", name.encode(), entry["allocated"], ids,
                  len(ids), ct.byref(count), ct.byref(unit))
        require(count.value > 0 and unit.value > 0, "SDK did not report backing memory IDs")
        fingerprint = hashlib.sha256(encode(ids[:count.value])).hexdigest()
        return dict(name=name, bytes=entry["allocated"], mem_num=count.value,
                    mem_unit_size=unit.value, mem_ids_sha256=fingerprint)

    def require_absent(self, entry):
        name = "aenv_" + token_of(entry)
        if self.lib:
            self.call("pool_require_absent", name.encode())
        else:
            try:
                (self.state / name).lstat()
            except FileNotFoundError:
                return
            raise ValueError(f"{name} still exists")

    def allocate(self, entry):
        name = "aenv_" + token_of(entry)
        if self.lib:
            self.call("pool_allocate", name.encode(), entry["allocated"], self.provider.encode())
        else:
            path = self.state / name
            with path.open("xb") as f:
                try:
                    f.truncate(entry["allocated"])
                except BaseException:
                    path.unlink()
                    raise

    def destroy(self, entry):
        name = "aenv_" + token_of(entry)
        if self.lib:
            self.call("pool_free", name.encode())
        else:
            (self.state / name).unlink()

    @contextlib.contextmanager
    def mapping(self, entry, write=False):
        name = "aenv_" + token_of(entry)
        size = entry["allocated"]
        if not self.lib:
            access = mmap.ACCESS_WRITE if write else mmap.ACCESS_READ
            with (self.state / name).open("r+b" if write else "rb") as f:
                with mmap.mmap(f.fileno(), size, access=access) as data:
                    yield data
            return
        ptr = ct.c_void_p()
        self.call("pool_map", name.encode(), size, write, ct.byref(ptr))
        try:
            array = (ct.c_ubyte * size).from_address(ptr.value)
            with memoryview(array).cast("B") as view:
                yield view
        finally:
            self.call("pool_unmap", name.encode(), size, ptr)

    @contextlib.contextmanager
    def pinned(self, entry, write=False):
        # An exclusive create and GC's rmdir race atomically. Never recreate
        # a retired directory here. A failed unmap leaves a durable pin.
        directory = self.state / ("pins-" + token_of(entry))
        pin = directory / uuid.uuid4().hex
        with pin.open("x") as f:
            json.dump(dict(host=socket.gethostname(), pid=os.getpid(), write=write), f)
            f.flush()
            os.fsync(f.fileno())
        flush_dir(directory)
        # Explicitly close before unlinking, even when fill() raised.
        mapping = contextlib.ExitStack()
        try:
            data = mapping.enter_context(self.mapping(entry, write))
        except BaseException:
            # The bridge may have failed to unmap after a permission error.
            if not self.lib:
                pin.unlink()
            raise
        try:
            yield data
        finally:
            mapping.close()
            pin.unlink()
            # GC may win rmdir immediately after we drop the last pin.
            with contextlib.suppress(FileNotFoundError):
                flush_dir(directory)


def plan(repo, snapshot, role):
    record_path = repo / "catalog" / "records" / (snapshot + ".json")
    record = json.loads(record_path.read_bytes())
    committed = record.get("committed")
    require(record.get("id") == snapshot and committed and not record.get("deleting", False),
            "snapshot is not an active committed record")
    entries = {}
    for kind in ("rootfs", "memory"):
        if role not in ("both", kind):
            continue
        for item in committed[kind + "_layers"]:
            if kind == "rootfs":
                if "External" in item:
                    continue
                item = item["Managed"]
            digest, size = item["digest"], item["size"]
            path = layer_path(repo, digest)
            require(path.resolve(strict=True) == path and path.is_file(), "invalid managed path")
            require(type(size) is int and 0 < size == path.stat().st_size <= 1 << 40, "invalid layer size")
            entries[kind, digest] = dict(role=kind, digest=digest, size=size)
    return entries


def fill(repo, entry, data):
    hasher = hashlib.sha256()
    with layer_path(repo, entry["digest"]).open("rb") as f:
        for pos in range(0, entry["size"], BLOCK):
            length = min(BLOCK, entry["size"] - pos)
            block = f.read(length)
            require(len(block) == length, "short layer read")
            hasher.update(block)
            entry["blocks"].append(hashlib.sha256(block).hexdigest())
            data[pos:pos + length] = block
        require(not f.read(1), "layer grew during publish")
        require("sha256:" + hasher.hexdigest() == entry["digest"], "managed digest mismatch")


def allocation(entry):
    return dict(token=token_of(entry), allocated=entry["allocated"])


def summary(index):
    entries = index["entries"]
    logical = sum(e["size"] * len(e["snapshots"]) for e in entries)
    unique = sum(e["size"] for e in entries)
    retired = sum(e["allocated"] for e in index["retired"])
    return dict(generation=index["generation"], backend=index["backend"], provider=index["provider"],
                snapshots=sorted({s for e in entries for s in e["snapshots"]}),
                layers=len(entries), referenced_bytes=logical, unique_bytes=unique,
                reused_bytes=logical - unique, pending_free_bytes=retired,
                allocated_bytes=sum(e["allocated"] for e in entries) + retired)


class Store:
    """Caller serializes mutations. A pending operation fences further writes
    after process loss or uncertain SDK outcomes until operator reconciliation.
    """

    def __init__(self, state, index, backend):
        self.state = state
        self.index = index
        self.backend = backend
        self.path = state / "index.json"
        self.pending = state / "pending.json"
        require(not self.pending.exists(), "unresolved pending.json, inspect provider before recovery")

    def commit(self):
        self.index["generation"] = uuid.uuid4().hex
        atomic_write(self.path, encode(self.index))

    def journal(self, action, objects):
        atomic_write(self.pending, encode(dict(operation=uuid.uuid4().hex, action=action, objects=[allocation(e) for e in objects],
                                               provider=self.index["provider"], backend=self.index["backend"])))

    def finish(self):
        self.pending.unlink()
        flush_dir(self.state)

    def publish(self, snapshots, budget, role):
        repo = Path(self.index["repository"])
        # Detached membership lists keep failed candidates out of the live index.
        layers = {(e["role"], e["digest"]): dict(e, snapshots=e["snapshots"].copy())
                  for e in self.index["entries"]}
        added = []
        changed = False
        for snapshot in snapshots:
            selected = plan(repo, snapshot, role)
            require(selected, f"{snapshot} has no managed layers for {role}")
            for key, info in selected.items():
                if key not in layers:
                    size = ((info["size"] + ALIGN - 1) // ALIGN) * ALIGN
                    entry = dict(info, token=uuid.uuid4().hex, snapshots=[], blocks=[], allocated=size)
                    added.append(entry)
                    layers[key] = entry
                entry = layers[key]
                require(entry["size"] == info["size"], "inconsistent layer size")
                if snapshot not in entry["snapshots"]:
                    entry["snapshots"].append(snapshot)
                    changed = True
        if not changed and self.path.exists():
            return
        candidate = dict(self.index, entries=list(layers.values()))
        require(summary(candidate)["allocated_bytes"] <= budget, "pool exceeds budget")
        if not added:
            require(len(encode(candidate)) <= MAX_INDEX, "index too large")
            self.index = candidate
            self.commit()
            return
        self.journal("allocate", added)
        created = []
        uncertain = False
        try:
            for entry in added:
                pins = self.state / ("pins-" + entry["token"])
                pins.mkdir()
                try:
                    self.backend.allocate(entry)
                except BaseException:
                    pins.rmdir()
                    if self.backend.lib:
                        # The provider may have allocated despite a lost response.
                        # Keep the journal and all unpublished tokens for inspection.
                        uncertain = True
                    raise
                created.append(entry)
                with self.backend.pinned(entry, write=True) as data:
                    fill(repo, entry, data)
            require(len(encode(candidate)) <= MAX_INDEX, "index too large")
        except BaseException:
            if uncertain:
                raise
            for entry in reversed(created):
                (self.state / ("pins-" + entry["token"])).rmdir()
                self.backend.destroy(entry)
            self.finish()
            raise
        # Never free on an ambiguous rename/fsync error after visibility.
        self.index = candidate
        self.commit()
        self.finish()

    def retire(self, snapshots):
        kept = []
        changed = False
        for entry in self.index["entries"]:
            refs = entry["snapshots"]
            entry["snapshots"] = [s for s in refs if s not in snapshots]
            changed |= len(refs) != len(entry["snapshots"])
            if entry["snapshots"]:
                kept.append(entry)
            else:
                self.index["retired"].append(allocation(entry))
        if changed:
            self.index["entries"] = kept
            self.commit()

    def collect(self):
        for entry in list(self.index["retired"]):
            directory = self.state / ("pins-" + token_of(entry))
            if any(directory.iterdir()):
                continue
            self.journal("free", [entry])
            try:
                directory.rmdir()
            except OSError as exc:
                if exc.errno in (errno.ENOTEMPTY, errno.EEXIST):
                    # An old reader pinned the allocation after the first check.
                    self.finish()
                    continue
                raise
            flush_dir(self.state)
            self.backend.destroy(entry)
            self.index["retired"].remove(entry)
            self.commit()
            self.finish()


def reconcile(state, operation, bridge):
    """Acknowledge a committed publish or confirmed-absent orphans.
    Never free memory or remove pins as part of crash recovery.
    """
    pending = state / "pending.json"
    journal = json.loads(pending.read_bytes())
    require(journal["operation"] == operation, "pending operation changed")
    path = state / "index.json"
    index = load_index(path)[0] if path.exists() else None
    if index:
        require(all(journal[k] == index[k] for k in ("backend", "provider")), "wrong provider")
    live = {token_of(e) for e in index["entries"]} if index else set()
    tokens = {token_of(e) for e in journal["objects"]}
    require(tokens and journal["action"] in ("allocate", "free"), "invalid journal")
    if journal["action"] == "allocate" and tokens <= live:
        # A successful atomic publish was interrupted before journal removal.
        pass
    else:
        require(not tokens & live, "journal conflicts with live allocation")
        with contextlib.closing(Backend(state, journal, bridge)) as backend:
            for entry in journal["objects"]:
                backend.require_absent(entry)
                directory = state / ("pins-" + token_of(entry))
                with contextlib.suppress(FileNotFoundError):
                    directory.rmdir()  # non-empty fails closed
        if journal["action"] == "free":
            require(index, "missing index for interrupted free")
            index["retired"] = [e for e in index["retired"] if token_of(e) not in tokens]
            index["generation"] = uuid.uuid4().hex
            atomic_write(path, encode(index))
    pending.unlink()
    flush_dir(state)
