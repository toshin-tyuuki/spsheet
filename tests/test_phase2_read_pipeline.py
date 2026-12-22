"""Acceptance for the shared GUI worker without a display or Google connection."""

import threading
import time
import unittest
from types import SimpleNamespace

from spsheet_core.review_style import ThreadWorker


class RootStub:
    def __init__(self):
        self.timers = {}
        self.next = 0

    def after(self, _delay, callback):
        self.next += 1
        self.timers[self.next] = callback
        return self.next

    def after_cancel(self, timer):
        self.timers.pop(timer, None)

    def bind(self, _event, callback, **_kw):
        self.destroyed = callback

    def tick(self):
        key = next(iter(self.timers))
        self.timers.pop(key)()


def pump_until(case, root, predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        if root.timers:
            root.tick()
        else:
            time.sleep(0.002)
        if time.monotonic() > deadline:
            case.fail("condition not met")


class ReadWorkerAcceptance(unittest.TestCase):
    def test_shared_worker_delivers_once_and_never_polls_idle_or_destroyed(self):
        root = RootStub()
        worker = ThreadWorker(root)
        self.assertFalse(root.timers)
        delivered = []
        gate = threading.Event()

        def slow():
            gate.wait(5)
            return 7

        worker.submit(slow, lambda out, err: delivered.append((out, err)))
        # Still running: a poll is scheduled, but nothing is delivered yet.
        self.assertEqual(delivered, [])
        self.assertTrue(root.timers)
        gate.set()
        pump_until(self, root, lambda: delivered == [(7, None)])
        # Delivered exactly once, and no idle polling is left behind.
        time.sleep(0.05)
        while root.timers:
            root.tick()
        self.assertEqual(delivered, [(7, None)])
        self.assertFalse(root.timers)

        # Destroying the root suppresses delivery of already-queued work.
        gate2 = threading.Event()

        def slow2():
            gate2.wait(5)
            return 8

        worker.submit(slow2, lambda out, err: delivered.append((out, err)))
        root.destroyed(SimpleNamespace(widget=root))
        gate2.set()
        time.sleep(0.1)
        while root.timers:
            root.tick()
        self.assertEqual(delivered, [(7, None)])
        self.assertFalse(root.timers)
        # Submissions after destruction are dropped.
        worker.submit(lambda: 9, lambda out, err: delivered.append((out, err)))
        time.sleep(0.05)
        self.assertEqual(delivered, [(7, None)])
        self.assertFalse(root.timers)

    def test_serialized_worker_runs_and_delivers_in_submission_order(self):
        root = RootStub()
        worker = ThreadWorker(root)
        gate = threading.Event()
        started = []
        delivered = []

        def first():
            started.append(1)
            gate.wait(5)
            return 1

        def later(number):
            started.append(number)
            return number

        worker.submit(first, lambda out, err: delivered.append(out))
        worker.submit(lambda: later(2), lambda out, err: delivered.append(out))
        worker.submit(lambda: later(3), lambda out, err: delivered.append(out))
        # The single worker is busy with the first job: nothing else has run,
        # even though the later jobs would finish instantly on their own.
        time.sleep(0.2)
        self.assertEqual(started, [1])
        self.assertEqual(delivered, [])
        gate.set()
        pump_until(self, root, lambda: delivered == [1, 2, 3])
        self.assertEqual(started, [1, 2, 3])

    def test_destroyed_worker_never_runs_queued_work(self):
        root = RootStub()
        worker = ThreadWorker(root)
        gate = threading.Event()
        ran = []

        def first():
            gate.wait(5)
            ran.append(1)
            return 1

        def second():
            ran.append(2)
            return 2

        worker.submit(first, lambda out, err: ran.append(("done", out)))
        worker.submit(second, lambda out, err: ran.append(("done", out)))
        # Let the worker pick up the first job, then destroy the root while
        # the second job is still queued behind it.
        deadline = time.monotonic() + 5
        while worker.thread is None or worker.jobs.qsize() > 1:
            time.sleep(0.002)
            if time.monotonic() > deadline:
                self.fail("worker did not start")
        root.destroyed(SimpleNamespace(widget=root))
        gate.set()
        time.sleep(0.2)
        while root.timers:
            root.tick()
        # The running job may finish, but its callback is suppressed and the
        # queued job never runs.
        self.assertNotIn(2, ran)
        self.assertFalse(any(isinstance(item, tuple) for item in ran))
