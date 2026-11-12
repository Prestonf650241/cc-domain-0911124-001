import io
import json
import tempfile
import unittest
from pathlib import Path

from registry_bridge.cli import main
from tests.analysis.synthetic import ScenarioBuilder


class AvailabilityCommandTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Path(self.temp.name) / 'cli.db'
        self.fixture_path = Path(self.temp.name) / 'fixture.json'
        self.fixture_path.write_text(
            json.dumps(ScenarioBuilder().build_reversal().fixture()), encoding='utf-8',
        )

    def tearDown(self):
        self.temp.cleanup()

    def _run(self, *arguments):
        stdout, stderr = io.StringIO(), io.StringIO()
        code = main(['--db', str(self.db), *arguments], stdout=stdout, stderr=stderr)
        self.assertEqual(code, 0, stderr.getvalue())
        return json.loads(stdout.getvalue())['result']

    def test_command_shows_crude_reversal_without_standardized_reversal(self):
        result = self._run('availability', '--fixture', str(self.fixture_path))
        crude = [[row['issuer'] for row in period['crude_ranking']] for period in result['periods']]
        standardized = [
            [row['issuer'] for row in period['standardized_ranking']] for period in result['periods']
        ]
        self.assertEqual(crude, [['issuer_north', 'issuer_south'], ['issuer_south', 'issuer_north']])
        self.assertEqual(standardized, [['issuer_north', 'issuer_south'], ['issuer_north', 'issuer_south']])

    def test_save_persists_and_is_repeatable(self):
        first = self._run('availability', '--fixture', str(self.fixture_path), '--save')
        second = self._run('availability', '--fixture', str(self.fixture_path), '--save')
        self.assertFalse(first['reused'])
        self.assertTrue(second['reused'])
        self.assertEqual(first['comparison_id'], second['comparison_id'])
        listing = self._run('call', 'comparison.list', '--json', '{}')
        self.assertEqual([row['comparison_id'] for row in listing], [first['comparison_id']])
