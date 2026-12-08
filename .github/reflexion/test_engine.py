import json
from pathlib import Path
import subprocess
import sys
import unittest
from engine import retrieve, validate

ROOT = Path(__file__).resolve().parents[2]
ENGINE = Path(__file__).with_name("engine.py")
STORE = ENGINE.with_name("lessons.json")

def lesson(id="a", **kw):
    return dict(dict(id=id, tags=["docker"], trigger="build failure",
        evidence="a"*40, action="inspect build logs", status="approved",
        supersedes=None), **kw)

class EngineTests(unittest.TestCase):
    def test_relevance(self):
        a = lesson()
        self.assertEqual(retrieve([a], "docker"), [a])
        self.assertEqual(retrieve([a], "unrelated"), [])
    def test_budget(self):
        self.assertEqual(retrieve([lesson()], "docker", budget=2), [])
        self.assertEqual(retrieve([lesson()], "docker", limit=0), [])
    def test_invalid_budget(self):
        for budget in (-1, 0, 1):
            with self.assertRaises(ValueError):
                retrieve([], "docker", budget=budget)
        with self.assertRaises(ValueError):
            retrieve([], "docker", limit=-1)
    def test_credential_screen(self):
        for action in ("token=" + "x"*24, "-----BEGIN PRIVATE KEY-----", "ghp_" + "x"*30):
            with self.assertRaisesRegex(ValueError, "Potential credential"):
                validate([lesson(action=action)])
    def test_candidate(self):
        self.assertEqual(retrieve([lesson(status="candidate")], "docker"), [])
    def test_supersession(self):
        a = lesson()
        b = lesson("b", action="inspect failed build step", supersedes="a")
        self.assertEqual(retrieve([a,b], "docker"), [b])
    def test_duplicate(self):
        with self.assertRaises(ValueError):
            validate([lesson(), lesson("b", action="Inspect build logs!")])
    def test_malformed(self):
        with self.assertRaises(ValueError):
            validate([{}])
    def test_order(self):
        a = lesson()
        b = lesson("b", action="verify build output")
        self.assertEqual(retrieve([b,a], "docker"), [a,b])

class EngineCliTests(unittest.TestCase):
    def run_cli(self, *args, stdin=None):
        return subprocess.run(
            [sys.executable, str(ENGINE), *args],
            cwd=ROOT,
            input=stdin,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=5,
            check=False,
        )

    def test_validate_stdin(self):
        row = dict(id="synthetic", tags=["test"], trigger="café input",
            evidence="a"*40, action="validate input", status="candidate",
            supersedes=None)
        store_before = STORE.read_bytes()
        result = self.run_cli("validate", "--stdin",
            stdin=json.dumps([row], ensure_ascii=False).encode("utf-8"))
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, b"OK\n")
        self.assertEqual(result.stderr, b"")
        self.assertEqual(STORE.read_bytes(), store_before)

    def test_validate_stdin_rejects_malformed_json(self):
        for payload in (b"", b'{"synthetic-marker":', b"[" * 10000 + b"]" * 10000):
            with self.subTest(payload=payload[:8]):
                result = self.run_cli("validate", "--stdin", stdin=payload)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stdout, b"")
                self.assertEqual(result.stderr, b"Expected UTF-8 lesson JSON on stdin\n")

    def test_validate_stdin_rejects_invalid_utf8(self):
        result = self.run_cli("validate", "--stdin", stdin=b"\xff")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, b"")
        self.assertEqual(result.stderr, b"Expected UTF-8 lesson JSON on stdin\n")

    def test_validate_stdin_rejects_oversized_input(self):
        result = self.run_cli("validate", "--stdin",
            stdin=b" " * (1_048_576 + 1))
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, b"")
        self.assertEqual(result.stderr, b"JSON input exceeds 1 MiB\n")

    def test_validate_stdin_rejects_query(self):
        for query in ("synthetic", ""):
            with self.subTest(query=query):
                result = self.run_cli("validate", query, "--stdin", stdin=b"[]")
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stdout, b"")
                self.assertEqual(result.stderr, b"--stdin requires validate without a query\n")

    def test_validate_default_store(self):
        result = self.run_cli("validate")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, b"OK\n")
        self.assertEqual(result.stderr, b"")

    def test_retrieve_default_store(self):
        result = self.run_cli("retrieve", "test")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, b"[]\n")
        self.assertEqual(result.stderr, b"")

    def test_stdin_is_not_available_for_retrieval(self):
        result = self.run_cli("retrieve", "--stdin")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, b"")
        self.assertEqual(result.stderr, b"--stdin is only supported with validate\n")

if __name__ == "__main__":
    unittest.main()
