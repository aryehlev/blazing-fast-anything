import unittest

import catalog


class UniqueTags(unittest.TestCase):
    def test_order_and_duplicates(self):
        self.assertEqual(catalog.unique_tags(["b", "a", "b", "c", "a"]), ["b", "a", "c"])

    def test_empty(self):
        self.assertEqual(catalog.unique_tags([]), [])

    def test_unhashable_items(self):
        self.assertEqual(catalog.unique_tags([[1], [2], [1]]), [[1], [2]])

    def test_equal_but_distinct(self):
        self.assertEqual(catalog.unique_tags([1, 1.0, True, 2]), [1, 2])


if __name__ == "__main__":
    unittest.main()
