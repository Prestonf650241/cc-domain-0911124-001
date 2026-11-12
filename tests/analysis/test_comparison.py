import datetime as dt
import json
import tempfile
import unittest
from fractions import Fraction
from pathlib import Path

from registry_bridge.analysis import comparison, engine
from registry_bridge.analysis.store import ComparisonArchive
from registry_bridge.errors import InvalidMessage, NotFound
from registry_bridge.feeds.message import canonical
from registry_bridge.feeds.receiver import receive
from registry_bridge.ledger import audit
from registry_bridge.ledger.storage import Store
from registry_bridge.service import RegistryService
from tests.analysis.synthetic import (
    BOOKING_CUTOFF, HOLDERS, ISSUERS, LATER_KNOWN_AT, P1_OBSERVE, P2_OBSERVE,
    ScenarioBuilder,
)
from tests.support import registration


class FixedClock:
    def __init__(self, instant):
        self.instant = instant

    def __call__(self):
        return self.instant.isoformat(timespec='microseconds').replace('+00:00', 'Z')

    def tick(self, seconds=60):
        self.instant += dt.timedelta(seconds=seconds)
        return self()


def build_service():
    temp = tempfile.TemporaryDirectory()
    # All fixture events are booked before the frozen knowledge cutoff, so the
    # July cutoff includes them; later corrections are booked after a tick.
    clock = FixedClock(dt.datetime(2026, 7, 1, 9, 0, tzinfo=dt.timezone.utc))
    store = Store(Path(temp.name) / 'analysis.db', clock=clock)
    service = RegistryService(store)
    builder = ScenarioBuilder().build_reversal()
    for issuer in builder.issuers:
        service.call('issuer.add', issuer)
    for message in builder.messages:
        result = service.call('event.receive', {'message': message})
        assert result['status'] == 'accepted', result
    return temp, store, service


def next_sequence(store, issuer):
    return store.scalar('SELECT COALESCE(MAX(sequence),0)+1 FROM events WHERE issuer=?', (issuer,))


def periods(known_at=BOOKING_CUTOFF):
    return [
        {'observed_at': P1_OBSERVE, 'known_at': known_at},
        {'observed_at': P2_OBSERVE, 'known_at': known_at},
    ]


def issuer_view(report, period_index, issuer):
    return next(row for row in report['periods'][period_index]['issuers'] if row['issuer'] == issuer)


def stratum_view(view, holder):
    return next(row for row in view['strata'] if row['holder'] == holder)


def decimal(value):
    """Parse an emitted fixed-place rate into an exact Fraction."""
    return Fraction(value)


RATE_TOLERANCE = Fraction(1, 10**11)


def register_asset(store, issuer, sequence, asset, holder, state):
    message = registration(issuer=issuer, asset=asset, holder=holder)
    message['sequence'] = sequence
    message['event_id'] = f'{issuer}:{asset}:register'
    message['effective_at'] = '2026-01-01T00:00:00Z'
    receive(store, message)
    if state == 'suspended':
        receive(store, {
            'version': 1, 'event_id': f'{issuer}:{asset}:suspend', 'issuer': issuer,
            'sequence': next_sequence(store, issuer),
            'asset_id': asset, 'revision': 2, 'operation': 'suspend',
            'effective_at': '2026-01-03T00:00:00Z',
            'payload': {'reason': 'synthetic'},
        })


