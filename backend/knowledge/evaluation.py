"""Deterministic offline scoring; no model calls or pricing assumptions."""
import argparse
import json
from pathlib import Path


def _indexed(rows, name):
    result = {}
    for row in rows:
        identifier = row.get('id')
        if not isinstance(identifier, str) or not identifier or identifier in result:
            raise ValueError(f'{name}: missing or duplicate id')
        result[identifier] = row
    return result


def _rate(numerator, denominator):
    return numerator / denominator if denominator else None


def evaluate(references, decisions, calls=None):
    """Score ID-aligned point labels and optional individual call records.

    Missing decisions are quarantined. Extra/duplicate IDs are invalid input.
    Only complete usage records support a token total across all attempts.
    """
    refs = _indexed(references, 'references')
    actual = _indexed(decisions, 'decisions')
    if actual.keys() - refs.keys():
        raise ValueError('decisions contain unknown ids')
    for row in refs.values():
        if type(row.get('acceptable')) is not bool or type(row.get('evidence_supported')) is not bool:
            raise ValueError('reference labels must be booleans')
    counts = dict(total=len(refs), acceptable=0, unacceptable=0, accepted=0,
                  rejected=0, quarantined=0, missing=0, failed=0,
                  false_accept=0, false_reject=0, evidence_supported=0,
                  accepted_evidence_supported=0)
    for identifier, ref in refs.items():
        row = actual.get(identifier)
        decision = row.get('decision') if row else 'missing'
        if decision not in ('accept', 'reject', 'uncertain', 'failed', 'missing'):
            raise ValueError('invalid decision')
        # Residual issues prevent final admission even with an accept label.
        if decision == 'accept' and row.get('issues'):
            decision = 'uncertain'
        counts['acceptable' if ref['acceptable'] else 'unacceptable'] += 1
        counts['evidence_supported'] += ref['evidence_supported']
        counts['accepted' if decision == 'accept' else 'rejected' if decision == 'reject' else 'quarantined'] += 1
        counts['missing'] += decision == 'missing'
        counts['failed'] += decision == 'failed'
        counts['false_accept'] += decision == 'accept' and not ref['acceptable']
        counts['false_reject'] += decision == 'reject' and ref['acceptable']
        counts['accepted_evidence_supported'] += decision == 'accept' and ref['evidence_supported']
    calls_known = calls is not None
    records = list(calls or ())
    _indexed(records, 'calls')
    known_tokens = 0
    unknown_usage = failed_calls = 0
    for call in records:
        point_ids = call.get('point_ids')
        if (not isinstance(point_ids, list) or not point_ids
                or any(not isinstance(identifier, str) for identifier in point_ids)
                or len(set(point_ids)) != len(point_ids)
                or set(point_ids) - refs.keys()):
            raise ValueError('call requires unique known point_ids')
        if call.get('status') not in ('succeeded', 'failed'):
            raise ValueError('invalid call status')
        failed_calls += call['status'] == 'failed'
        usage = call.get('usage')
        if usage is not None and not isinstance(usage, dict):
            raise ValueError('usage must be an object or null')
        tokens = usage.get('total_tokens') if usage else None
        if tokens is None:
            unknown_usage += 1
        elif type(tokens) is not int or tokens < 0:
            raise ValueError('total_tokens must be a nonnegative integer')
        else:
            known_tokens += tokens
    total_tokens = known_tokens if calls_known and not unknown_usage else None
    return {'counts': counts, 'rates': {
        'false_accept': _rate(counts['false_accept'], counts['unacceptable']),
        'false_reject': _rate(counts['false_reject'], counts['acceptable']),
        'pass': _rate(counts['accepted'], counts['total']),
        'quarantine': _rate(counts['quarantined'], counts['total']),
        'accepted_evidence_support': _rate(counts['accepted_evidence_supported'], counts['accepted']),
    }, 'calls': {
        'total': len(records) if calls_known else None,
        'failed': failed_calls if calls_known else None,
        'unknown_usage': unknown_usage if calls_known else None,
        'known_tokens': known_tokens if calls_known else None,
        'total_tokens': total_tokens,
        'tokens_per_accepted': _rate(total_tokens, counts['accepted']) if total_tokens is not None else None,
    }}


def main():
    """Read one JSON fixture and print a reproducible JSON report."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('input', type=Path)
    args = parser.parse_args()
    data = json.loads(args.input.read_text(encoding='utf-8'))
    print(json.dumps(evaluate(data['references'], data['decisions'], data.get('calls')), indent=2, sort_keys=True))


if __name__ == '__main__':
    main()
