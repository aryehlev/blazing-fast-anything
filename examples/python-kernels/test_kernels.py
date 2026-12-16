import math
import unittest

import kernels


class KernelTests(unittest.TestCase):
    def test_sum_squares(self):
        self.assertEqual(kernels.sum_squares([1, 2, 3]), 14)
        self.assertEqual(kernels.sum_squares([]), 0)
        self.assertEqual(kernels.sum_squares([2**40, 2**40]), 2**81)  # beyond int64

    def test_bids(self):
        self.assertEqual(kernels.count_eligible_bids([1.0, 2.0, float("nan"), 3.0], 2.0), 2)

    def test_dot(self):
        self.assertEqual(kernels.dot([1.0, 2.0], [3.0, 4.0]), 11.0)
        with self.assertRaises(IndexError):
            kernels.dot([1.0, 2.0], [1.0])

    def test_collatz(self):
        self.assertEqual(kernels.collatz_steps(27), 111)

    def test_fnv(self):
        self.assertEqual(kernels.fnv1a32(b""), 0x811C9DC5)
        self.assertEqual(kernels.fnv1a32(b"a"), 0xE40C292C)

    def test_scale(self):
        xs = [1.0, 2.0]
        kernels.scale_in_place(xs, 2.0)
        self.assertEqual(xs, [2.0, 4.0])

    def test_rms(self):
        self.assertTrue(math.isclose(kernels.rms([3.0, 4.0]), math.sqrt(12.5)))
        with self.assertRaises(ZeroDivisionError):
            kernels.rms([])


if __name__ == "__main__":
    unittest.main()