class ReversalTests(unittest.TestCase):
    def setUp(self):
        self.temp, self.store, self.service = build_service()
        self.archive = ComparisonArchive(self.store)

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def test_crude_ranking_flips_but_standardized_ranking_holds(self):
        report = self.service.call('comparison.build', {
            'holders': list(HOLDERS), 'periods': periods(),
        })
        first_crude = [row['issuer'] for row in report['periods'][0]['crude_ranking']]
        second_crude = [row['issuer'] for row in report['periods'][1]['crude_ranking']]
        first_std = [row['issuer'] for row in report['periods'][0]['standardized_ranking']]
        second_std = [row['issuer'] for row in report['periods'][1]['standardized_ranking']]
        self.assertEqual(first_crude, list(ISSUERS))
        self.assertEqual(second_crude, list(reversed(ISSUERS)))
        self.assertEqual(first_std, list(ISSUERS))
        self.assertEqual(second_std, list(ISSUERS))
        # Under fixed weights, north keeps the better standardized availability
        # in both periods even though the crude ranking has turned over.
        north_std = [decimal(issuer_view(report, index, 'issuer_north')['standardized_rate']) for index in (0, 1)]
        south_std = [decimal(issuer_view(report, index, 'issuer_south')['standardized_rate']) for index in (0, 1)]
        self.assertGreater(north_std[0], south_std[0])
        self.assertGreater(north_std[1], south_std[1])

    def test_numbers_match_hand_computed_fractions(self):
        report = self.service.call('comparison.build', {
            'holders': list(HOLDERS), 'periods': periods(),
        })
        north_p1 = issuer_view(report, 0, 'issuer_north')
        south_p1 = issuer_view(report, 0, 'issuer_south')
        self.assertEqual((north_p1['numerator'], north_p1['denominator']), (8, 12))
        self.assertLessEqual(abs(decimal(north_p1['crude_rate']) - Fraction(2, 3)), RATE_TOLERANCE)
        self.assertEqual((south_p1['numerator'], south_p1['denominator']), (5, 13))
        # Fixed pooled weights: alpha 13/25, beta 12/25.
        weights = {row['holder']: decimal(row['weight']) for row in report['reference_weights']}
        self.assertEqual(weights['holder_alpha'], Fraction(13, 25))
        self.assertEqual(weights['holder_beta'], Fraction(12, 25))
        expected_north = weights['holder_alpha'] * Fraction(1, 2) + weights['holder_beta']
        self.assertLessEqual(
            abs(decimal(north_p1['standardized_rate']) - expected_north), RATE_TOLERANCE,
        )
        expected_south = weights['holder_alpha'] * Fraction(1, 5) + weights['holder_beta'] * Fraction(1, 2)
        self.assertLessEqual(
            abs(decimal(south_p1['standardized_rate']) - expected_south), RATE_TOLERANCE,
        )
        north_p2 = issuer_view(report, 1, 'issuer_north')
        south_p2 = issuer_view(report, 1, 'issuer_south')
        # North's six new records are suspended; south's six are available.
        self.assertEqual((north_p2['numerator'], north_p2['denominator']), (8, 18))
        self.assertEqual((south_p2['numerator'], south_p2['denominator']), (11, 19))

    def test_symmetric_decomposition_is_consistent_within_emitted_precision(self):
        report = self.service.call('comparison.build', {
            'holders': list(HOLDERS), 'periods': periods(),
        })
        for change in report['changes']:
            delta = decimal(change['crude_change'])
            within = decimal(change['within_stratum_change'])
            mix = decimal(change['composition_change'])
            # The symmetric identity holds to emitted precision.
            self.assertLessEqual(abs(delta - (within + mix)), RATE_TOLERANCE)
            self.assertEqual(decimal(change['decomposition_residual']), Fraction(0))
            self.assertFalse(change['decomposition_partial'])
        north = next(row for row in report['changes'] if row['issuer'] == 'issuer_north')
        south = next(row for row in report['changes'] if row['issuer'] == 'issuer_south')
        # The north loses ground and south gains ground on the crude measure.
        self.assertLess(decimal(north['crude_change']), Fraction(0))
        self.assertGreater(decimal(south['crude_change']), Fraction(0))
        # Composition change points the same way as the crude reversal for
        # both issuers; the decomposition separates it from within-stratum
        # behavior rather than assuming one dominates.
        self.assertLess(decimal(north['composition_change']), Fraction(0))
        self.assertGreater(decimal(south['composition_change']), Fraction(0))
        # Both components are populated and independently attributable.
        self.assertTrue(any(decimal(change['within_stratum_change']) != 0 for change in (north, south)))

    def test_constant_stratum_rates_attribute_all_change_to_composition(self):
        # Self-contained book: each issuer has a weak and a strong holder
        # stratum whose rates are identical in both observation periods, so
        # only weights move and within-stratum change is exactly zero.
        temp = tempfile.TemporaryDirectory()
        store = None
        try:
            store = Store(Path(temp.name) / 'pure.db',
                          clock=FixedClock(dt.datetime(2026, 7, 1, 9, 0, tzinfo=dt.timezone.utc)))
            service = RegistryService(store)
            service.call('issuer.add', {'issuer': 'p', 'display_name': 'P'})
            service.call('issuer.add', {'issuer': 'q', 'display_name': 'Q'})
            plan = {
                'p': {'h1': (2, 2), 'h2': (4, 0)},   # h1 rate 1/2, h2 rate 4/4
                'q': {'h1': (1, 3), 'h2': (2, 2)},   # h1 rate 1/4, h2 rate 2/4
            }
            for issuer, strata in plan.items():
                sequence = 0
                for holder, (available, suspended) in strata.items():
                    for index in range(available + suspended):
                        sequence += 1
                        asset = f'{issuer}-{holder}-{index}'
                        state = 'available' if index < available else 'suspended'
                        register_asset(store, issuer, sequence, asset, holder, state)
            report = service.call('comparison.build', {
                'holders': ['h1', 'h2'],
                'periods': [
                    {'observed_at': '2026-03-31T00:00:00Z', 'known_at': BOOKING_CUTOFF},
                    {'observed_at': '2026-06-30T00:00:00Z', 'known_at': BOOKING_CUTOFF},
                ],
            })
            # No period-two events: stratum rates and weights are both
            # unchanged, so every component of change is zero.
            for change in report['changes']:
                self.assertEqual(decimal(change['within_stratum_change']), Fraction(0))
                self.assertEqual(decimal(change['composition_change']), Fraction(0))
                self.assertEqual(decimal(change['crude_change']), Fraction(0))
        finally:
            if store is not None:
                store.close()
            temp.cleanup()

    def test_suspended_and_expired_stay_in_denominator_but_not_numerator(self):
        report = self.service.call('comparison.build', {
            'holders': list(HOLDERS), 'periods': periods(),
        })
        south_alpha = stratum_view(issuer_view(report, 0, 'issuer_south'), 'holder_alpha')
        self.assertEqual(south_alpha['denominator'], 5)
        self.assertEqual(south_alpha['numerator'], 1)
        states = {record['state'] for record in south_alpha['records']}
        self.assertEqual(states, {'active', 'suspended'})
        expired = [record for record in south_alpha['records'] if 'expired' in record['unavailable_reasons']]
        self.assertEqual(len(expired), 1)
        self.assertEqual(expired[0]['state'], 'active')

    def test_same_fingerprint_at_two_issuers_counts_as_two_records(self):
        for issuer, asset in (('issuer_north', 'shared-north'), ('issuer_south', 'shared-south')):
            receive(self.store, {
                'version': 1, 'event_id': f'{issuer}:shared:register', 'issuer': issuer,
                'sequence': next_sequence(self.store, issuer), 'asset_id': asset,
                'revision': 1, 'operation': 'register', 'effective_at': '2026-01-02T00:00:00Z',
                'payload': {
                    'title': 'Shared fingerprint claim', 'holder': 'holder_alpha',
                    'dataset_fingerprint': 'f' * 64,
                    'scope': {'purposes': ['research'], 'regions': ['CN'],
                              'rights': ['hold'], 'expires_at': '2027-01-01T00:00:00Z'},
                    'evidence': [{'kind': 'k', 'sha256': 'e' * 64}],
                },
            })
        population = engine.fold_population(self.store, P2_OBSERVE, BOOKING_CUTOFF, list(HOLDERS))
        matches = [row for row in population['records'] if row['dataset_fingerprint'] == 'f' * 64]
        self.assertEqual(len(matches), 2)
        self.assertEqual({row['issuer'] for row in matches}, set(ISSUERS))

    def test_each_layer_is_traceable_to_records_events_and_weights(self):
        report = self.service.call('comparison.build', {
            'holders': list(HOLDERS), 'periods': periods(),
        })
        north_alpha = stratum_view(issuer_view(report, 1, 'issuer_north'), 'holder_alpha')
        self.assertEqual(len(north_alpha['records']), north_alpha['denominator'])
        # Suspended records carry both register and suspend events.
        self.assertGreater(len(north_alpha['event_ids']), north_alpha['denominator'])
        for record in north_alpha['records']:
            self.assertTrue(record['event_ids'])
        flattened = {event_id for record in north_alpha['records'] for event_id in record['event_ids']}
        self.assertEqual(flattened, set(north_alpha['event_ids']))
        reference = next(
            row for row in report['reference_population']['strata'] if row['holder'] == 'holder_alpha'
        )
        self.assertEqual(reference['records'], 13)
        self.assertEqual(len(reference['record_keys']), 13)
        self.assertTrue(all(key[0] in ISSUERS for key in reference['record_keys']))

    def test_saving_is_content_addressed_and_repeatable(self):
        saved = self.service.call('comparison.save', {
            'holders': list(HOLDERS), 'periods': periods(), 'title': 'mix reversal',
        })
        self.assertFalse(saved['reused'])
        again = self.service.call('comparison.save', {
            'holders': list(HOLDERS), 'periods': periods(), 'title': 'mix reversal',
        })
        self.assertTrue(again['reused'])
        self.assertEqual(again['comparison_id'], saved['comparison_id'])
        loaded = self.service.call('comparison.get', {'comparison_id': saved['comparison_id']})
        self.assertEqual(loaded['report']['sha256'], saved['sha256'])
        self.assertTrue(self.service.call('comparison.verify', {'comparison_id': saved['comparison_id']})['ok'])
        listed = self.service.call('comparison.list', {})
        self.assertEqual([row['comparison_id'] for row in listed], [saved['comparison_id']])
        with self.assertRaises(NotFound):
            self.service.call('comparison.get', {'comparison_id': '0' * 64})

    def test_audit_chain_records_the_saved_comparison(self):
        before = audit.verify(self.store)
        self.service.call('comparison.save', {'holders': list(HOLDERS), 'periods': periods()})
        verified = audit.verify(self.store)
        self.assertTrue(verified['ok'])
        self.assertEqual(verified['entries'], before['entries'] + 1)

    def test_tampered_report_is_rejected(self):
        saved = self.service.call('comparison.save', {'holders': list(HOLDERS), 'periods': periods()})
        loaded = self.archive.get(saved['comparison_id'])
        loaded['report']['title'] = 'tampered'
        with self.assertRaises(InvalidMessage):
            comparison.verify_report(loaded['report'])
        with self.assertRaises(InvalidMessage):
            self.archive.save(loaded['report'])


