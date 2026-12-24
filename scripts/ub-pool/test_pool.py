"""Unprivileged lifecycle tests. An optional bridge exercises the SDK ABI double."""
import contextlib
import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import uuid

import pool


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
            "committed": {
                "rootfs_layers": [{"Managed": self.disk}, {"External": {}}, {"Managed": self.disk}],
                "memory_layers": [self.mem], "attached_drives": [{"layers": [self.disk]}],
            }
        }))
        self.cmd = [sys.executable, str(Path(pool.__file__).resolve()), "--state", str(self.state)]
        self.publish = ["publish", "--repository", str(self.repo), "--snapshot", self.snapshot,
                        "--budget-mib", "4", "--backend", "file"]

    def layer(self, data):
        digest = "sha256:" + hashlib.sha256(data).hexdigest()
        pool.layer_path(self.repo, digest).write_bytes(data)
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

    def fetch(self, path, generation, slot, block):
        with socket.socket(socket.AF_UNIX) as conn:
            conn.settimeout(3)
            conn.connect(path)
            conn.sendall(pool.REQUEST.pack(bytes.fromhex(generation), slot, block))
            with conn.makefile("rb") as f:
                return f.read()

    def lifecycle(self):
        self.command(*self.publish)
        index = self.index()
        generation = index["generation"]
        self.assertEqual(index["allocated"], 4 * pool.MIB)
        self.assertEqual([e["role"] for e in index["entries"]], ["rootfs", "memory"])
        cleanup = ["destroy", "--drained-generation", generation]
        with self.reader("a") as a, self.reader("b") as b:
            for node in (a, b):
                self.assertEqual(self.fetch(node, generation, 0, 0), b"disk")
                self.assertEqual(self.fetch(node, generation, 1, 0), self.data[:pool.BLOCK])
                self.assertEqual(self.fetch(node, generation, 1, 1), self.data[pool.BLOCK:])
                self.assertEqual(self.fetch(node, generation, 1, 2), b"")
                self.assertEqual(self.fetch(node, generation, 2, 0), b"")
                self.assertEqual(self.fetch(node, "00" * 16, 0, 0), b"")
                result = self.command("verify", "--node", str(Path(node).parent))
                self.assertEqual(json.loads(result.stdout)["verified_bytes"],
                                 {"rootfs": 4, "memory": len(self.data)})
            self.command(*cleanup, success=False)
        self.command(*self.publish, success=False)
        self.command("destroy", "--drained-generation", "00" * 16, success=False)
        self.command(*cleanup)
        self.assertEqual(list(self.state.iterdir()), [self.state / "pool.lock"])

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

    def test_verify_catches_corrupt_pool(self):
        self.command(*self.publish)
        with self.reader("a"):
            with (self.state / ("aenv_" + self.index()["generation"])).open("r+b") as segment:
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
        pool.layer_path(self.repo, self.disk["digest"]).write_bytes(b"oops")
        self.command(*self.publish, success=False)
        self.assertEqual(list(self.state.iterdir()), [self.state / "pool.lock"])

    def test_bad_reference_and_missing_segment_fail_closed(self):
        self.record.write_text(self.record.read_text().replace(self.mem["digest"], "../untrusted"))
        self.command(*self.publish, success=False)
        self.command(*self.publish, "--role", "rootfs")
        (self.state / ("aenv_" + self.index()["generation"])).unlink()
        self.command("serve", "--node", str(self.root / "node"), success=False)
        self.assertFalse((self.root / "node/index.json").exists())

    def test_ub_never_defaults_to_file(self):
        self.command(*self.publish, "--backend", "ub", "--provider", "node-a", success=False)
        self.assertFalse((self.state / "index.json").exists())


if __name__ == "__main__":
    unittest.main()
