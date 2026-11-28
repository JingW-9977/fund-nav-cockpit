#!/usr/bin/env python3
'海外估值离线比较。'
import argparse
import csv
import hashlib
import json
import logging
import math
from collections import defaultdict
from datetime import date
from pathlib import Path

LOGGER = logging.getLogger(__name__)


def number(value):
    """拒绝布尔、缺失及非有限数，避免缺数据被解释成零。"""
    if isinstance(value, bool):
        raise ValueError("布尔值不是涨跌幅")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError("数值非有限")
    return result


def dated(rows, key):
    """日期唯一且格式严格；重复日期拒绝，不静默覆盖。"""
    result = {}
    for row in rows:
        day = row[key]
        if date.fromisoformat(day).isoformat() != day or day in result:
            raise ValueError(f"重复或非法日期: {day}")
        result[day] = row
    return result


def metrics(errors):
    """误差均以百分点计；P90 使用最近秩定义。"""
    if not errors:
        return None
    errors = [number(e) for e in errors]
    absolute = sorted(abs(e) for e in errors)
    return dict(n=len(errors), mae=sum(absolute) / len(errors),
                bias=sum(errors) / len(errors), p90=absolute[math.ceil(len(errors) * .9) - 1],
                maximum=absolute[-1])


def comparison(rows):
    """共同日期逐行比较，不把历史重建的通过解释成上线许可。"""
    rows = sorted(rows, key=lambda r: r['date'])
    a = metrics([r['baseline'] - r['official'] for r in rows])
    b = metrics([r['candidate'] - r['official'] for r in rows])
    if not a:
        return dict(n=0, baseline=None, candidate=None, promotion_allowed=False)
    halves = []
    for part in (rows[:len(rows)//2], rows[len(rows)//2:]):
        halves.append((metrics([r['baseline'] - r['official'] for r in part]),
                       metrics([r['candidate'] - r['official'] for r in part])))
    checks = dict(mae_gain_15pct=b['mae'] <= a['mae'] * .85 and b['mae'] < a['mae'],
                  abs_bias_nonworse=abs(b['bias']) <= abs(a['bias']),
                  p90_nonworse=b['p90'] <= a['p90'],
                  max_within_0_2pp=b['maximum'] <= a['maximum'] + .2,
                  both_halves_improve=all(x and y and y['mae'] < x['mae'] for x, y in halves))
    return dict(n=len(rows), start=rows[0]['date'], end=rows[-1]['date'],
                baseline=a, candidate=b, checks=checks, halves=halves,
                promotion_allowed=False)


def index_rows(payload, code, days):
    """只比较完整单场区间；缺 FX、缺指数或多场跨日均显式排除。"""
    nav = dated(payload['nav'][code], 'FSRQ')
    closes = {}
    previous = {}
    for symbol in ('us.IXIC', 'us.NDX', 'USDCNH'):
        seq = [{'date': d, 'close': c} for d, c in payload['closes'][symbol]]
        mapping = dated(seq, 'date')
        closes[symbol] = {d: number(r['close']) for d, r in mapping.items()}
        if any(v <= 0 for v in closes[symbol].values()):
            raise ValueError('收盘价应为正数')
        dates = sorted(mapping)
        previous[symbol] = dict(zip(dates[1:], dates))
    rows, skipped = [], []
    dates = sorted(nav)
    for d0, d1 in zip(dates, dates[1:]):
        if any(d0 not in closes[s] or d1 not in closes[s] for s in closes):
            skipped.append(dict(date=d1, reason='missing_exact_date'))
            continue
        if any(previous[s].get(d1) != d0 for s in ('us.IXIC', 'us.NDX')):
            skipped.append(dict(date=d1, reason='not_single_session'))
            continue
        official = number(nav[d1]['JZZZL'])
        fx = (closes['USDCNH'][d1] / closes['USDCNH'][d0] - 1) * 100
        returns = {s: (closes[s][d1] / closes[s][d0] - 1) * 100 for s in closes}
        rows.append(dict(code=code, date=d1, base_date=d0, official=official,
                         baseline=returns['us.IXIC'] + fx,
                         candidate=returns['us.NDX'] + fx, fx=fx,
                         evidence='historical_daily_fx_reconstruction'))
    return rows[-days:], skipped


def ledger_groups(payload):
    """嘉实候选与实录同日配对，按双方公式及篮子分桶，回填单列。"""
    entry = payload['cache']['017730']
    baseline = dated(entry.get('error_history', []), 'date')
    candidates = dict(entry.get('model_shadow_errors', {}))
    candidates.update({'factor:' + k: v for k, v in payload.get('factor', {}).get('017730', {}).items()
                       if isinstance(v, list)})
    groups, excluded = defaultdict(list), defaultdict(int)
    for name, records in candidates.items():
        for day, row in dated(records, 'date').items():
            base = baseline.get(day)
            if not base or base.get('est_display') is None:
                excluded['missing_baseline'] += 1
                continue
            if abs(number(base['official']) - number(row['official'])) > .0001:
                excluded['official_mismatch'] += 1
                continue
            version = base.get('display_policy_version', 'unversioned')
            formula = row.get('formula_version', 'unversioned')
            kind = 'backfill' if row.get('backfill') else 'recorded_ledger'
            key = '|'.join((name, version, formula, row.get('basket_fingerprint', 'unknown_basket'),
                            base.get('display_source', base.get('source', 'unknown_source')),
                            row.get('source_fingerprint', 'unknown_source'), kind))
            groups[key].append(dict(code='017730', date=day, official=number(row['official']),
                                    baseline=number(base['est_display']), candidate=number(row['est']),
                                    evidence=kind))
    return dict(groups), dict(excluded)


def evaluate(payload, days=60):
    """返回逐日证据和分桶统计；不修改输入。"""
    groups, skipped = {}, {}
    for code in ('160213', '016452'):
        groups[code], skipped[code] = index_rows(payload, code, days)
    ledger, excluded = ledger_groups(payload)
    groups.update(ledger)
    report = dict(metadata=payload.get('metadata'),
                  limitation='日线FX重建并非生产采样FX；旧账本不代表当前公式前向验证；不自动放行',
                  groups={k: comparison(v) for k, v in groups.items()},
                  skipped=skipped, ledger_excluded=excluded)
    return report, groups


def main():
    """显式写入新结果目录，已有目录拒绝覆盖。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--input', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--days', type=int, default=60)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format='%(asctime)s [%(levelname)s] %(name)s: %(message)s')
    try:
        if args.days < 2:
            raise ValueError('days 至少为 2')
        raw = args.input.read_bytes()
        report, groups = evaluate(json.loads(raw), args.days)
        report['input_sha256'] = hashlib.sha256(raw).hexdigest()
        args.output.mkdir(parents=True, exist_ok=False)
        (args.output / 'report.json').write_text(json.dumps(report, ensure_ascii=False, indent=2,
                                                          allow_nan=False), encoding='utf-8')
        with (args.output / 'daily.csv').open('w', encoding='utf-8-sig', newline='') as handle:
            writer = csv.DictWriter(handle, fieldnames=['group', 'code', 'date', 'official', 'baseline',
                                                       'candidate', 'evidence'], extrasaction='ignore')
            writer.writeheader()
            for key, rows in groups.items():
                writer.writerows(dict(row, group=key) for row in rows)
        LOGGER.info('完成 %d 个分桶，结果目录 %s', len(groups), args.output)
        return 0
    except Exception:
        LOGGER.exception('离线比较失败')
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