class BoundaryTests(unittest.TestCase):
    def setUp(self):
        self.temp, self.store, self.service = build_service()

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def test_missing_stratum_exposes_incomparable_weight_without_renormalizing(self):
        report = self.service.call('comparison.build', {
            'holders': list(HOLDERS) + ['holder_gamma'],
            'periods': periods(),
        })
        for period in report['periods']:
            for view in period['issuers']:
                gamma = stratum_view(view, 'holder_gamma')
                self.assertTrue(gamma['zero_denominator'])
                self.assertTrue(gamma['rate_undefined'])
                self.assertTrue(view['standardized_rate_undefined'])
                self.assertEqual(len(view['incomparable_weights']), 1)
                incomparable = view['incomparable_weights'][0]
                self.assertEqual(incomparable['holder'], 'holder_gamma')
                self.assertEqual(incomparable['reason'], 'no_registrations_in_stratum')
                gamma_weight = next(
                    row['weight'] for row in report['reference_weights'] if row['holder'] == 'holder_gamma'
                )
                self.assertEqual(incomparable['reference_weight'], gamma_weight)
                self.assertEqual(decimal(gamma_weight), Fraction(0))
        self.assertEqual(report['periods'][0]['standardized_ranking'], [])

    def test_zero_reference_population_is_rejected(self):
        with self.assertRaises(InvalidMessage):
            self.service.call('comparison.build', {
                'holders': ['holder_unused'], 'periods': periods(),
            })

    def test_issuer_without_any_records_marks_decomposition_partial(self):
        self.service.call('issuer.add', {'issuer': 'issuer_empty', 'display_name': 'Empty'})
        report = self.service.call('comparison.build', {
            'holders': list(HOLDERS),
            'issuers': list(ISSUERS) + ['issuer_empty'],
            'periods': periods(),
        })
        empty = issuer_view(report, 0, 'issuer_empty')
        self.assertTrue(empty['zero_denominator'])
        self.assertEqual(empty['numerator'], 0)
        self.assertTrue(empty['standardized_rate_undefined'])
        self.assertEqual(
            {row['holder'] for row in empty['incomparable_weights']}, set(HOLDERS),
        )
        change = next(row for row in report['changes'] if row['issuer'] == 'issuer_empty')
        self.assertTrue(change['decomposition_partial'])
        self.assertEqual(
            {row['holder'] for row in change['skipped_strata']}, set(HOLDERS),
        )
        self.assertTrue(all(row['before_zero_denominator'] and row['after_zero_denominator']
                            for row in change['skipped_strata']))

    def test_period_order_and_shape_are_validated(self):
        with self.assertRaises(InvalidMessage):
            self.service.call('comparison.build', {
                'holders': list(HOLDERS),
                'periods': [
                    {'observed_at': P2_OBSERVE, 'known_at': BOOKING_CUTOFF},
                    {'observed_at': P1_OBSERVE, 'known_at': BOOKING_CUTOFF},
                ],
            })
        with self.assertRaises(InvalidMessage):
            self.service.call('comparison.build', {
                'holders': list(HOLDERS),
                'periods': [
                    {'observed_at': P1_OBSERVE, 'known_at': BOOKING_CUTOFF},
                    {'observed_at': P1_OBSERVE, 'known_at': BOOKING_CUTOFF},
                ],
            })
        with self.assertRaises(InvalidMessage):
            self.service.call('comparison.build', {'holders': [], 'periods': periods()})
        with self.assertRaises(InvalidMessage):
            self.service.call('comparison.build', {
                'holders': list(HOLDERS), 'periods': periods(), 'issuers': ['issuer_ghost'],
            })

    def test_business_time_and_knowledge_cutoff_are_independent_clocks(self):
        # Both cutoffs are after booking; they may freely follow the business
        # observation instants because the two clocks are independent.
        report = self.service.call('comparison.build', {
            'holders': list(HOLDERS),
            'periods': [
                {'observed_at': P1_OBSERVE, 'known_at': '2026-07-05T00:00:00Z'},
                {'observed_at': P2_OBSERVE, 'known_at': LATER_KNOWN_AT},
            ],
        })
        self.assertEqual(report['periods'][0]['known_at'], '2026-07-05T00:00:00.000000Z')
        self.assertEqual(report['periods'][1]['known_at'], '2026-07-10T12:00:00.000000Z')

    def test_revoked_records_leave_the_denominator_and_are_listed(self):
        population_p1 = engine.fold_population(self.store, P1_OBSERVE, BOOKING_CUTOFF, list(HOLDERS))
        victim = next(
            row for row in population_p1['records']
            if row['issuer'] == 'issuer_north' and row['holder'] == 'holder_alpha'
        )
        receive(self.store, {
            'version': 1,
            'event_id': f"{victim['issuer']}:{victim['asset_id']}:revoke",
            'issuer': victim['issuer'],
            'sequence': next_sequence(self.store, victim['issuer']),
            'asset_id': victim['asset_id'], 'revision': victim['revision'] + 1,
            'operation': 'revoke', 'effective_at': '2026-05-01T00:00:00Z',
            'payload': {'reason': 'Revoked between periods'},
        })
        population_p2 = engine.fold_population(self.store, P2_OBSERVE, BOOKING_CUTOFF, list(HOLDERS))
        self.assertEqual(len(population_p2['revoked']), len(population_p1['revoked']) + 1)
        remaining = [
            row for row in population_p2['records']
            if row['issuer'] == victim['issuer'] and row['asset_id'] == victim['asset_id']
        ]
        self.assertEqual(remaining, [])


