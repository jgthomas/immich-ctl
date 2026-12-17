import io
import unittest
from contextlib import redirect_stderr
from unittest.mock import patch

from immich_ctl.restore_progress import Progress


class ProgressTests(unittest.TestCase):
    def setUp(self):
        self.clock = self.enterContext(
            patch("immich_ctl.restore_progress.monotonic", return_value=0)
        )
        self.output = self.enterContext(redirect_stderr(io.StringIO()))

    def test_count_interval_and_final_partial_batch(self):
        items = range(2001)
        self.assertEqual(list(Progress("Scan", False).track(items)), list(items))
        self.assertEqual(
            self.output.getvalue().splitlines(),
            [
                "Scan: 1,000  elapsed 0:00:00",
                "Scan: 2,000  elapsed 0:00:00",
                "Scan: 2,001  elapsed 0:00:00",
            ],
        )

    def test_slow_stage_elapsed_and_reuse_totals(self):
        self.clock.return_value = 3600
        progress = Progress("Restore", False, 4)
        self.clock.return_value = 3609.99
        progress.update(1, uploaded=0)
        self.assertEqual(self.output.getvalue(), "")
        self.clock.return_value = 3610
        with patch.object(self.output, "flush") as flush:
            progress.update(2, uploaded=1)
            flush.assert_called_once_with()
        self.clock.return_value = 3619
        progress.update(3, uploaded=2)
        progress.update(4, uploaded=3)
        self.assertEqual(
            self.output.getvalue().splitlines(),
            [
                "Restore: 2 / 4 (50.0%) (1 uploaded, 1 reused)  elapsed 0:00:10",
                "Restore: 4 / 4 (100.0%) (3 uploaded, 1 reused)  elapsed 0:00:19",
            ],
        )

    def test_no_duplicate_final_or_empty_progress(self):
        empty = Progress("Scan", False)
        self.clock.return_value = 60
        self.assertEqual(list(empty.track([])), [])
        for size in (0, 999, 1000):
            self.assertEqual(len(list(Progress("Check", False, size).track(range(size)))), size)
        self.assertEqual(self.output.getvalue(), "Check: 1,000 / 1,000 (100.0%)  elapsed 0:00:00\n")

    def test_quiet_still_processes_the_entire_input(self):
        progress = Progress("Check", True, 2000)
        self.clock.return_value = 120
        self.assertEqual(list(progress.track(range(2000))), list(range(2000)))
        self.assertEqual(self.output.getvalue(), "")
