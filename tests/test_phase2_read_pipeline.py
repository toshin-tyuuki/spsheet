"""Acceptance for the shared GUI worker without a display or Google connection."""
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from spsheet_get import review_cells


class RootStub:
    def __init__(self):
        self.timers = {}
        self.next = 0

    def after(self, _delay, callback):
        self.next += 1
        self.timers[self.next] = callback
        return self.next

    def after_cancel(self, timer):
        del self.timers[timer]

    def bind(self, _event, callback, **_kw):
        self.destroyed = callback

    def tick(self):
        key = next(iter(self.timers))
        self.timers.pop(key)()


class ReadWorkerAcceptance(unittest.TestCase):
    def test_shared_worker_delivers_once_and_never_polls_idle_or_destroyed(self):
        root = RootStub()
        worker = review_cells.ThreadWorker(root)
        self.assertFalse(root.timers)
        delivered = []
        slow = []
        with patch.object(review_cells.threading, "Thread", side_effect=lambda target, **_kw:
                          SimpleNamespace(start=lambda: slow.append(target))):
            worker.submit(lambda: 7, lambda out, err: delivered.append((out, err)))
            root.tick()
            self.assertEqual((len(root.timers), delivered), (1, []))
            slow.pop()()
            root.tick()
            self.assertEqual(delivered, [(7, None)])
            self.assertFalse(root.timers)
            worker.submit(lambda: 8, lambda out, err: delivered.append((out, err)))
            root.destroyed(SimpleNamespace(widget=root))
            slow.pop()()
        self.assertEqual(delivered, [(7, None)])
        self.assertFalse(root.timers)
