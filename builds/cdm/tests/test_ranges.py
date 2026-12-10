import unittest

from cdm.ranges import (
    IntervalIndex,
    clamp_intervals,
    intersect_intervals,
    interval_length,
    normalize_intervals,
    parse_byte_range,
    parse_range_specs,
    parse_slice,
    split_intervals,
    subtract_intervals,
)
from cdm.util import UsageError


class RangeParsingTests(unittest.TestCase):
    def test_inclusive_range(self):
        self.assertEqual(parse_byte_range("10-19", 100), (10, 20))
        self.assertEqual(parse_byte_range("0-0", 100), (0, 1))

    def test_open_ended(self):
        self.assertEqual(parse_byte_range("90-", 100), (90, 100))
        with self.assertRaises(UsageError):
            parse_byte_range("90-")

    def test_suffix(self):
        self.assertEqual(parse_byte_range("-10", 100), (90, 100))
        self.assertEqual(parse_byte_range("-1000", 100), (0, 100))
        with self.assertRaises(UsageError):
            parse_byte_range("-0", 100)
        with self.assertRaises(UsageError):
            parse_byte_range("-1")

    def test_clipping(self):
        self.assertEqual(parse_byte_range("90-200", 100), (90, 100))

    def test_single_byte(self):
        self.assertEqual(parse_byte_range("42", 100), (42, 43))

    def test_errors(self):
        for spec in ("", "abc", "20-10", "100-", "200-300"):
            with self.subTest(spec=spec), self.assertRaises(UsageError):
                parse_byte_range(spec, 100)

    def test_specs_normalized(self):
        self.assertEqual(
            parse_range_specs(["0-9,5-14", "20-29"], 100),
            [(0, 15), (20, 30)],
        )

    def test_percent_ranges(self):
        self.assertEqual(parse_byte_range("0%-50%", 100), (0, 50))
        self.assertEqual(parse_byte_range("50%-100%", 100), (50, 100))
        self.assertEqual(parse_byte_range("0%-25%", 100), (0, 25))
        self.assertEqual(parse_byte_range("12.5%-50%", 100), (12, 50))
        self.assertEqual(parse_byte_range("0%-", 100), (0, 100))
        self.assertEqual(parse_byte_range("-25%", 100), (75, 100))
        with self.assertRaises(UsageError):
            parse_byte_range("60%-40%", 100)
        with self.assertRaises(UsageError):
            parse_byte_range("0%-50%")
        with self.assertRaises(UsageError):
            parse_byte_range("101%-", 100)

    def test_slices(self):
        self.assertEqual(parse_byte_range("1/2", 100), (0, 50))
        self.assertEqual(parse_byte_range("2/2", 100), (50, 100))
        self.assertEqual(parse_byte_range("3/6", 100), (33, 50))
        self.assertEqual(parse_slice("1/3", 100), (0, 33))
        self.assertEqual(parse_slice("2/3", 100), (33, 66))
        self.assertEqual(parse_slice("3/3", 100), (66, 100))
        self.assertEqual(parse_range_specs(["1/2", "2/2"], 101), [(0, 101)])
        for spec in ("0/2", "3/2", "1/0", "half"):
            with self.subTest(spec=spec), self.assertRaises(UsageError):
                parse_slice(spec, 100)
        with self.assertRaises(UsageError):
            parse_slice("1/2", 0)


class IntervalTests(unittest.TestCase):
    def test_normalize(self):
        self.assertEqual(
            normalize_intervals([(5, 10), (0, 3), (3, 4), (20, 30), (25, 25)]),
            [(0, 4), (5, 10), (20, 30)],
        )

    def test_intersect(self):
        self.assertEqual(
            intersect_intervals([(0, 10), (20, 30)], [(5, 25)]),
            [(5, 10), (20, 25)],
        )

    def test_subtract(self):
        self.assertEqual(
            subtract_intervals([(0, 100)], [(0, 10), (90, 100), (40, 50)]),
            [(10, 40), (50, 90)],
        )

    def test_length_and_clamp(self):
        self.assertEqual(interval_length([(0, 10), (20, 25)]), 15)
        self.assertEqual(clamp_intervals([(-5, 10), (95, 120)], 100), [(0, 10), (95, 100)])

    def test_split(self):
        self.assertEqual(split_intervals([(0, 10)], 3), [(0, 3), (3, 6), (6, 9), (9, 10)])

    def test_interval_index(self):
        index = IntervalIndex([(0, 10), (20, 30), (40, 50)])
        self.assertEqual(index.intersect(5, 25), [(5, 10), (20, 25)])
        self.assertEqual(index.intersect(10, 20), [])
        self.assertEqual(index.intersect(35, 45), [(40, 45)])


if __name__ == "__main__":
    unittest.main()
