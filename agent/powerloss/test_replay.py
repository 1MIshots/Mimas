"""Checks for the log-writes parser and replay mark ordering, without root."""

import io
import struct
import unittest
from unittest.mock import patch

from run import DISCARD, END, Entry, FLUSH, MAGIC, MARK, read_trace, validate_marks


def padded(content):
    return content.ljust(512, b"\x00")


def trace(count, content):
    return io.BytesIO(padded(struct.pack("<QQQI", MAGIC, 1, count, 512)) + content)


def mark(name):
    name = name.encode() + b"\x00"
    return padded(struct.pack("<4Q", 0, 0, MARK, len(name)) + name)


def block(offset, length, flags=0):
    return padded(struct.pack("<4Q", offset, length, flags, 0))


class ReplayTest(unittest.TestCase):
    def test_reads_ordered_writes_flushes_and_marks(self):
        contents = mark("before") + block(2, 1) + b"x" * 512 + block(0, 0, FLUSH) + mark(END)
        self.assertEqual(read_trace(trace(4, contents), 4096), [
            Entry(mark="before"), Entry(offset=1024, data=b"x" * 512),
            Entry(flags=FLUSH), Entry(mark=END),
        ])

    def test_refuses_missing_payload_end_or_out_of_range_writes(self):
        cases = [
            (1, block(2, 2) + b"x" * 512, "short log-writes payload"),
            (1, mark("before"), "end marker"),
            (2, block(8, 1) + b"x" * 512 + mark(END), "exceeds the image"),
            (2, block(0, 1, DISCARD) + mark(END), "unexpected discard"),
            (2, block(0, 0, 1 << 10) + mark(END), "unknown log-writes flags"),
        ]
        for count, content, message in cases:
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                read_trace(trace(count, content), 4096)

    def test_refuses_entries_outside_the_allocated_log_image(self):
        source = trace(2, block(0, 2) + b"x" * 1024 + mark(END))
        with patch("run.LOG_SIZE", 2048), self.assertRaisesRegex(ValueError, "exceeds the log image"):
            read_trace(source, 4096)

    def test_checkpoint_can_preserve_the_same_state(self):
        expected = {"before": "old", "acked": "new", "checkpoint": "new"}
        validate_marks([Entry(mark=k) for k in (*expected, END)], expected)
        with self.assertRaisesRegex(RuntimeError, "did not change"):
            validate_marks([Entry(mark=k) for k in ("before", "acked", END)], {"before": "old", "acked": "old"})
        with self.assertRaisesRegex(RuntimeError, "do not match"):
            validate_marks([Entry(mark=k) for k in ("before", "checkpoint", "acked", END)], expected)
