"""The saved session in pieces, and the lock that keeps two processes apart. No real keyring."""
from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fakes import MemoryKeyring, temp_dir, use_temp_config
from keyring.errors import KeyringError, PasswordDeleteError

from infinitebacklog_mcp.auth import Tokens
from infinitebacklog_mcp.registry import OpError
from infinitebacklog_mcp.store import SERVICE, FileLock, Session, SessionStore, config_dir

TESTS = Path(__file__).resolve().parent


def session(mark: str = "a", size: int = 3000, **fields) -> Session:
    return Session(Tokens(mark * size, mark.upper() * size, 1234.5), **fields)


def run_two(mode: str, folder: Path) -> list[str]:
    """Start process_worker.py twice, release both together, and return what each printed."""
    path = os.pathsep.join(filter(None, [str(TESTS.parent / "src"), str(TESTS), os.environ.get("PYTHONPATH", "")]))
    env = {**os.environ, "PYTHONPATH": path}
    workers = [
        subprocess.Popen(
            [sys.executable, str(TESTS / "process_worker.py"), mode, str(folder), name],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        for name in ("a", "b")
    ]
    deadline = time.monotonic() + 20
    while not all((folder / f"ready-{name}").exists() for name in ("a", "b")):
        if time.monotonic() > deadline or any(w.poll() is not None for w in workers):
            break
        time.sleep(0.01)
    (folder / "go").write_text("", encoding="utf-8")
    printed = []
    for worker in workers:
        try:
            out, err = worker.communicate(timeout=25)
        except subprocess.TimeoutExpired:
            worker.kill()
            out, err = worker.communicate()
        if worker.returncode != 0:
            raise AssertionError(f"worker failed with {worker.returncode}: {err[-2000:]}")
        printed.append(out)
    return printed


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.ring = MemoryKeyring()
        self.store = SessionStore(self.ring)

    def pieces(self):
        return sorted(service for service, _ in self.ring.entries if service != SERVICE)

    def test_a_long_session_survives_save_and_load_within_the_entry_limit(self):
        saved = session(user_id=7, username="tester", review_language="de", currency={"code": "EUR", "sign": "\u20ac"})
        self.store.save(saved)
        self.assertEqual(self.store.load(), saved)
        self.assertGreater(len(self.pieces()), 4)
        self.assertLessEqual(max(len(value) for value in self.ring.entries.values()), 1200)
        self.assertEqual({username for _, username in self.ring.entries}, {"session"})

    def test_a_second_save_leaves_no_old_pieces(self):
        self.store.save(session("a"))
        first = self.pieces()
        self.store.save(session("b", size=900))
        second = self.pieces()
        self.assertFalse(set(first) & set(second))
        self.assertEqual(len(second), 2)
        self.assertEqual(self.store.load(), session("b", size=900))

    def test_a_missing_or_altered_piece_loads_as_none(self):
        self.assertIsNone(self.store.load())
        self.store.save(session())
        key = (self.pieces()[1], "session")
        good = self.ring.entries[key]
        self.ring.entries[key] = "x" + good[1:]
        self.assertIsNone(self.store.load())
        del self.ring.entries[key]
        self.assertIsNone(self.store.load())

    def test_a_broken_head_loads_as_none(self):
        for head in ("not json", "[]", '{"v": 2}'):
            with self.subTest(head=head):
                self.ring.entries[(SERVICE, "session")] = head
                self.assertIsNone(self.store.load())

    def test_a_load_that_raced_a_save_reads_the_head_once_more(self):
        self.store.save(session("a"))
        old_head = self.ring.entries[(SERVICE, "session")]
        self.store.save(session("b"))
        answers = [old_head]
        real = self.ring.get_password

        def stale_first(service, username):
            if service == SERVICE and answers:
                return answers.pop()
            return real(service, username)

        with patch.object(self.ring, "get_password", stale_first):
            self.assertEqual(self.store.load(), session("b"))

    def test_a_reader_before_the_head_is_written_still_gets_the_old_session(self):
        self.store.save(session("a"))
        real = self.ring.set_password
        seen = []

        def watch(service, username, password):
            if service == SERVICE:
                seen.append(SessionStore(self.ring).load())
            real(service, username, password)

        with patch.object(self.ring, "set_password", watch):
            self.store.save(session("b"))
        self.assertEqual(seen, [session("a")])
        self.assertEqual(self.store.load(), session("b"))

    def test_a_save_that_fails_keeps_the_old_session_and_leaves_nothing_behind(self):
        self.store.save(session("a"))
        before = dict(self.ring.entries)
        real = self.ring.set_password

        def fail_at_head(service, username, password):
            if service == SERVICE:
                raise KeyringError("full")
            real(service, username, password)

        with patch.object(self.ring, "set_password", fail_at_head), self.assertRaises(OpError):
            self.store.save(session("b"))
        self.assertEqual(self.ring.entries, before)

    def test_old_pieces_that_cannot_be_removed_do_not_fail_the_save(self):
        self.store.save(session("a"))
        with patch.object(self.ring, "delete_password", side_effect=PasswordDeleteError("locked")):
            self.store.save(session("b"))
        self.assertEqual(self.store.load(), session("b"))

    def test_clear_removes_the_head_first_and_then_every_piece(self):
        self.store.save(session())
        order = []
        real = self.ring.delete_password

        def watch(service, username):
            order.append(service)
            real(service, username)

        with patch.object(self.ring, "delete_password", watch):
            self.store.clear()
        self.assertEqual(order[0], SERVICE)
        self.assertEqual(self.ring.entries, {})
        self.store.clear()  # nothing there is fine

    def test_missing_pieces_do_not_stop_clear_but_a_refused_removal_does(self):
        self.store.save(session())
        del self.ring.entries[(self.pieces()[0], "session")]
        self.store.clear()
        self.assertEqual(self.ring.entries, {})
        self.store.save(session())
        with patch.object(self.ring, "delete_password", side_effect=PasswordDeleteError("denied")):
            with self.assertRaises(OpError) as caught:
                self.store.clear()
        self.assertEqual(caught.exception.code, "keyring_unavailable")

    def test_a_keyring_that_cannot_be_used_says_so(self):
        windows_error = type("error", (Exception,), {"__module__": "pywintypes"})
        ctypes_error = type("error", (Exception,), {"__module__": "win32ctypes.pywin32.pywintypes"})
        for error in (KeyringError("locked"), windows_error(5, "CredRead"), ctypes_error(5, "CredRead")):
            for name, call in (
                ("get_password", self.store.load),
                ("set_password", lambda: self.store.save(session())),
                ("get_password", self.store.clear),
            ):
                with self.subTest(error=type(error).__module__, name=name):
                    with patch.object(self.ring, name, side_effect=error), self.assertRaises(OpError) as caught:
                        call()
                    self.assertEqual((caught.exception.code, caught.exception.failure),
                                     ("keyring_unavailable", "sign_in"))
                    self.assertTrue(caught.exception.hint)

    def test_other_errors_are_not_disguised(self):
        with patch.object(self.ring, "get_password", side_effect=RuntimeError("bug")), self.assertRaises(RuntimeError):
            self.store.load()

    def test_the_default_backend_is_the_keyring_module(self):
        import keyring

        self.assertIs(SessionStore()._backend, keyring)

    def test_tokens_never_show_in_repr(self):
        shown = repr(session("q", user_id=1))
        self.assertNotIn("qqqq", shown)
        self.assertNotIn("QQQQ", shown)


class ConfigDirTests(unittest.TestCase):
    def test_ib_config_dir_is_used_and_created(self):
        wanted = temp_dir() / "a" / "b"
        with patch.dict(os.environ, {"IB_CONFIG_DIR": str(wanted)}):
            self.assertEqual(config_dir(), wanted)
        self.assertTrue(wanted.is_dir())

    def test_the_default_is_under_the_home_folder(self):
        home = temp_dir()
        with patch.dict(os.environ, {"IB_CONFIG_DIR": ""}), patch.object(Path, "home", return_value=home):
            self.assertEqual(config_dir(), home / ".config" / "infinitebacklog")


class FileLockTests(unittest.TestCase):
    def setUp(self):
        self.folder = use_temp_config(self)
        self.path = self.folder / "x.lock"

    def test_a_held_lock_times_out_with_busy_and_is_free_again_afterwards(self):
        with FileLock(self.path, 1):
            started = time.monotonic()
            with self.assertRaises(OpError) as caught, FileLock(self.path, 0.2):
                pass
            self.assertGreaterEqual(time.monotonic() - started, 0.2)
        self.assertEqual((caught.exception.code, caught.exception.failure), ("busy", "api"))
        with FileLock(self.path, 0):
            pass
        self.assertTrue(self.path.exists())

    def test_threads_sharing_one_lock_take_turns(self):
        lock, inside, overlaps = FileLock(self.path, 10), [], []

        def work():
            for _ in range(5):
                with lock:
                    inside.append(1)
                    overlaps.append(len(inside))
                    time.sleep(0.002)
                    inside.pop()

        threads = [threading.Thread(target=work) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(overlaps, [1] * 20)

    def test_two_processes_counting_to_fifty_each_end_at_one_hundred(self):
        (self.folder / "counter").write_text("0", encoding="utf-8")
        run_two("count", self.folder)
        self.assertEqual((self.folder / "counter").read_text(encoding="utf-8"), "100")


if __name__ == "__main__":
    unittest.main()
