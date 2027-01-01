import unittest
from alerts import active_alerts


class Active(unittest.TestCase):
    def test_empty(self):
        self.assertEqual(active_alerts([]), [])

    def test_sources(self):
        data = [["api", "1", "open"], ["db", "1", "open"], ["api", "1", "open"]]
        self.assertEqual(active_alerts(data), [["api", "1"], ["db", "1"]])

    def test_closed(self):
        self.assertEqual(active_alerts([["db", "busy", "closed"]]), [])