class KnowledgeAndExpiryTests(unittest.TestCase):
    def setUp(self):
        self.temp, self.store, self.service = build_service()

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def test_late_correction_creates_a_new_comparison_never_overwrites(self):
        first = self.service.call('comparison.save', {'holders': list(HOLDERS), 'periods': periods()})
        population = engine.fold_population(self.store, P2_OBSERVE, BOOKING_CUTOFF, list(HOLDERS))
        victim = next(
            row for row in population['records']
            if row['issuer'] == 'issuer_north' and row['holder'] == 'holder_beta' and row['available']
        )
        self.store.clock.tick(60 * 24 * 20)
        receive(self.store, {
            'version': 1,
            'event_id': f"{victim['issuer']}:{victim['asset_id']}:late-suspend",
            'issuer': victim['issuer'],
            'sequence': next_sequence(self.store, victim['issuer']),
            'asset_id': victim['asset_id'], 'revision': victim['revision'] + 1,
            'operation': 'suspend', 'effective_at': '2026-05-02T00:00:00Z',
            'payload': {'reason': 'Late correction after cutoff'},
        })
        # Old cutoff: the late event is invisible and the digest is unchanged.
        same = self.service.call('comparison.save', {'holders': list(HOLDERS), 'periods': periods()})
        self.assertEqual(same['comparison_id'], first['comparison_id'])
        # New cutoff: the correction enters the fold and forces a new artifact.
        later = self.service.call('comparison.save', {
            'holders': list(HOLDERS), 'periods': periods(LATER_KNOWN_AT),
        })
        self.assertNotEqual(later['comparison_id'], first['comparison_id'])
        frozen = self.service.call('comparison.get', {'comparison_id': first['comparison_id']})
        self.assertEqual(frozen['report']['periods'][1]['known_at'], '2026-07-01T12:00:00.000000Z')
        old_view = issuer_view(frozen['report'], 1, victim['issuer'])
        new_view = issuer_view(later['report'], 1, victim['issuer'])
        self.assertEqual(old_view['numerator'], new_view['numerator'] + 1)
        self.assertEqual(len(self.service.call('comparison.list', {})), 2)

    def test_expiry_without_any_event_changes_availability(self):
        message = registration(issuer='issuer_north', asset='clock-only', holder='holder_alpha')
        message['sequence'] = next_sequence(self.store, 'issuer_north')
        message['event_id'] = 'issuer_north:clock-only:register'
        message['effective_at'] = '2026-01-01T00:00:00Z'
        message['payload']['scope']['expires_at'] = '2026-05-15T00:00:00Z'
        receive(self.store, message)
        alive = engine.fold_population(self.store, '2026-04-30T00:00:00Z', BOOKING_CUTOFF, list(HOLDERS))
        dead = engine.fold_population(self.store, '2026-06-01T00:00:00Z', BOOKING_CUTOFF, list(HOLDERS))
        before = next(row for row in alive['records'] if row['asset_id'] == 'clock-only')
        after = next(row for row in dead['records'] if row['asset_id'] == 'clock-only')
        self.assertTrue(before['available'])
        self.assertFalse(after['available'])
        self.assertEqual(after['unavailable_reasons'], ['expired'])
        self.assertEqual(after['event_ids'], before['event_ids'])
        self.assertEqual(dead['events_folded'], alive['events_folded'])

    def test_knowledge_cutoff_excludes_corrections_booked_later(self):
        # The first cutoff is after the register's booking (09:00) but before
        # the correction's booking later the same day.
        cutoff_before = '2026-07-01T12:00:00Z'
        sequence = next_sequence(self.store, 'issuer_south')
        message = registration(issuer='issuer_south', asset='cutoff-asset', holder='holder_alpha')
        message['sequence'] = sequence
        message['event_id'] = 'issuer_south:cutoff-asset:register'
        message['effective_at'] = '2026-01-01T00:00:00Z'
        receive(self.store, message)
        self.store.clock.tick(60 * 24 * 20)
        receive(self.store, {
            'version': 1, 'event_id': 'issuer_south:cutoff-asset:suspend', 'issuer': 'issuer_south',
            'sequence': sequence + 1, 'asset_id': 'cutoff-asset', 'revision': 2, 'operation': 'suspend',
            'effective_at': '2026-02-01T00:00:00Z', 'payload': {'reason': 'Booked late'},
        })
        unaware = engine.fold_population(self.store, P2_OBSERVE, cutoff_before, list(HOLDERS))
        aware = engine.fold_population(self.store, P2_OBSERVE, self.store.clock(), list(HOLDERS))
        old = next(row for row in unaware['records'] if row['asset_id'] == 'cutoff-asset')
        new = next(row for row in aware['records'] if row['asset_id'] == 'cutoff-asset')
        self.assertTrue(old['available'])
        self.assertFalse(new['available'])
        self.assertEqual(old['revision'], 1)
        self.assertEqual(new['revision'], 2)

    def test_holder_amend_stratifies_by_holder_at_observation_time(self):
        message = registration(issuer='issuer_north', asset='moving-holder', holder='holder_alpha')
        message['sequence'] = next_sequence(self.store, 'issuer_north')
        message['event_id'] = 'issuer_north:moving-holder:register'
        message['effective_at'] = '2026-01-01T00:00:00Z'
        receive(self.store, message)
        receive(self.store, {
            'version': 1, 'event_id': 'issuer_north:moving-holder:amend', 'issuer': 'issuer_north',
            'sequence': next_sequence(self.store, 'issuer_north'),
            'asset_id': 'moving-holder', 'revision': 2, 'operation': 'amend',
            'effective_at': '2026-05-01T00:00:00Z',
            'payload': {'reason': 'Holder transfer', 'changes': {'holder': 'holder_beta'}},
        })
        early = engine.fold_population(self.store, '2026-04-01T00:00:00Z', BOOKING_CUTOFF, list(HOLDERS))
        late = engine.fold_population(self.store, P2_OBSERVE, BOOKING_CUTOFF, list(HOLDERS))
        self.assertEqual(
            next(row for row in early['records'] if row['asset_id'] == 'moving-holder')['holder'],
            'holder_alpha',
        )
        self.assertEqual(
            next(row for row in late['records'] if row['asset_id'] == 'moving-holder')['holder'],
            'holder_beta',
        )


class SerializationTests(unittest.TestCase):
    def test_report_is_canonical_json_with_round_trip_digest(self):
        temp, store, service = build_service()
        try:
            report = service.call('comparison.build', {'holders': list(HOLDERS), 'periods': periods()})
            decoded = json.loads(canonical(report))
            self.assertTrue(comparison.verify_report(decoded)['ok'])
            self.assertEqual(decoded['sha256'], report['sha256'])
        finally:
            store.close()
            temp.cleanup()
