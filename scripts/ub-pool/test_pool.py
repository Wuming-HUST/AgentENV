"""Unprivileged lifecycle tests. An optional bridge exercises the SDK ABI double."""
import contextlib
import hashlib
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import uuid

import pool
from pool_store import layer_path


class PoolTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo = self.root / "repository"
        self.state = self.root / "state"
        self.snapshot = str(uuid.uuid4())
        self.record = self.repo / "catalog" / "records" / (self.snapshot + ".json")
        self.record.parent.mkdir(parents=True)
        (self.repo / "managed-layers").mkdir()
        self.data = bytes(range(256)) * 257
        self.mem = self.layer(self.data)
        self.disk = self.layer(b"disk")
        self.record.write_text(json.dumps({
            "config": {"ignored": "never expose"},
            "id": self.snapshot,
            "source": {"Sandbox": {"source_sandbox_id": "test-sandbox"}},
            "resources": {"cpu_count": 1, "memory_mib": 128, "disk_size_mib": 1024},
            "created_at_unix_ms": 1,
            "updated_at_unix_ms": 1,
            "committed": {
                "context": {"env_vars": {}, "workdir": "/"},
                "runtime_versions": {"kernel_version": "test", "firecracker_version": "test",
                                     "envd_version": "test"},
                "rootfs_layers": [{"Managed": self.disk},
                                  {"External": {"digest": "", "size": 0, "repo_blob_url": ""}},
                                  {"Managed": self.disk}],
                "memory_layers": [self.mem], "attached_drives": [],
            }
        }))
        self.cmd = [sys.executable, str(Path(pool.__file__).resolve()), "--state", str(self.state)]
        self.publish = ["publish", "--repository", str(self.repo), "--snapshot", self.snapshot,
                        "--budget-mib", "16", "--backend", "file"]

    def layer(self, data):
        digest = "sha256:" + hashlib.sha256(data).hexdigest()
        layer_path(self.repo, digest).write_bytes(data)
        return {"digest": digest, "size": len(data)}

    def command(self, *args, success=True):
        p = subprocess.run(self.cmd + list(args), capture_output=True, timeout=10)
        self.assertEqual(p.returncode == 0, success, p.stderr)
        return p

    def index(self):
        raw = (self.state / "index.json").read_bytes()
        self.assertNotIn(b"never expose", raw)
        return json.loads(raw)

    @contextlib.contextmanager
    def reader(self, name):
        node = self.root / name
        with subprocess.Popen(self.cmd + ["serve", "--node", str(node)], stdout=subprocess.PIPE) as proc:
            try:
                deadline = time.monotonic() + 5
                while not (node / "index.json").is_file():
                    self.assertIsNone(proc.poll())
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.01)
                yield str(node / "read.sock")
            finally:
                proc.terminate()
                proc.wait(timeout=5)
                self.assertEqual(proc.returncode, 0)
                self.assertFalse((node / "read.sock").exists())
                self.assertFalse((node / "index.json").exists())

    def fetch(self, path, entry, block, snapshot=None):
        with socket.socket(socket.AF_UNIX) as conn:
            conn.settimeout(3)
            conn.connect(path)
            conn.sendall(pool.REQUEST.pack(bytes.fromhex(entry["token"]), uuid.UUID(snapshot or self.snapshot).bytes, block))
            with conn.makefile("rb") as f:
                return f.read()

    def lifecycle(self):
        self.command(*self.publish)
        index = self.index()
        generation = index["generation"]
        self.assertEqual(pool.summary(index)["allocated_bytes"], 8 * pool.MIB)
        if index["backend"] == "ub":
            audit = json.loads(self.command("audit").stdout)
            self.assertEqual(len(audit["exports"]), 2)
            self.assertEqual([e["mem_num"] for e in audit["exports"]], [1, 1])
            self.assertEqual(len({e["mem_ids_sha256"] for e in audit["exports"]}), 2)
        else:
            self.command("audit", success=False)
        disk, mem = index["entries"]
        self.assertEqual([e["role"] for e in index["entries"]], ["rootfs", "memory"])
        cleanup = ["destroy", "--drained-generation", generation]
        with self.reader("a") as a, self.reader("b") as b:
            for node in (a, b):
                self.assertEqual(self.fetch(node, disk, 0), b"disk")
                self.assertEqual(self.fetch(node, mem, 0), self.data[:pool.BLOCK])
                self.assertEqual(self.fetch(node, mem, 1), self.data[pool.BLOCK:])
                self.assertEqual(self.fetch(node, mem, 2), b"")
                self.assertEqual(self.fetch(node, disk, 0, str(uuid.uuid4())), b"")
                self.assertEqual(self.fetch(node, {"token": "00" * 16}, 0), b"")
                result = self.command("verify", "--node", str(Path(node).parent))
                self.assertEqual(json.loads(result.stdout)["verified_bytes"],
                                 {"rootfs": 4, "memory": len(self.data)})
            self.command(*cleanup, success=False)
        self.command(*self.publish)
        self.assertEqual(index, self.index())
        self.command("destroy", "--drained-generation", "00" * 16, success=False)
        self.command(*cleanup)
        self.assertFalse([p for p in self.state.iterdir() if p.suffix != ".lock"])

    def test_two_readers_and_drain(self):
        self.lifecycle()

    @unittest.skipUnless(os.environ.get("UBS_INCLUDE"), "set UBS_INCLUDE to the SDK header directory")
    def test_bridge_with_sdk_double(self):
        here = Path(__file__).resolve().parent
        bridge = self.root / "double.so"
        subprocess.run(["g++", "-shared", "-fPIC", "-std=c++17", "-Wall", "-Wextra", "-Werror",
                        "-I" + os.environ["UBS_INCLUDE"], f'-DTEST_POOL_DIR="{self.root}"',
                        str(here / "ubs_bridge.cpp"),
                        str(here / "tests/sdk_double.cpp"), "-o", str(bridge)], check=True)
        self.cmd.extend(["--bridge", str(bridge)])
        self.publish[-1:] = ["ub", "--provider", "node-a"]
        self.lifecycle()
        self.hot_add_revoke_gc_and_republish()

    def test_verify_catches_corrupt_pool(self):
        self.command(*self.publish)
        with self.reader("a"):
            with (self.state / ("aenv_" + self.index()["entries"][0]["token"])).open("r+b") as segment:
                segment.write(b"!")
            self.command("verify", "--node", str(self.root / "a"), success=False)

    def test_role_filter(self):
        for role in ("rootfs", "memory"):
            self.command(*self.publish, "--role", role)
            index = self.index()
            self.assertEqual([e["role"] for e in index["entries"]], [role])
            self.command("destroy", "--drained-generation", index["generation"])

    def test_budget_and_wrong_digest_rollback(self):
        self.command(*self.publish, "--budget-mib", "1", success=False)
        self.assertFalse((self.state / "index.json").exists())
        layer_path(self.repo, self.disk["digest"]).write_bytes(b"oops")
        self.command(*self.publish, success=False)
        self.assertFalse([p for p in self.state.iterdir() if p.suffix != ".lock"])

    def test_bad_reference_and_missing_segment_fail_closed(self):
        self.record.write_text(self.record.read_text().replace(self.mem["digest"], "../untrusted"))
        self.command(*self.publish, success=False)
        self.command(*self.publish, "--role", "rootfs")
        (self.state / ("aenv_" + self.index()["entries"][0]["token"])).unlink()
        self.command("serve", "--node", str(self.root / "node"), success=False)
        self.assertFalse((self.root / "node/index.json").exists())

    def child(self):
        child = str(uuid.uuid4())
        path = self.record.with_name(child + ".json")
        record = json.loads(self.record.read_text())
        record["id"] = child
        record["committed"]["memory_layers"].append(self.layer(b"child delta"))
        path.write_text(json.dumps(record))
        return child

    def wait_for_update(self, *sockets):
        expected = (self.state / "index.json").read_bytes()
        deadline = time.monotonic() + 5
        for sock in sockets:
            while (Path(sock).parent / "index.json").read_bytes() != expected:
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.01)

    def test_gc_waits_for_reader_to_unmap_after_retirement(self):
        self.command(*self.publish)
        node = self.root / "stopped"
        with subprocess.Popen(self.cmd + ["serve", "--node", str(node)], stdout=subprocess.PIPE) as reader:
            try:
                deadline = time.monotonic() + 5
                while not (node / "index.json").is_file():
                    self.assertLess(time.monotonic(), deadline)
                    self.assertIsNone(reader.poll())
                    time.sleep(0.01)
                reader.send_signal(signal.SIGSTOP)
                self.assertTrue(os.WIFSTOPPED(os.waitpid(reader.pid, os.WUNTRACED)[1]))
                self.command("retire", "--snapshot", self.snapshot)
                self.assertEqual(json.loads(self.command("gc").stdout)["pending_free_bytes"], 8 * pool.MIB)
                self.assertEqual(len(list(self.state.glob("aenv_*"))), 2)
                reader.send_signal(signal.SIGCONT)
                self.wait_for_update(node / "read.sock")
                self.assertEqual(json.loads(self.command("gc").stdout)["allocated_bytes"], 0)
            finally:
                reader.send_signal(signal.SIGCONT)
                reader.terminate()
                reader.wait(timeout=5)

    def test_hot_add_revoke_gc_and_republish(self):
        self.hot_add_revoke_gc_and_republish()

    def hot_add_revoke_gc_and_republish(self):
        child = self.child()
        self.command(*self.publish)
        parent = self.index()
        disk, mem = parent["entries"]
        with self.reader("a") as a, self.reader("b") as b:
            self.assertEqual(self.fetch(a, disk, 0, child), b"")
            self.command(*self.publish, "--snapshot", child)
            self.wait_for_update(a, b)
            status = json.loads(self.command("status").stdout)
            self.assertEqual(status["layers"], 3)
            self.assertEqual(status["allocated_bytes"], 12 * pool.MIB)
            self.assertEqual(status["reused_bytes"], len(self.data) + 4)
            self.assertEqual([x["refs"] for x in status["objects"]], [2, 2, 1])
            delta = self.index()["entries"][-1]
            for node in (a, b):
                self.assertEqual(self.fetch(node, mem, 0, child), self.data[:pool.BLOCK])
                self.assertEqual(self.fetch(node, delta, 0), b"")
                self.assertEqual(self.fetch(node, delta, 0, child), b"child delta")
                self.command("verify", "--node", str(Path(node).parent), "--snapshot", child)
            self.command("retire", "--snapshot", self.snapshot)
            self.wait_for_update(a, b)
            self.assertEqual(self.fetch(a, disk, 0), b"")
            self.assertEqual(self.fetch(b, disk, 0, child), b"disk")
            self.command("retire", "--snapshot", child)
            self.wait_for_update(a, b)
            self.assertEqual(self.fetch(b, disk, 0, child), b"")
            self.assertEqual(json.loads(self.command("gc").stdout)["allocated_bytes"], 0)
            self.command(*self.publish)
            self.wait_for_update(a, b)
            self.assertEqual(self.fetch(b, disk, 0), b"")
            self.assertEqual(self.fetch(b, self.index()["entries"][0], 0), b"disk")

    def test_rollback_does_not_grant_child_or_overwrite_live_index(self):
        self.command(*self.publish)
        initial = self.index()
        child = self.child()
        self.command(*self.publish, "--snapshot", child, "--budget-mib", "8", success=False)
        self.assertEqual(self.index(), initial)
        self.command(*self.publish, "--role", "memory", success=False)
        self.command(*self.publish, "--provider", "different", success=False)
        delta = self.layer(b"child delta")
        layer_path(self.repo, delta["digest"]).write_bytes(b"X" * delta["size"])
        self.command(*self.publish, "--snapshot", child, success=False)
        self.assertEqual(self.index(), initial)
        self.assertEqual(len(list(self.state.glob("aenv_*"))), 2)
        self.assertFalse((self.state / "pending.json").exists())

    def test_unconfirmed_mapping_survives_gc_and_blocks_destroy(self):
        self.command(*self.publish)
        entry = self.index()["entries"][0]
        orphan = self.state / ("pins-" + entry["token"]) / "orphan"
        orphan.write_text("simulated crashed reader")
        self.command("retire", "--snapshot", self.snapshot)
        self.assertEqual(json.loads(self.command("gc").stdout)["pending_free_bytes"], 4 * pool.MIB)
        self.command("destroy", "--drained-generation", self.index()["generation"], success=False)
        self.assertTrue((self.state / ("aenv_" + entry["token"])).exists())
        orphan.unlink()
        self.assertEqual(json.loads(self.command("gc").stdout)["allocated_bytes"], 0)

    def test_reconcile_never_frees_a_live_or_ambiguous_object(self):
        self.command(*self.publish)
        entry = self.index()["entries"][0]
        pending = self.state / "pending.json"
        journal = dict(action="allocate", operation=uuid.uuid4().hex, objects=[entry],
                       provider=None, backend="file")
        pending.write_text(json.dumps(journal))
        self.command("reconcile", "--operation", "stale", success=False)
        with self.reader("a"):
            self.command("reconcile", "--operation", journal["operation"], success=False)
        self.command("reconcile", "--operation", journal["operation"])
        segment = self.state / ("aenv_" + entry["token"])
        self.assertTrue(segment.exists())
        self.command("retire", "--snapshot", self.snapshot)
        journal.update(action="free", operation=uuid.uuid4().hex)
        pending.write_text(json.dumps(journal))
        self.command("reconcile", "--operation", journal["operation"], success=False)
        self.assertTrue(segment.exists())
        self.assertTrue(pending.exists())
        segment.unlink()  # simulate successful SDK free before interrupted index update
        self.command("reconcile", "--operation", journal["operation"])
        self.assertFalse(pending.exists())
        self.assertEqual(len(self.index()["retired"]), 1)
        self.assertEqual(json.loads(self.command("gc").stdout)["allocated_bytes"], 0)

    def test_pending_journal_fences_writes(self):
        self.command(*self.publish)
        previous = self.index()
        (self.state / "pending.json").write_text("{}")
        self.command("gc", success=False)
        self.command("retire", "--snapshot", self.snapshot, success=False)
        self.assertEqual(self.index(), previous)

    @unittest.skipUnless(os.environ.get("UB_POOL_TEST_SERVER"), "set UB_POOL_TEST_SERVER to built server")
    def test_sync_posix_catalog(self):
        server = os.environ["UB_POOL_TEST_SERVER"]
        config = self.root / "config.toml"
        config.write_text(f'[backend.posix_fs]\nsnapshot_store = "{self.root}"\n')
        env = {k: v for k, v in os.environ.items() if not k.startswith("AENV_")}
        env.update(AENV_HOME_PATH=str(self.root / "home"),
                   AENV_RUNTIME_PATH=str(self.root / "run"), AENV_TEST_STATE_DIR=str(self.root),
                   AENV_TEST_DEPS_PATH=str(self.root / "deps"))
        allow = self.root / "allow"
        child = self.child()
        child_path = self.record.with_name(child + ".json")
        child_record = json.loads(child_path.read_text())
        child_path.write_text(json.dumps(dict(child_record, committed=None)))
        sync = ["sync", "--backend", "file", "--server", server, "--config", str(config),
                "--repository", str(self.repo), "--budget-mib", "16", "--allowlist", str(allow)]

        def run(*extra, success=True):
            p = subprocess.run(self.cmd + sync + list(extra), env=env, timeout=10, capture_output=True)
            self.assertEqual(p.returncode == 0, success, p.stderr)
            if success:
                return json.loads(p.stdout)

        allow.write_text("")
        self.assertEqual(run()["layers"], 0)
        allow.write_text(self.snapshot + "\n" + child + "\n")
        self.assertEqual(run()["snapshots"], [self.snapshot])
        before = self.index()
        child_path.write_text(json.dumps(child_record))

        # A committed record whose layer is missing must not block the valid child.
        missing = str(uuid.uuid4())
        bad_path = self.record.with_name(missing + ".json")
        bad_record = json.loads(self.record.read_text())
        bad_record["id"] = missing
        bad_record["committed"]["memory_layers"][0]["digest"] = "sha256:" + "0" * 64
        bad_path.write_text(json.dumps(bad_record))
        allow.write_text(self.snapshot + "\n" + child + "\n" + missing + "\n")
        run(success=False)
        self.assertEqual(len(self.index()["entries"]), 3)
        allow.write_text(self.snapshot + "\n" + child + "\n")
        self.assertEqual(run()["layers"], 3)
        self.assertEqual(before["entries"][0]["token"], self.index()["entries"][0]["token"])
        before = self.index()
        run("--server", "/missing/binary", success=False)
        self.assertEqual(before, self.index())
        allow.write_text(child + "\n")
        self.assertEqual(run()["snapshots"], [child])
        child_path.write_text(json.dumps(dict(child_record, deleting=True)))
        self.assertEqual(run()["allocated_bytes"], 0)

    def test_ub_never_defaults_to_file(self):
        self.command(*self.publish, "--backend", "ub", "--provider", "node-a", success=False)
        self.assertFalse((self.state / "index.json").exists())


if __name__ == "__main__":
    unittest.main()
