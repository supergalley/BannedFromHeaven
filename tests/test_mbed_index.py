"""Tests for low-memory mmap embedding lookup in mbed_index and similarity."""
import math
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from app.mbed_index import read_mbed, top_k, top_k_file, write_mbed
from app import similarity


class MbedIndexLookupTest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory(prefix="bfh_mbed_test_")
        self.mbed_file = Path(self.tmpdir.name) / "jokes.mbed"

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_top_k_file_matches_read_mbed_top_k_exactly(self):
        ids = [10, 20, 30, 40]
        vectors = [
            [1.0, 0.0, 0.0, 0.0],
            [0.9, 0.1, 0.0, 0.0],
            [0.0, 1.0, 0.0, 0.0],
            [0.8, 0.6, 0.0, 0.0],
        ]
        write_mbed(self.mbed_file, ids, vectors, model="test-model")
        query = [0.95, 0.05, 0.0, 0.0]

        expected = top_k(read_mbed(self.mbed_file), query, k=3, min_score=0.5)
        actual = top_k_file(self.mbed_file, query, k=3, min_score=0.5)

        self.assertEqual([jid for jid, _ in actual], [jid for jid, _ in expected])
        for (_, s_act), (_, s_exp) in zip(actual, expected):
            self.assertTrue(math.isclose(s_act, s_exp, rel_tol=1e-6, abs_tol=1e-6))

        # exclude_ids respected
        excluded = top_k_file(self.mbed_file, query, k=3, min_score=0.5, exclude_ids={10, 20})
        self.assertEqual([jid for jid, _ in excluded], [40])

    def test_empty_and_invalid_mbed_files(self):
        write_mbed(self.mbed_file, [], [], model="test-model")
        self.assertEqual(top_k_file(self.mbed_file, [1.0, 0.0]), [])

        bad = Path(self.tmpdir.name) / "bad.mbed"
        bad.write_bytes(b"NOPE1234567890123456")
        with self.assertRaises(ValueError):
            top_k_file(bad, [1.0, 0.0])

        write_mbed(self.mbed_file, [1], [[1.0, 0.0, 0.0]])
        with self.assertRaises(ValueError):
            top_k_file(self.mbed_file, [1.0, 0.0])  # dimension mismatch

    def test_similarity_skips_mbed_read_when_remote_embed_fails(self):
        write_mbed(self.mbed_file, [1], [[1.0, 0.0, 0.0, 0.0]])
        with (
            patch.object(similarity, "mbed_path", return_value=self.mbed_file),
            patch.object(similarity, "remote_embed", return_value=None),
            patch.object(similarity, "mbed_top_k_file") as mock_lookup,
        ):
            self.assertEqual(similarity.mbed_score_hits("test joke"), [])
            mock_lookup.assert_not_called()

    def test_similarity_uses_top_k_file_on_success(self):
        write_mbed(self.mbed_file, [7, 8], [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0]])
        with (
            patch.object(similarity, "mbed_path", return_value=self.mbed_file),
            patch.object(similarity, "remote_embed", return_value=[1.0, 0.0, 0.0]),
        ):
            hits = similarity.mbed_score_hits("test joke", min_score=0.9)
            self.assertEqual(len(hits), 1)
            self.assertEqual(hits[0][0], 7)
            self.assertGreater(hits[0][1], 0.99)
