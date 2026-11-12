"""Direct standardization and symmetric change decomposition for availability.

The reference population is frozen once, when the comparison is created, and
its holder weights are reused for every issuer and period. A holder stratum
that has no registration at an issuer is never back-filled with a zero rate and
its weight is never silently renormalized: the incomparable weight is reported
explicitly and the standardized rate is left undefined.

Two-period change of each issuer's crude rate is split with the symmetric
Kitagawa/Oaxaca identity:

    rate_effect  = sum 0.5 * (w1 + w0) * (r1 - r0)
    mix_effect   = sum 0.5 * (r1 + r0) * (w1 - w0)

so the two terms sum exactly to the crude-rate difference. Strata whose rate
is undefined in either period cannot take part and are flagged.
"""

from fractions import Fraction

from registry_bridge.errors import InvalidMessage
from registry_bridge.feeds.message import digest, timestamp
from registry_bridge.analysis import engine

RATE_SCALE = 12  # emitted decimals keep twelve places; exact Fraction stays internal
COMPARISON_FORMAT = 'registry-availability-comparison'
COMPARISON_VERSION = 1


def rate_text(value):
    if value is None:
        return None
    if not isinstance(value, Fraction):
        raise InvalidMessage('Rate must be an exact fraction')
    return f'{float(value):.{RATE_SCALE}f}'


def ratio(numerator, denominator):
    if denominator == 0:
        return None
    return Fraction(numerator, denominator)


def validate_period(value, field):
    from registry_bridge.feeds.message import strict_object
    strict_object(value, {'observed_at', 'known_at'}, {'observed_at', 'known_at'}, field)
    observed_at = timestamp(value['observed_at'], 'observed_at')
    known_at = timestamp(value['known_at'], 'known_at')
    # The two clocks are independent: business observation time marks the
    # evaluated instant, while the knowledge cutoff marks which booked events
    # were available then, and may be later or earlier.
    return observed_at, known_at


def stratum_view(bucket, weight_fraction):
    rate = ratio(bucket['numerator'], bucket['denominator'])
    zero_denominator = bucket['denominator'] == 0
    return {
        'holder': bucket['holder'],
        'numerator': bucket['numerator'],
        'denominator': bucket['denominator'],
        'rate': rate_text(rate),
        'rate_undefined': rate is None,
        'zero_denominator': zero_denominator,
        'reference_weight': rate_text(weight_fraction),
        'event_ids': sorted(event_id for record in bucket['records'] for event_id in record['event_ids']),
        'records': [
            {
                'issuer': record['issuer'], 'asset_id': record['asset_id'],
                'holder': record['holder'], 'state': record['state'],
                'available': record['available'], 'unavailable_reasons': record['unavailable_reasons'],
                'expires_at': record['expires_at'], 'dataset_fingerprint': record['dataset_fingerprint'],
                'revision': record['revision'], 'event_ids': record['event_ids'],
            }
            for record in bucket['records']
        ],
    }


def standardized_rate(strata, weights):
    total = Fraction(0)
    incomparable = []
    for holder, weight in weights.items():
        bucket = strata[holder]
        if bucket['denominator'] == 0:
            incomparable.append({
                'holder': holder,
                'reference_weight': rate_text(weight),
                'reason': 'no_registrations_in_stratum',
            })
            continue
        total += weight * Fraction(bucket['numerator'], bucket['denominator'])
    if incomparable:
        return None, incomparable
    return total, []


def build_reference(population, observed_at, known_at):
    strata = engine.empty_strata(population['holders'])
    for record in population['records']:
        bucket = strata[record['holder']]
        bucket['denominator'] += 1
        bucket['numerator'] += 1 if record['available'] else 0
        bucket['records'].append(record)
    total = sum(bucket['denominator'] for bucket in strata.values())
    if total == 0:
        raise InvalidMessage('Reference population has no registered, non-revoked holder records')
    weights = {}
    rows = []
    for holder in population['holders']:
        bucket = strata[holder]
        weight = Fraction(bucket['denominator'], total)
        weights[holder] = weight
        rows.append({
            'holder': holder,
            'records': bucket['denominator'],
            'available': bucket['numerator'],
            'weight': rate_text(weight),
            'zero_denominator': bucket['denominator'] == 0,
            'event_ids': sorted(event_id for record in bucket['records'] for event_id in record['event_ids']),
            'record_keys': sorted(
                [record['issuer'], record['asset_id']] for record in bucket['records']
            ),
        })
    return {
        'observed_at': observed_at,
        'known_at': known_at,
        'total_records': total,
        'strata': rows,
        'weights': weights,
        'revoked_excluded': population['revoked'],
        'outside_holders': population['outside_holders'],
        'events_folded': population['events_folded'],
        'registered_seen': population['registered_seen'],
    }


def period_view(store, issuers, holders, observed_at, known_at, weights):
    population = engine.fold_population(store, observed_at, known_at, holders)
    issuer_views = {}
    for issuer in issuers:
        strata = engine.aggregate(issuer, population)
        denominator = sum(bucket['denominator'] for bucket in strata.values())
        numerator = sum(bucket['numerator'] for bucket in strata.values())
        crude = ratio(numerator, denominator)
        standardized, incomparable = standardized_rate(strata, weights)
        issuer_views[issuer] = {
            'issuer': issuer,
            'numerator': numerator,
            'denominator': denominator,
            'zero_denominator': denominator == 0,
            'crude_rate': rate_text(crude),
            'standardized_rate': rate_text(standardized),
            'standardized_rate_undefined': standardized is None,
            'incomparable_weights': incomparable,
            'strata': [stratum_view(strata[holder], weights[holder]) for holder in holders],
            '_crude': crude,
            '_standardized': standardized,
            '_strata': strata,
        }
    return population, issuer_views


