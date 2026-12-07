"""Regression: the runner must merge NDCG part files itself.

Build #296 (500k) ran three searches cleanly, but the workload never wrote
ndcg-summary.json: its accumulator flushed through atexit, and OSB's multiprocessing
children skip atexit. The workload now appends scores to part files as they happen,
and the runner merges them after the OSB process has finished.

Usage:
    python3 cloud-service/test_ndcg_merge.py
"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from benchmark_runner import _merge_ndcg_parts, _validate_openrag_500k_search_artifacts

# A stand-in workload directory holding a relevance.py with the same contract the real
# one has: merge_parts(summary_path) reads <summary>.p*.jsonl and writes the summary.
FAKE_RELEVANCE = '''
import json, os
def merge_parts(summary_path):
    base = os.path.splitext(summary_path)[0]
    d = os.path.dirname(os.path.abspath(summary_path))
    scores = {}
    for name in sorted(os.listdir(d)):
        if name.startswith(os.path.basename(base) + ".p") and name.endswith(".jsonl"):
            for line in open(os.path.join(d, name)):
                r = json.loads(line)
                if "query_id" in r:
                    scores[r["query_id"]] = r["ndcg"]
    json.dump({"queries_scored": len(scores)}, open(summary_path, "w"))
'''


class TestNdcgMerge(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.workload = root / 'workload'
        self.workload.mkdir()
        (self.workload / 'relevance.py').write_text(FAKE_RELEVANCE)
        self.results = root / 'results'
        self.results.mkdir()

    def tearDown(self):
        self.temp.cleanup()

    def _write_test_run(self, error_rate=0):
        (self.results / 'test_run.json').write_text(
            json.dumps({'results': {'op_metrics': [{'error_rate': error_rate}]}}))

    def _write_part(self, name='ndcg-summary.p123.jsonl'):
        (self.results / name).write_text(
            '{"meta": {}}\n{"query_id": "q1", "ndcg": 1.0}\n{"query_id": "q2", "ndcg": 0.5}\n')

    def test_merge_turns_part_files_into_a_summary_that_validates(self):
        self._write_test_run()
        self._write_part()
        # before the merge, validation fails exactly as it did in build #296
        self.assertIn('Missing or invalid search/NDCG artifact',
                      _validate_openrag_500k_search_artifacts(self.results))
        self.assertIsNone(_merge_ndcg_parts(str(self.workload), self.results))
        self.assertIsNone(_validate_openrag_500k_search_artifacts(self.results))

    def test_no_part_files_is_a_no_op_and_still_fails_validation(self):
        self._write_test_run()
        self.assertIsNone(_merge_ndcg_parts(str(self.workload), self.results))
        self.assertFalse((self.results / 'ndcg-summary.json').exists())
        self.assertIn('Missing or invalid search/NDCG artifact',
                      _validate_openrag_500k_search_artifacts(self.results))

    def test_missing_relevance_module_fails_the_sweep_with_a_clear_reason(self):
        self._write_part()
        error = _merge_ndcg_parts(str(self.workload / 'does-not-exist'), self.results)
        self.assertIn('Could not merge NDCG part files', error)

    def test_a_broken_merge_returns_an_error_instead_of_raising(self):
        self._write_part()
        (self.workload / 'relevance.py').write_text('raise RuntimeError("boom")')
        error = _merge_ndcg_parts(str(self.workload), self.results)
        self.assertIn('RuntimeError', error)


if __name__ == '__main__':
    unittest.main()
