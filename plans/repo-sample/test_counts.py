import unittest

from inventory_counts import count_orders
from report_workload import render_report


class Counts(unittest.TestCase):
    def test_missing_repeated_and_unchanged(self):
        data = [2, 1, 2, 0]
        queries = [0, 3, 2, 2]
        self.assertEqual(count_orders(data, queries), [1, 0, 2, 2])
        self.assertEqual((data, queries), ([2, 1, 2, 0], [0, 3, 2, 2]))

    def test_empty(self):
        self.assertEqual(count_orders([], [1]), [0])
        self.assertEqual(count_orders([1], []), [])

    def test_pipeline(self):
        self.assertEqual(render_report(), 4096 + 2 * 14)
