"""Deterministic synthetic registrations for availability comparison tests.

The builder constructs two issuers whose within-holder availability is stable
across two periods while their holder mix flips. With fixed reference weights
the standardized ranking stays put even though the crude ranking reverses, so
business-structure differences cannot be mistaken for governance performance.

All identifiers and fingerprints are local synthetic values.
"""

import hashlib

HOLDERS = ('holder_alpha', 'holder_beta')
ISSUERS = ('issuer_north', 'issuer_south')

# Per issuer, per holder: period-one (available, suspended, expired) counts and
# the extra period-two registrations whose mix change drives the reversal.
PERIOD_ONE_PLAN = {
    'issuer_north': {
        'holder_alpha': {'available': 4, 'suspended': 4, 'expired': 0},
        'holder_beta': {'available': 4, 'suspended': 0, 'expired': 0},
    },
    'issuer_south': {
        'holder_alpha': {'available': 1, 'suspended': 3, 'expired': 1},
        'holder_beta': {'available': 4, 'suspended': 4, 'expired': 0},
    },
}
PERIOD_TWO_GROWTH = {
    'issuer_north': {'holder_alpha': 6, 'holder_beta': 0},
    'issuer_south': {'holder_alpha': 0, 'holder_beta': 6},
}
# North's new registrations sit in its weak stratum and are suspended at
# booking, reinforcing the mix-driven crude decline; south's growth is active.
PERIOD_TWO_NEW_STATE = {'issuer_north': 'suspended', 'issuer_south': 'available'}

BASE_TIME = '2026-01-01T00:00:00Z'
SUSPEND_TIME = '2026-01-02T00:00:00Z'
GROWTH_TIME = '2026-04-05T00:00:00Z'
GROWTH_SUSPEND_TIME = '2026-04-06T00:00:00Z'
P1_OBSERVE = '2026-03-31T00:00:00Z'
P2_OBSERVE = '2026-06-30T00:00:00Z'
BOOKING_CUTOFF = '2026-07-01T12:00:00Z'
EXPIRED_AT = '2026-03-15T00:00:00Z'
LATER_KNOWN_AT = '2026-07-10T12:00:00Z'


def fingerprint(issuer, holder, index):
    material = f'synthetic:{issuer}:{holder}:{index}'.encode()
    return hashlib.sha256(material).hexdigest()


def _message(event_id, issuer, sequence, asset, *, operation='register', revision=1,
             effective_at=BASE_TIME, holder=None, expires_at='2027-01-01T00:00:00Z',
             title='Synthetic standardized comparison dataset', reason='Synthetic operator action',
             changes=None, fp=None):
    payload = {'reason': reason}
    if operation == 'register':
        payload = {
            'title': title,
            'holder': holder,
            'dataset_fingerprint': fp or fingerprint(issuer, holder, asset),
            'scope': {
                'purposes': ['research'],
                'regions': ['CN'],
                'rights': ['hold', 'process'],
                'expires_at': expires_at,
            },
            'evidence': [{'kind': 'synthetic_agreement', 'sha256': hashlib.sha256(
                f'evidence:{issuer}:{asset}'.encode()).hexdigest()}],
        }
    elif operation == 'amend':
        payload['changes'] = changes
    return {
        'version': 1,
        'event_id': event_id,
        'issuer': issuer,
        'sequence': sequence,
        'asset_id': asset,
        'revision': revision,
        'operation': operation,
        'effective_at': effective_at,
        'payload': payload,
    }


class ScenarioBuilder:
    def __init__(self):
        self.issuers = [
            {'issuer': issuer, 'display_name': f'Synthetic {issuer}'} for issuer in ISSUERS
        ]
        self.messages = []
        self._sequences = {issuer: 0 for issuer in ISSUERS}
        self._asset_counters = {issuer: 0 for issuer in ISSUERS}
        self.fixture_note = 'Local synthetic registrations; no personal data.'

    def _next_sequence(self, issuer):
        self._sequences[issuer] += 1
        return self._sequences[issuer]

    def _next_asset(self, issuer):
        self._asset_counters[issuer] += 1
        return f'asset-{self._asset_counters[issuer]:03d}'

    def register(self, issuer, holder, *, state='available', expires_at='2027-01-01T00:00:00Z',
                 effective_at=BASE_TIME, suspend_at=SUSPEND_TIME, asset=None, fp=None):
        asset = asset or self._next_asset(issuer)
        event_id = f'{issuer}:{asset}:register'
        self.messages.append(_message(
            event_id, issuer, self._next_sequence(issuer), asset,
            effective_at=effective_at, holder=holder, expires_at=expires_at, fp=fp,
        ))
        if state == 'suspended':
            self.messages.append(_message(
                f'{issuer}:{asset}:suspend', issuer, self._next_sequence(issuer), asset,
                operation='suspend', revision=2, effective_at=suspend_at,
            ))
        elif state == 'expired':
            pass  # expiry is a clock condition, not an event
        elif state != 'available':
            raise ValueError(f'Unknown synthetic state {state}')
        return asset

    def build_reversal(self):
        """Emit the stable-mix period-one book and the period-two growth."""
        pending_suspensions = []
        for issuer in ISSUERS:
            for holder in HOLDERS:
                plan = PERIOD_ONE_PLAN[issuer][holder]
                for _ in range(plan['available']):
                    self.register(issuer, holder, state='available')
                for _ in range(plan['suspended']):
                    asset = self.register(issuer, holder, state='available')
                    pending_suspensions.append((issuer, asset))
                for _ in range(plan['expired']):
                    self.register(
                        issuer, holder, state='expired',
                        expires_at=EXPIRED_AT,
                    )
        # All registrations are booked before any suspension so effective
        # times never move backwards inside an issuer stream.
        for issuer, asset in pending_suspensions:
            self.messages.append(_message(
                f'{issuer}:{asset}:suspend', issuer, self._next_sequence(issuer), asset,
                operation='suspend', revision=2, effective_at=SUSPEND_TIME,
            ))
        for issuer in ISSUERS:
            state = PERIOD_TWO_NEW_STATE[issuer]
            for holder in HOLDERS:
                for _ in range(PERIOD_TWO_GROWTH[issuer][holder]):
                    self.register(
                        issuer, holder, state=state,
                        effective_at=GROWTH_TIME, suspend_at=GROWTH_SUSPEND_TIME,
                    )
        return self

    def fixture(self):
        return {
            'issuers': self.issuers,
            'messages': self.messages,
            'booked_at': '2026-07-01T09:00:00.000000Z',
            'note': self.fixture_note,
            'observation': {
                'holders': list(HOLDERS),
                'periods': [
                    {'observed_at': P1_OBSERVE, 'known_at': BOOKING_CUTOFF},
                    {'observed_at': P2_OBSERVE, 'known_at': BOOKING_CUTOFF},
                ],
            },
        }
