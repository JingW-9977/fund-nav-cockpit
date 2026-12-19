"""v1.12.27 / v1.12.28 行情池新增的美元 ETF 代理锚:注册、汇率、隔夜身份、报价解析与计划文件回归。

与 usXOP / usIEO 同一形态:只经受限计划登记手动锚后迁移,不设冷启动关键字规则。
"""
import importlib.util
import json
import logging
from pathlib import Path

import pytest

from core import anchor_catalog
from core.config import IDX_TO_QT, INDICES_GLOBAL, is_valid_anchor
from core.data import _parse_price_line
from core.engine.monitor import LiveMonitorEngine
from core.valuation import candidates, overnight_identity, regions
from core.valuation.constants import _ANCHOR_CURRENCY
from tests.valuation_fixtures import fx_at_session

_ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("set_fund_anchor_us_etf_pool", _ROOT / "scripts" / "set_fund_anchor.py")
sfa = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sfa)


# 逻辑码 → (INDICES_GLOBAL / IDX_TO_QT 键, 腾讯 ticker, 展示文案)
NEW_ETFS = {
    "usVGK": ("VGK_ETF", "VGK.AM", "欧洲股票ETF代理"),
    "usKWEB": ("KWEB_ETF", "KWEB.AM", "中国海外互联网ETF代理"),
    "usEWG": ("EWG_ETF", "EWG.AM", "德国股票ETF代理"),
    "usEWQ": ("EWQ_ETF", "EWQ.AM", "法国股票ETF代理"),
    "usIBB": ("IBB_ETF", "IBB.OQ", "纳斯达克生物科技ETF代理"),
    "usXBI": ("XBI_ETF", "XBI.AM", "标普生物科技ETF代理"),
    "usRSPH": ("RSPH_ETF", "RSPH.AM", "标普500医疗保健等权重ETF代理"),
    "usIXJ": ("IXJ_ETF", "IXJ.AM", "标普全球医疗保健ETF代理"),
    "usXLY": ("XLY_ETF", "XLY.AM", "标普500可选消费ETF代理"),
    "usEWU": ("EWU_ETF", "EWU.AM", "MSCI英国ETF代理"),
    "usEEM": ("EEM_ETF", "EEM.AM", "MSCI新兴市场ETF代理"),
    "usRWR": ("RWR_ETF", "RWR.AM", "道琼斯美国REIT ETF代理"),
    "usREET": ("REET_ETF", "REET.AM", "富时全球REITs ETF代理"),
    "usINDA": ("INDA_ETF", "INDA.AM", "MSCI印度ETF代理"),
    "usGLD": ("GLD_ETF", "GLD.AM", "SPDR黄金ETF代理"),
    # v1.12.28 原油 / 全球石油
    "usDBO": ("DBO_ETF", "DBO.AM", "Invesco原油ETF代理"),
    "usUSL": ("USL_ETF", "USL.AM", "12个月原油ETF代理"),
    "usIXC": ("IXC_ETF", "IXC.AM", "标普全球能源ETF代理"),
}
SESSION = "20260911"


def _quote(day=SESSION, time="1600"):
    return {"price": 39.07, "change_pct": 0.5, "date": day, "time": time, "volume": 79720.0}


@pytest.mark.parametrize("anchor", sorted(NEW_ETFS))
def test_new_etf_registered_as_usd_overseas_proxy(anchor):
    """k 线 dotted、实时 no-dot、合法锚、海外池、USDCNH、真 us 锚、展示文案、计划行情 ticker 须共同成立。"""
    key, ticker, desc = NEW_ETFS[anchor]
    assert INDICES_GLOBAL[key] == "us." + anchor[2:]
    assert IDX_TO_QT[key] == anchor
    assert is_valid_anchor(anchor)
    assert anchor in regions.overseas_qt_codes()
    assert _ANCHOR_CURRENCY[anchor] == "USDCNH"
    assert regions.is_real_us_anchor(anchor)
    assert LiveMonitorEngine()._desc_for_anchor(anchor) == desc
    assert sfa.US_ETF_TICKERS[anchor] == (anchor[2:], ticker)


def test_no_keyword_rule_points_at_new_etfs():
    """只经受限计划迁移:冷启动关键字目录不引用新码,部署本身不迁任何存量锚。"""
    rule_anchors = {rule.anchor for rule in anchor_catalog.CATALOG}
    assert rule_anchors.isdisjoint(NEW_ETFS)


