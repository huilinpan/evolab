import unittest
from catalog import inventory
from tally import counts


class Stock(unittest.TestCase):
    def test_empty(self):
        self.assertEqual(inventory([], [7, 8]), [0, 0])

    def test_missing(self):
        self.assertEqual(counts([2, 1], [3, 2]), [0, 1])

    def test_order(self):
        items = [1, 1, 7, 3, 1]
        keys = [1, 7, 0, 7]
        self.assertEqual(inventory(items, keys), [3, 1, 0, 1])
        self.assertEqual((items, keys), ([1, 1, 7, 3, 1], [1, 7, 0, 7]))
