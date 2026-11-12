"""Fold applied registry events into as-of-knowledge registration populations.

A population is observed at a business ``observed_at`` instant, but only events
that were already booked into the ledger (``applied_at <= known_at``) and whose
business effective time had arrived (``effective_at <= observed_at``) may
contribute. Expiration is a clock condition, not an event: a registration can
leave the numerator purely because the observation instant passes its scope
expiry, even when no new event arrived.
"""

from registry_bridge.errors import InvalidMessage
from registry_bridge.feeds.message import identifier
from registry_bridge.feeds.receiver import from_row
from registry_bridge.ledger import projection


def validate_holders(holders):
    if not isinstance(holders, list) or not 1 <= len(holders) <= 100:
        raise InvalidMessage('Comparison requires one to one hundred holder strata')
    result = [identifier(value, 'holders') for value in holders]
    if len(set(result)) != len(result):
        raise InvalidMessage('Holder strata must be unique')
    return result


def resolve_issuers(store, issuers):
    known = [row['issuer'] for row in store.all('SELECT issuer FROM issuers ORDER BY issuer')]
    if issuers is None:
        selected = known
    else:
        if not isinstance(issuers, list) or not 1 <= len(issuers) <= 100:
            raise InvalidMessage('Comparison requires one to one hundred issuers')
        selected = [identifier(value, 'issuers') for value in issuers]
        if len(set(selected)) != len(selected):
            raise InvalidMessage('Issuer list must be unique')
        unknown = sorted(set(selected) - set(known))
        if unknown:
            raise InvalidMessage('Unknown issuer in comparison', context={'issuers': unknown})
    if not selected:
        raise InvalidMessage('Comparison requires at least one registered issuer')
    return selected


def fold_population(store, observed_at, known_at, holders):
    """Replay eligible applied events and classify every registration record.

    Returns one entry per (issuer, asset_id) record. Each registration at a
    distinct issuer counts separately, including identical dataset
    fingerprints; event rows are never used as record counts.
    """
    holder_set = set(holders)
    rows = store.all(
        "SELECT * FROM events WHERE disposition='applied' AND applied_at<=? AND effective_at<=? "
        'ORDER BY issuer,asset_id,revision',
        (known_at, observed_at),
    )
    grouped = {}
    events_folded = 0
    for row in rows:
        grouped.setdefault((row['issuer'], row['asset_id']), []).append(row)
        events_folded += 1
    in_frame = []
    outside_holders = []
    revoked = []
    for key in sorted(grouped):
        state = None
        event_ids = []
        for row in grouped[key]:
            state = projection.evolve(state, from_row(row))
            event_ids.append(row['event_id'])
        record = {
            'issuer': state['issuer'],
            'asset_id': state['asset_id'],
            'holder': state['holder'],
            'state': state['state'],
            'revision': state['revision'],
            'dataset_fingerprint': state['dataset_fingerprint'],
            'expires_at': state['scope']['expires_at'],
            'event_ids': event_ids,
        }
        if state['holder'] not in holder_set:
            outside_holders.append({
                'issuer': record['issuer'], 'asset_id': record['asset_id'],
                'holder': record['holder'], 'event_ids': event_ids,
            })
            continue
        if state['state'] == 'revoked':
            revoked.append({
                'issuer': record['issuer'], 'asset_id': record['asset_id'],
                'holder': record['holder'], 'event_ids': event_ids,
            })
            continue
        reasons = []
        if state['state'] == 'suspended':
            reasons.append('suspended')
        if state['scope']['expires_at'] <= observed_at:
            reasons.append('expired')
        record['available'] = not reasons
        record['unavailable_reasons'] = reasons
        in_frame.append(record)
    return {
        'observed_at': observed_at,
        'known_at': known_at,
        'holders': list(holders),
        'events_folded': events_folded,
        'registered_seen': len(grouped),
        'outside_holders': outside_holders,
        'revoked': revoked,
        'records': in_frame,
        'in_frame': len(in_frame),
    }


def empty_strata(holders):
    return {
        holder: {'holder': holder, 'numerator': 0, 'denominator': 0, 'records': []}
        for holder in holders
    }


def aggregate(issuer, population):
    strata = empty_strata(population['holders'])
    for record in population['records']:
        if record['issuer'] != issuer:
            continue
        bucket = strata[record['holder']]
        bucket['denominator'] += 1
        bucket['numerator'] += 1 if record['available'] else 0
        bucket['records'].append(record)
    return strata