def _plan_rows():
    return [(f"99{i:04d}", "示例全球指数(QDII)", anchor)
            for i, anchor in enumerate(sorted(NEW_ETFS), 1)]


@pytest.mark.parametrize("code, name, anchor", _plan_rows())
def test_plan_rows_become_overnight_us_session_targets(code, name, anchor):
    """计划里换到美元 ETF 的基金按真 us 锚走隔夜身份与美股场次学习闸(不落 UNVERIFIED)。"""
    assert overnight_identity.classify(name, anchor, code) == overnight_identity.OVERNIGHT
    reasons = LiveMonitorEngine._multi_session_gate_reasons(code, name, "20261008", anchor=anchor)
    assert overnight_identity.REASON_UNVERIFIED not in reasons


def test_nasdaq_listed_ticker_parses_like_amex():
    """IBB 在纳斯达克(.OQ)与其余 .AM 后缀共用同一报价解析器。"""
    fields = [""] * 73
    fields[1] = "纳斯达克生物技术ETF"
    fields[2] = "IBB.OQ"
    fields[3] = "39.07"
    fields[6] = "79720"
    fields[30] = "2026-09-11 16:00:02"
    fields[32] = "0.5"
    assert _parse_price_line('v_usIBB="' + "~".join(fields) + '";') == ("usIBB", _quote())


@pytest.mark.parametrize("anchor", sorted(NEW_ETFS))
def test_new_etf_fit_adds_fx_on_same_us_session(anchor):
    strategy = {"algo_id": "INDEX", "anchor": anchor, "desc": NEW_ETFS[anchor][2], "anchor_source": "manual"}
    prices = {anchor: _quote()}
    assert candidates.calc_fit_rate(strategy, "20260910", prices) == 0.5
    with fx_at_session({"USDCNH": {"change_pct": 0.2}}, SESSION) as fx:
        assert candidates.calc_fx_adjustment(strategy, "20260910", prices, fx) == (0.2, "USDCNH")


def test_quote_guard_accepts_default_suffix_tickers(monkeypatch):
    """计划文件不写 quote_tickers 时,行情守门按 US_ETF_TICKERS 认交易所后缀;去后缀原码以外的 ticker 拒绝。"""
    def response(text):
        class Response:
            encoding = None

            def raise_for_status(self):
                return None
        resp = Response()
        resp.text = text
        return resp

    def line(code, name, ticker):
        return f'v_{code}="200~{name}~{ticker}~39.07~x~x~79720~' + "~".join(["x"] * 30) + '";'

    plan = {
        "016470": ("usIBB", "x", "usINX", "全球QDII(标普近似)", ("纳斯达克生物技术ETF",)),
        "012864": ("usRSPH", "x", "usINX", "标普跟踪", ("标普500医疗等权重ETF-Invesco",)),
    }
    log = logging.getLogger("test")
    good = "\n".join([line("usIBB", "纳斯达克生物技术ETF", "IBB.OQ"),
                      line("usRSPH", "标普500医疗等权重ETF-Invesco", "RSPH.AM")])
    monkeypatch.setattr(sfa.FETCHER.session, "get", lambda *a, **k: response(good))
    sfa._verify_target_quotes(plan, log)
    bad = good.replace("RSPH.AM", "RSPH.N")
    monkeypatch.setattr(sfa.FETCHER.session, "get", lambda *a, **k: response(bad))
    with pytest.raises(ValueError, match="usRSPH 无可用正价格"):
        sfa._verify_target_quotes(plan, log)


@pytest.mark.parametrize("anchor", sorted(NEW_ETFS))
def test_explicit_etf_plan_parses(tmp_path, anchor):
    code = "990123"
    data = {"schema_version": 1, "plan": "example-us-etf", "old_kind": ["INDEX", "keyword"],
            "entries": [{"code": code, "name": "示例海外基金", "target": anchor, "old_anchor": "usINX",
                         "old_desc": "标普500拟合", "quote_names": ["示例ETF"], "desc": NEW_ETFS[anchor][2]}]}
    path = tmp_path / "example.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    name, plan, _, descs, _, _, digest = sfa.load_plan_file(path)
    assert name == "example-us-etf" and len(digest) == 64
    assert plan[code][0] == anchor and descs[code] == NEW_ETFS[anchor][2]
