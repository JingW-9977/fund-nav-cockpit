"""验证海外对照不会跨日、混版本或把回测直接放行。"""
import copy

import pytest

from scripts.evaluate_overseas_baselines import comparison, dated, index_rows, ledger_groups, number


def test_index_comparison_uses_same_fx_and_skips_missing_date():
    payload = {'nav': {'160213': [
        {'FSRQ': '2026-09-02', 'JZZZL': '0'},
        {'FSRQ': '2026-09-03', 'JZZZL': '1'},
        {'FSRQ': '2026-09-04', 'JZZZL': '2'}]}, 'closes': {
            'us.IXIC': [('2026-09-02', 100), ('2026-09-03', 99), ('2026-09-04', 100)],
            'us.NDX': [('2026-09-02', 100), ('2026-09-03', 101), ('2026-09-04', 102)],
            'USDCNH': [('2026-09-02', 7), ('2026-09-03', 7.007)]}}
    before = copy.deepcopy(payload)
    rows, skipped = index_rows(payload, '160213', 60)
    assert rows[0]['baseline'] == pytest.approx(-.9)
    assert rows[0]['candidate'] == pytest.approx(1.1)
    assert skipped == [{'date': '2026-09-04', 'reason': 'missing_exact_date'}]
    assert payload == before


def test_duplicate_and_nonfinite_fail_closed():
    with pytest.raises(ValueError):
        dated([{'date': '2026-09-01'}] * 2, 'date')
    for value in (True, 'nan', 'inf'):
        with pytest.raises(ValueError):
            number(value)


def test_ledger_separates_versions_backfill_and_official_mismatch():
    base = [{'date': f'2026-09-0{i}', 'official': 1, 'est_display': 0,
             'display_policy_version': 'v2' if i == 1 else 'v3'} for i in range(1, 5)]
    candidates = [{'date': r['date'], 'official': 1, 'est': .5,
                   'formula_version': 'h2', 'basket_fingerprint': 'basket'} for r in base]
    candidates[2]['backfill'] = True
    candidates[3]['official'] = 2
    groups, excluded = ledger_groups({'cache': {'017730': {
        'error_history': base, 'model_shadow_errors': {'holding_top10': candidates}}}})
    assert len(groups) == 3
    assert excluded == {'official_mismatch': 1}
    assert any('backfill' in k for k in groups)


def test_historical_success_never_grants_promotion():
    result = comparison([dict(date=f'2026-09-{i:02}', baseline=1, candidate=0,
                              official=0) for i in range(1, 21)])
    assert all(result['checks'].values())
    assert result['promotion_allowed'] is False


def test_no_samples_not_a_success():
    assert comparison([])['baseline'] is None
    assert comparison([])['promotion_allowed'] is False
