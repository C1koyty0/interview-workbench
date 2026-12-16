import pytest

from backend.knowledge.evaluation import evaluate


def test_synthetic_holdout_errors():
    # Invented held-out examples: false source assertion, omitted condition,
    # conflicting versions, and a supported control. No real model is called.
    refs = [dict(id=i, acceptable=ok, evidence_supported=ok) for i, ok in
            [('source-error', False), ('condition-omitted', False),
             ('version-conflict', False), ('control', True)]]
    decisions = [dict(id='control', decision='reject'),
                 dict(id='version-conflict', decision='uncertain'),
                 dict(id='source-error', decision='accept'),
                 dict(id='condition-omitted', decision='reject')]
    result = evaluate(refs, decisions)
    assert result['counts']['false_accept'] == 1
    assert result['counts']['false_reject'] == 1
    assert result['rates']['false_accept'] == 1 / 3
    assert result['rates']['quarantine'] == .25
    assert result['rates']['accepted_evidence_support'] == 0
    assert evaluate(refs, list(reversed(decisions))) == result


def test_missing_failed_and_unknown_usage():
    refs = [dict(id=i, acceptable=True, evidence_supported=True) for i in ['a', 'b']]
    result = evaluate(refs, [dict(id='a', decision='failed')], [
        dict(id='c1', point_ids=['a'], status='failed', usage=None),
        dict(id='c2', point_ids=['b'], status='succeeded', usage={'total_tokens': 50})])
    assert result['counts']['quarantined'] == 2
    assert result['counts']['missing'] == result['counts']['failed'] == 1
    assert result['calls']['known_tokens'] == 50
    assert result['calls']['total_tokens'] is None
    assert result['calls']['unknown_usage'] == 1
    assert result['rates']['false_reject'] == 0
    assert result['rates']['accepted_evidence_support'] is None


def test_empty_and_alignment_validation():
    assert evaluate([], [])['rates']['pass'] is None
    row = dict(id='a', acceptable=True, evidence_supported=True)
    for refs, decisions in [([row, row], []), ([row], [dict(id='other', decision='accept')]),
                            ([row], [dict(id='a', decision='accept')] * 2)]:
        with pytest.raises(ValueError):
            evaluate(refs, decisions)


@pytest.mark.parametrize('tokens', [-1, True, 1.5, '1', float('nan')])
def test_invalid_token_count(tokens):
    row = dict(id='a', acceptable=True, evidence_supported=True)
    with pytest.raises(ValueError):
        evaluate([row], [], [dict(id='c', point_ids=['a'], status='failed', usage={'total_tokens': tokens})])


def test_zero_tokens_and_no_accepted_points():
    row = dict(id='a', acceptable=True, evidence_supported=True)
    call = dict(id='c', point_ids=['a'], status='failed', usage={'total_tokens': 0})
    result = evaluate([row], [], [call])['calls']
    assert result['total_tokens'] == result['unknown_usage'] == 0
    assert result['tokens_per_accepted'] is None


def test_batch_calls_are_counted_once_including_retries():
    refs = [dict(id=i, acceptable=True, evidence_supported=True) for i in ['a', 'b']]
    decisions = [dict(id=i, decision='accept') for i in ['a', 'b']]
    calls = [dict(id='attempt1', point_ids=['a', 'b'], status='failed', usage={'total_tokens': 40}),
             dict(id='attempt2', point_ids=['a', 'b'], status='succeeded', usage={'total_tokens': 61})]
    result = evaluate(refs, decisions, calls)['calls']
    assert result['total'] == 2
    assert result['failed'] == 1
    assert result['total_tokens'] == 101
    assert result['tokens_per_accepted'] == 50.5
    calls[1]['usage'] = {}
    partial = evaluate(refs, decisions, calls)['calls']
    assert partial['total_tokens'] is partial['tokens_per_accepted'] is None
    assert partial['known_tokens'] == 40
    assert partial['unknown_usage'] == 1
    for ids in [[], ['a', 'a'], ['a', 'unknown'], 'a']:
        with pytest.raises(ValueError):
            evaluate(refs, decisions, [dict(id='c', point_ids=ids, status='succeeded')])
    with pytest.raises(ValueError):
        evaluate(refs, decisions, [calls[0], calls[0]])


def test_omitted_calls_are_unknown_but_explicit_empty_is_zero():
    refs = [dict(id='a', acceptable=True, evidence_supported=True)]
    decisions = [dict(id='a', decision='accept')]
    missing = evaluate(refs, decisions)['calls']
    assert missing['total'] is None
    assert missing['total_tokens'] is None
    assert missing['tokens_per_accepted'] is None
    empty = evaluate(refs, decisions, [])['calls']
    assert empty['total'] == empty['total_tokens'] == empty['tokens_per_accepted'] == 0


def test_accept_with_unresolved_issues_is_quarantined():
    refs = [dict(id='a', acceptable=True, evidence_supported=True)]
    result = evaluate(refs, [dict(id='a', decision='accept', issues=['version conflict'])])
    assert result['counts']['accepted'] == 0
    assert result['counts']['quarantined'] == 1
    assert result['rates']['pass'] == 0