def rank(issuer_views, key, label):
    defined = [(issuer, view[key]) for issuer, view in issuer_views.items() if view[key] is not None]
    defined.sort(key=lambda item: (-item[1], item[0]))
    return [
        {'issuer': issuer, label: rate_text(value)} for issuer, value in defined
    ]


def symmetric_decomposition(before, after, weights):
    rate_effect = Fraction(0)
    mix_effect = Fraction(0)
    skipped = []
    for holder, weight in weights.items():
        old_bucket = before['_strata'][holder]
        new_bucket = after['_strata'][holder]
        r0 = ratio(old_bucket['numerator'], old_bucket['denominator'])
        r1 = ratio(new_bucket['numerator'], new_bucket['denominator'])
        if r0 is None or r1 is None:
            skipped.append({
                'holder': holder,
                'reason': 'zero_denominator_in_period',
                'before_zero_denominator': r0 is None,
                'after_zero_denominator': r1 is None,
                'reference_weight': rate_text(weight),
            })
            continue
        d0 = old_bucket['denominator']
        d1 = new_bucket['denominator']
        w0 = Fraction(d0, before['denominator']) if before['denominator'] else None
        w1 = Fraction(d1, after['denominator']) if after['denominator'] else None
        if w0 is None or w1 is None:
            skipped.append({
                'holder': holder, 'reason': 'issuer_zero_denominator_in_period',
                'before_zero_denominator': w0 is None, 'after_zero_denominator': w1 is None,
                'reference_weight': rate_text(weight),
            })
            continue
        rate_effect += (w0 + w1) / 2 * (r1 - r0)
        mix_effect += (r0 + r1) / 2 * (w1 - w0)
    return rate_effect, mix_effect, skipped


def public_issuer(view):
    return {key: value for key, value in view.items() if not key.startswith('_')}


def build_comparison(store, *, holders, periods, issuers=None, title=None, actor='operator'):
    from registry_bridge.feeds.message import text
    holders = engine.validate_holders(holders)
    issuer_list = engine.resolve_issuers(store, issuers)
    if title is not None:
        title = text(title, 'title', 200)
    if not isinstance(periods, list) or len(periods) != 2:
        raise InvalidMessage('Comparison requires exactly two ordered periods')
    period_times = [validate_period(period, f'periods[{index}]') for index, period in enumerate(periods)]
    if period_times[0] >= period_times[1]:
        raise InvalidMessage('The later period must observe a strictly later instant')

    reference_observed, reference_known = period_times[0]
    reference_population = engine.fold_population(
        store, reference_observed, reference_known, holders,
    )
    reference = build_reference(reference_population, reference_observed, reference_known)
    weights = reference['weights']

    period_reports = []
    views = []
    for observed_at, known_at in period_times:
        population, issuer_views = period_view(store, issuer_list, holders, observed_at, known_at, weights)
        period_reports.append({
            'label': 'before' if len(period_reports) == 0 else 'after',
            'observed_at': observed_at,
            'known_at': known_at,
            'events_folded': population['events_folded'],
            'registered_seen': population['registered_seen'],
            'revoked_excluded': population['revoked'],
            'outside_holders': population['outside_holders'],
            'issuers': [public_issuer(issuer_views[issuer]) for issuer in issuer_list],
            'crude_ranking': rank(issuer_views, '_crude', 'crude_rate'),
            'standardized_ranking': rank(issuer_views, '_standardized', 'standardized_rate'),
        })
        views.append(issuer_views)

    changes = []
    for issuer in issuer_list:
        before = views[0][issuer]
        after = views[1][issuer]
        rate_effect, mix_effect, skipped = symmetric_decomposition(before, after, weights)
        delta = None
        if before['_crude'] is not None and after['_crude'] is not None:
            delta = after['_crude'] - before['_crude']
        residual = None
        if delta is not None and not skipped:
            residual = delta - rate_effect - mix_effect
        changes.append({
            'issuer': issuer,
            'crude_before': rate_text(before['_crude']),
            'crude_after': rate_text(after['_crude']),
            'crude_change': rate_text(delta),
            'within_stratum_change': rate_text(rate_effect),
            'composition_change': rate_text(mix_effect),
            'decomposition_residual': rate_text(residual),
            'decomposition_partial': bool(skipped),
            'skipped_strata': skipped,
        })

    reference_public = {key: value for key, value in reference.items() if key != 'weights'}
    report = {
        'format': COMPARISON_FORMAT,
        'version': COMPARISON_VERSION,
        'title': title,
        'holders': holders,
        'issuers': issuer_list,
        'reference_population': reference_public,
        'reference_weights': [
            {'holder': holder, 'weight': rate_text(weights[holder])} for holder in holders
        ],
        'periods': period_reports,
        'changes': changes,
    }
    report['sha256'] = digest({key: value for key, value in report.items() if key != 'sha256'})
    return report, weights


def verify_report(report):
    from registry_bridge.feeds.message import strict_object
    strict_object(
        report,
        {'format', 'version', 'title', 'holders', 'issuers', 'reference_population',
         'reference_weights', 'periods', 'changes', 'sha256'},
        {'format', 'version', 'holders', 'issuers', 'reference_population',
         'reference_weights', 'periods', 'changes', 'sha256'},
        'comparison',
    )
    if report['format'] != COMPARISON_FORMAT or report['version'] != COMPARISON_VERSION:
        raise InvalidMessage('Unsupported comparison format')
    body = {key: value for key, value in report.items() if key != 'sha256'}
    if digest(body) != report['sha256']:
        raise InvalidMessage('Comparison digest mismatch')
    return {'ok': True, 'sha256': report['sha256']}
