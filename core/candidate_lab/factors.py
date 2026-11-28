"""因子清单(代码常量)。增删任何一个代码都改变候选公式,必须同时升 contract.py 里的公式版本。

全部是 A 股交易时段有行情的指数 / ETF(``sh`` / ``sz`` / ``bj`` 前缀),收盘口径取腾讯 qt 行情。
跨境 ETF 在这里只当作「A 股 15:00 的成交价」使用,不代表境外场次的收盘。
"""
from __future__ import annotations

import hashlib

from core.config import is_domestic_qt

# 核心小池:宽基、红利、全指、转债、企债、黄金。来自离线回放的「小池」去掉港股指数
# (港股 16:00 才收盘,15:02 的收盘截面拿不到它的收盘价)。
CORE_POOL = (
    "sh000300", "sh000905", "sh000852", "sz399006", "sh000688", "sh000016",
    "sh000922", "sh000985", "sh000832", "sz399481", "sh518880",
)

# 扩展池:离线回放用的行业 / 主题池,作挑战者。
EXT_POOL = (
    "sh000300", "sh000905", "sh000852", "sz399006", "sh000688", "sh000016", "sz399673", "bj899050",
    "sh000922", "sz399303", "sz399372", "sz399373", "sz399376", "sz399377",
    "sh000986", "sh000987", "sh000988", "sh000989", "sh000990", "sh000991", "sh000992", "sh000993",
    "sh000994", "sh000995", "sz399986", "sz399975", "sz399997", "sz399989", "sh000932", "sz399971",
    "sz399967", "sz399808", "sz399976", "sh000827", "sz399998", "sh000819", "sz399441", "sh000813",
    "sh512480", "sh512760", "sh515880", "sh515050", "sh512720", "sh515230", "sz159995", "sh516160",
    "sh515790", "sh512010", "sh512170", "sh512690", "sh512880", "sh512800", "sh512660", "sh512400",
    "sh515220", "sh512200", "sh518880", "sh511010", "sh511260", "sh000832", "sz399481", "sh513180",
    "sh513100", "sh513500", "sh510900", "sh513050", "sh513060", "sz159920", "sh562500", "sz159819",
    "sh588200", "sh516510", "sz159869", "sh512980", "sh516110", "sh515030", "sz159825", "sz159766",
    "sh515170", "sh513520", "sh513880", "sh513030", "sz159941", "sz159509", "sh513310", "sh513330",
)

# 固收因子:国债 / 城投 / 公司债 / 可转债 / 短融 / 政金债 ETF,企债与转债指数,两只股票宽基。
FI_POOL = (
    "sh511010", "sh511260", "sh511090", "sh511220", "sh511030", "sh511380", "sh511360", "sh511520",
    "sz399481", "sh000832", "sh000300", "sh000905",
)

# 固收少因子版本:国债、转债、股票各一条腿。
FI_FEW_POOL = ("sh511010", "sh000832", "sh000300")

POOLS = {
    "core": CORE_POOL,
    "ext": EXT_POOL,
    "fi": FI_POOL,
    "fi_few": FI_FEW_POOL,
}


def pool(name: str) -> tuple[str, ...]:
    return POOLS[name]


def pool_digest(name: str) -> str:
    """清单摘要:写进候选的来源指纹,清单变了摘要就变。"""
    joined = ",".join(POOLS[name]).encode("ascii")
    return hashlib.sha256(joined).hexdigest()[:16]


def all_factor_codes() -> tuple[str, ...]:
    seen = []
    for codes in POOLS.values():
        for code in codes:
            if code not in seen:
                seen.append(code)
    return tuple(seen)


def is_domestic_code(code) -> bool:
    """是不是境内指数 / ETF 代码。判据只有一份,在 ``core.config.is_domestic_qt``。"""
    return is_domestic_qt(code)


def _validate() -> None:
    for name, codes in POOLS.items():
        if len(set(codes)) != len(codes):
            raise ValueError(f"因子池 {name} 有重复代码")
        bad = [code for code in codes if not is_domestic_code(code)]
        if bad:
            raise ValueError(f"因子池 {name} 含非境内代码: {bad}")


_validate()
