"""Verify ffmpeg commands run with low CPU and I/O priority."""
import os
import unittest
from unittest.mock import patch

if not os.environ.get("jokeDB", "").startswith("/tmp/"):
    raise RuntimeError("Set jokeDB to a disposable /tmp/ database")

from app.routes import _low_priority_cmd


class FfmpegPriorityTest(unittest.TestCase):
    def test_low_priority_cmd_prefixes_ionice_and_nice_when_present(self):
        with patch("app.routes.shutil.which", side_effect=lambda name: f"/usr/bin/{name}"):
            self.assertEqual(
                _low_priority_cmd(["ffmpeg", "-i", "in.mp4"]),
                ["ionice", "-c", "2", "-n", "7", "nice", "-n", "19", "ffmpeg", "-i", "in.mp4"],
            )

    def test_low_priority_cmd_degrades_cleanly_when_tools_absent(self):
        with patch("app.routes.shutil.which", return_value=None):
            self.assertEqual(
                _low_priority_cmd(["ffmpeg", "-i", "in.mp4"]),
                ["ffmpeg", "-i", "in.mp4"],
            )
