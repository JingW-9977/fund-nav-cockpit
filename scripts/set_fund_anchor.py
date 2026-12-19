"""根据显式 JSON 计划核对基金锚。缺省预演，执行前校验旧值、行情和账户范围。

香港互认份额（968 开头）不走本脚本：参照指数的登记、改对冲方式和撤销都在页面的参照指数入口完成。
"""
import argparse
from contextlib import ExitStack
from datetime import datetime
import hashlib
import json
import logging
import math
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import anchor_overrides, config, mutual_identity, quant_cache_store  # noqa: E402
import core.engine.anchor_resolver as anchor_resolver  # noqa: E402
from core.data import FETCHER  # noqa: E402
from core.config import is_valid_anchor  # noqa: E402
from core.money import usable_decimal  # noqa: E402


US_ETF_TICKERS = {
    "usXOP": ("XOP", "XOP.AM"), "usIEO": ("IEO", "IEO.AM"),
    # v1.12.27 行情池新增的美元 ETF 代理；腾讯 ticker 第 2 段带交易所后缀(IBB 在纳斯达克为 .OQ)。
    "usVGK": ("VGK", "VGK.AM"), "usKWEB": ("KWEB", "KWEB.AM"),
    "usEWG": ("EWG", "EWG.AM"), "usEWQ": ("EWQ", "EWQ.AM"),
    "usIBB": ("IBB", "IBB.OQ"), "usXBI": ("XBI", "XBI.AM"), "usRSPH": ("RSPH", "RSPH.AM"),
    "usIXJ": ("IXJ", "IXJ.AM"), "usXLY": ("XLY", "XLY.AM"), "usEWU": ("EWU", "EWU.AM"),
    "usEEM": ("EEM", "EEM.AM"), "usRWR": ("RWR", "RWR.AM"), "usREET": ("REET", "REET.AM"),
    "usINDA": ("INDA", "INDA.AM"), "usGLD": ("GLD", "GLD.AM"),
    # v1.12.28 原油 / 全球石油代理。
    "usDBO": ("DBO", "DBO.AM"), "usUSL": ("USL", "USL.AM"), "usIXC": ("IXC", "IXC.AM"),
}


def _backup_original(src, suffix, stamp):
    """以0600独占创建并持久化原字节；目录刷盘失败也视为备份失败。"""
    backup = src.with_name(f"{src.name}.{suffix}-{stamp}")
    payload = src.read_bytes()
    fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(payload)
        handle.flush()
        os.fsync(handle.fileno())
    directory_fd = os.open(backup.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)
    if backup.read_bytes() != payload:
        raise ValueError("备份回读不一致")
    return backup


def _verify_target_quotes(plan, log, tickers=None):
    """只读核目标行情可访问且实名匹配；空/坏报价或同码异名均整批拒绝。

    `tickers`:计划文件给的 {目标锚: 预期腾讯 ticker 元组},覆盖 `US_ETF_TICKERS` / 去前缀原码的默认口径。"""
    ticker_map = {**US_ETF_TICKERS, **(tickers or {})}
    targets = [item[0] for item in plan.values()]
    try:
        response = FETCHER.session.get(
            "https://qt.gtimg.cn/q=" + ",".join(targets), timeout=5,
        )
        response.raise_for_status()
        response.encoding = "gbk"
        lines = response.text.strip().splitlines()
    except Exception as exc:
        raise ValueError(f"目标行情读取失败：{exc}") from exc
    quotes = {}
    for line in lines:
        parts = line.split("~")
        if len(parts) <= 32 or "=" not in parts[0]:
            continue
        qt_code = parts[0].split("=", 1)[0].rsplit("_", 1)[-1]
        try:
            price = float(parts[3])
        except (TypeError, ValueError):
            continue
        expected_tickers = ticker_map.get(qt_code, (qt_code[2:],))
        if parts[2] not in expected_tickers or not math.isfinite(price):
            continue
        quotes[qt_code] = (parts[1].strip(), price)
    for code, (target, _name, _old, _desc, expected_names) in plan.items():
        quote = quotes.get(target)
        if quote is None or quote[1] <= 0:
            raise ValueError(f"{code} 目标 {target} 无可用正价格报价")
        if quote[0] not in expected_names:
            raise ValueError(
                f"{code} 目标 {target} 行情实名漂移：{quote[0]!r}，预期 {expected_names!r}"
            )
        log.info("%s 目标行情已核：%s %s price=%s", code, target, quote[0], quote[1])


def _verified_keyword_pending(log, plan, *, old_kind=None, any_watchlist_account=False, descs=None,
                              relations=None, replace_auto=False, replace_override=False,
                              admin_sample_holdings=False, holding_accounts=()):
    '重核账户、产品、auto/override 与 keyword 旧策略，防覆盖 F10/manual 或错账户。'
    if holding_accounts and not any_watchlist_account:
        raise ValueError("holding_accounts 须与 any_watchlist_account 同开")
    override_path = anchor_overrides.overrides_file()
    user_root = Path(config.DATA_DIR) / "users"
    auto_path = Path(anchor_resolver._CACHE_FILE)
    if override_path.is_symlink() or user_root.is_symlink() or auto_path.is_symlink():
        raise ValueError("计划数据路径为符号链接")
    if not _baseline_guard(False, log):
        raise ValueError("手动锚基线无效")
    overrides = json.loads(override_path.read_text(encoding="utf-8"))["overrides"]
    try:
        auto_raw = json.loads(auto_path.read_text(encoding="utf-8")) if auto_path.exists() else {}
    except (OSError, ValueError) as exc:
        raise ValueError(f"自动锚缓存无法核验：{exc}") from exc
    if not isinstance(auto_raw, dict):
        raise ValueError("自动锚缓存结构异常")
    manifest = quant_cache_store.read_manifest(config.CACHE_FILE, quant_cache_store.ENTRY_SCHEMA)
    found = {code: [] for code in plan}
    for path in sorted(user_root.glob("*/funds.json")):
        if path.is_symlink() or path.parent.is_symlink():
            raise ValueError("用户资产路径为符号链接")
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or raw.get("_schema_version") != "1.1":
            raise ValueError("用户资产 schema 不是 1.1，先核迁移状态")
        rows = raw.get("funds")
        if not isinstance(rows, list):
            raise ValueError("用户资产结构异常")
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError("用户资产行结构异常")
            code = row.get("code")
            if isinstance(code, str) and code.strip() in found:
                found[code.strip()].append((path.parent.name, row))
    pending, paths = {}, []
    for code, (target, expected_name, old_anchor, old_desc, _quote_names) in plan.items():
        rows = found[code]
        if any_watchlist_account:
            if not rows:
                raise ValueError(f"{code} 不在任何账户，计划范围漂移")
        elif len(rows) != 1 or rows[0][0] != "admin":
            raise ValueError(f"{code} 作用账户漂移，预期仅 admin 一条")
        for account, row in rows:
            if row.get("name") != expected_name:
                raise ValueError(f"{code} 产品身份漂移")
            sample = admin_sample_holdings and account == "admin"
            if sample and not set(row) <= _ADMIN_SAMPLE_ROW_KEYS:
                raise ValueError(f"{code} admin 行含样本持仓以外的字段，拒绝按样本持仓处理")

            held = account != "admin" and account in holding_accounts
            # 不用 float 判资金：微小非零值不能下溢成0，cost/total_cost各自核验。
            for field in ("shares", "cost", "total_cost"):
                if field == "total_cost" and field not in row:
                    continue
                amount = usable_decimal(row.get(field))
                if amount is None:
                    raise ValueError(f"{code} 自选金额字段 {field} 非法或缺失")
                if sample:
                    if amount < 0:
                        raise ValueError(f"{code} admin 样本持仓字段 {field} 为负")
                    continue
                if held:
                    if field == "shares" and amount < 0:
                        raise ValueError(f"{code} {account} 持仓份额为负")
                    continue
                if amount != 0:
                    raise ValueError(f"{code} 已非零持仓，拒绝按本轮自选计划处理")
            if held:
                log.info("%s %s 持仓账户放行：份额 %s", code, account, usable_decimal(row.get("shares")))
        equivalent = [key for key in overrides if key.strip() == code]
        if equivalent and equivalent != [code]:
            raise ValueError(f"{code} override 身份有歧义")
        override = overrides.get(code)
        if replace_override and isinstance(override, dict) and set(override) - {"anchor", "desc"}:
            # 先于幂等跳过核多余键:目标锚 + 同文案但带晋升 / 恢复自动等其他键也算漂移(v1.13.2 Review R1 P2)。
            raise ValueError(f"{code} 手动锚含计划外字段：{sorted(set(override) - {'anchor', 'desc'})}")
        if (override is not None and override.get("anchor") == target
                and anchor_overrides.is_explicit_override(override)):
            # 计划带文案时同锚也要文案一致才算已完成;缺失 / 不一致按漂移整批拒绝(v1.12.25 Review P2)
            if descs and code in descs and override.get("desc") != descs[code]:
                raise ValueError(
                    f"{code} 已有同锚 override 但文案与计划不一致：{override.get('desc')!r} ≠ {descs[code]!r}")
            log.info("%s → %s 已登记，跳过", code, target)
            continue
        if replace_override:
            # 只换计划核过的旧手动锚：锚与文案逐字吻合、无恢复自动等其他键，否则整批拒绝。
            if (not anchor_overrides.is_explicit_override(override)
                    or override.get("anchor") != old_anchor or override.get("desc") != old_desc
                    or set(override) - {"anchor", "desc"}):
                raise ValueError(f"{code} 手动锚漂移：{override!r}，预期 {old_anchor}/{old_desc}")
        elif override is not None:
            raise ValueError(f"{code} 已有计划外 override，拒绝覆盖")
        auto = auto_raw.get(code)
        if auto is not None and not isinstance(auto, dict):
            raise ValueError(f"{code} 自动锚条目结构异常")
        old_algo, old_source = old_kind or ("INDEX", "keyword")
        if replace_auto:
            # 与 anchor_resolver._entry_to_strategy 同口径:来源缺字段 / None / 空串按老 schema 记 f10。
            auto_source = auto.get("anchor_source") if isinstance(auto, dict) else None
            if auto_source is None or auto_source == "":
                auto_source = "f10"
            if (not isinstance(auto, dict) or not old_anchor or auto.get("anchor") != old_anchor
                    or auto_source != old_source):
                found_anchor = auto.get("anchor") if isinstance(auto, dict) else None
                raise ValueError(
                    f"{code} 自动锚漂移：{found_anchor!r}/{auto_source}，预期 {old_anchor or '空锚'}/{old_source}")
        elif isinstance(auto, dict) and auto.get("anchor") is not None:
            raise ValueError(f"{code} 已有自动锚 {auto.get('anchor')}，拒绝覆盖")
        payload, corrupted = quant_cache_store.read_entry(
            config.CACHE_FILE, code, manifest["tombstones"],
        )
        if corrupted or payload is None:
            raise ValueError(f"{code} 权威缓存缺失或损坏")
        strategy = payload["entry"].get("strategy")
        if (not isinstance(strategy, dict)
                or strategy.get("algo_id") != old_algo
                or strategy.get("anchor") != old_anchor
                or strategy.get("anchor_source") != old_source
                or strategy.get("desc") != old_desc
                or (strategy.get("_anchor_source_inferred") is not None
                    and strategy.get("_anchor_source_inferred") is not False)):
            raise ValueError(
                f"{code} 旧 strategy 偏离 {old_algo}/{old_anchor or '空锚'}/{old_source}，拒绝覆盖"
            )
        pending[code] = {"anchor": target}
        if descs and code in descs:
            pending[code]["desc"] = descs[code]
        paths.append(quant_cache_store.entry_path(config.CACHE_FILE, code))
        if relations and code in relations:
            relation = relations[code]
        else:
            relation = "核证目标ETF"
        accounts = "/".join(sorted({account for account, _row in rows}))
        if holding_accounts and any(a != "admin" and a in holding_accounts for a, _row in rows):
            holding = "含持仓账户"
        else:
            holding = "样本持仓" if admin_sample_holdings and any(a == "admin" for a, _row in rows) else "自选"
        log.info("%s %s%s %s/%s/%s → %s/manual [%s]",
                 code, accounts, holding, old_anchor or "空锚", old_desc, old_source, target, relation)
    return pending, paths


def _run_verified_keyword_plan(args, log, plan, *, tickers=None, **pending_options):
    """仅写所选已核 keyword 计划；默认dry-run，execute前逐原件备份。

    `pending_options` 原样传给 `_verified_keyword_pending`(old_kind / any_watchlist_account / descs / relations /
    replace_auto / replace_override / admin_sample_holdings / holding_accounts);
    `tickers` 传给行情守门。"""
    if args.force:
        log.error("%s 不接受 --force；漂移后先重新核证", args.plan)
        return 1
    for code, (target, *_rest) in plan.items():
        if not _valid_anchor(target):
            log.error("%s 目标锚非法：%s → %s", args.plan, code, target)
            return 1
    try:
        _verify_target_quotes(plan, log, **({"tickers": tickers} if tickers else {}))
    except Exception as exc:
        log.error("%s 行情守门失败：%s", args.plan, exc)
        return 1
    write_started = write_completed = False
    try:
        with ExitStack() as stack:
            if args.execute:
                stack.enter_context(config.CACHE_LOCK)
                stack.enter_context(config.state_file_lock(config.CACHE_FILE))
                stack.enter_context(anchor_overrides._overrides_lock())
                # 与后台 resolver 同一真源锁；下面在锁内重读 auto，避免检查后抢写。
                stack.enter_context(anchor_resolver._resolve_lock())
            pending, paths = _verified_keyword_pending(log, plan, **pending_options)
            if not args.execute:
                log.info("DRY-RUN：%s 仅%d码已核计划，未写文件", args.plan, len(plan))
                return 0
            if not pending:
                return 0
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
            for src in [anchor_overrides.overrides_file(), *paths]:
                backup = _backup_original(src, "verified-anchor-bak", stamp)
                log.info("已备份 %s；回滚须停写后恢复对应原件", backup)
            write_started = True
            anchor_overrides.update_overrides(pending)
            write_completed = True
            actual = anchor_overrides.load_overrides()
            if any(actual.get(code) != entry for code, entry in pending.items()):
                raise ValueError("写后回读不一致")
            log.info("已登记 %s；monitor 下轮迁锚并清旧派生表", ",".join(sorted(pending)))
        return 0
    except Exception as exc:
        if write_completed:
            log.error("%s 已写入 override，但回读失败；按已打印备份路径人工回滚：%s", args.plan, exc)
        elif write_started:
            log.error("%s 写入阶段异常，真源可能已更新；按已打印备份路径核验：%s", args.plan, exc)
        else:
            log.error("%s 写入前中止，未改 override：%s", args.plan, exc)
        return 1
PLAN_FILE_SCHEMA_VERSION = 1
_PLAN_FILE_MAX_BYTES = 512 * 1024
_PLAN_FILE_MAX_ENTRIES = 500
_PLAN_FILE_KEYS = frozenset({"schema_version", "plan", "note", "old_kind", "any_watchlist_account", "replace_auto",
                             "replace_override", "admin_sample_holdings", "holding_accounts", "entries"})
_PLAN_ENTRY_REQUIRED = frozenset({"code", "target", "name", "old_anchor", "old_desc", "quote_names"})
_PLAN_ENTRY_OPTIONAL = frozenset({"desc", "relation", "quote_tickers"})
_PLAN_NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]{2,63}")
_PLAN_CODE_RE = re.compile(r"\d{6}")
_PLAN_DESC_MAX = 40
# admin 样本持仓行(v1.12.41 起每只 2 万录入)的全部字段;多出任何键(交易 / 在途 / 定投 / 分红 / 分组等)都不算纯样本。
_ADMIN_SAMPLE_ROW_KEYS = frozenset({"code", "name", "shares", "cost", "total_cost", "created"})

_HOLDING_ACCOUNT_RE = re.compile(r"[a-z0-9_]{1,32}")
_HOLDING_ACCOUNTS_MAX = 4


class PlanFileError(ValueError):
    """计划文件结构 / 取值不合格：整份拒绝，不进守门、不写盘。"""


def _plan_text(value, field, *, max_len, allow_empty=False):
    if not isinstance(value, str) or (not allow_empty and not value.strip()):
        raise PlanFileError(f"{field} 须为非空字符串")
    if len(value) > max_len:
        raise PlanFileError(f"{field} 超过 {max_len} 字")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise PlanFileError(f"{field} 含控制字符")
    return value


def _plan_text_list(value, field, *, max_items):
    if not isinstance(value, list) or not value or len(value) > max_items:
        raise PlanFileError(f"{field} 须为 1~{max_items} 个字符串的数组")
    return tuple(_plan_text(item, field, max_len=60) for item in value)


def load_plan_file(path):
    """严格读计划文件，返回 (计划名, 计划表, 守门选项, desc 表, 关系标签表, ticker 表, sha256)。

    计划表与代码内计划同形 {code: (目标锚, 精确基金名, 旧锚, 旧描述, 目标行情实名元组)}。未知键 / 缺键 / 类型 /
    重码 / 目标锚非法 / 文案直显行情代码等一律 `PlanFileError`。"""
    if not isinstance(path, (str, os.PathLike)) or not str(path).strip():
        raise PlanFileError("计划文件路径为空")
    file_path = Path(path)
    if file_path.is_symlink() or not file_path.is_file():
        raise PlanFileError(f"计划文件不存在或不是普通文件：{file_path}")
    raw = file_path.read_bytes()
    if len(raw) > _PLAN_FILE_MAX_BYTES:
        raise PlanFileError("计划文件过大")
    digest = hashlib.sha256(raw).hexdigest()
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:   # 深层嵌套数组 / 对象触发 RecursionError
        raise PlanFileError(f"计划文件不是合法 UTF-8 JSON：{type(exc).__name__}") from exc
    if not isinstance(doc, dict):
        raise PlanFileError("计划文件根须为对象")
    unknown = set(doc) - _PLAN_FILE_KEYS
    if unknown:
        raise PlanFileError(f"计划文件含未知键 {sorted(unknown)}")
    version = doc.get("schema_version")
    if isinstance(version, bool) or version != PLAN_FILE_SCHEMA_VERSION:
        raise PlanFileError(f"schema_version 须为 {PLAN_FILE_SCHEMA_VERSION}")
    name = doc.get("plan")
    if not isinstance(name, str) or not _PLAN_NAME_RE.fullmatch(name):
        raise PlanFileError("plan 名须为 3~64 位小写字母 / 数字 / 连字符")
    if "note" in doc:
        _plan_text(doc["note"], "note", max_len=2000)
    options = {}
    if "old_kind" in doc:
        kind = doc["old_kind"]
        if not (isinstance(kind, list) and len(kind) == 2):
            raise PlanFileError("old_kind 须为 [algo_id, anchor_source]")
        options["old_kind"] = tuple(_plan_text(item, "old_kind", max_len=20) for item in kind)
    if "any_watchlist_account" in doc:
        if not isinstance(doc["any_watchlist_account"], bool):
            raise PlanFileError("any_watchlist_account 须为布尔")
        options["any_watchlist_account"] = doc["any_watchlist_account"]
    if "replace_auto" in doc:
        if not isinstance(doc["replace_auto"], bool):
            raise PlanFileError("replace_auto 须为布尔")
        if doc["replace_auto"]:
            # 替换自动锚只认解析器合法来源(F10 跟踪标的 / 业绩基准)，且必须显式写 old_kind:
            # 缺省 INDEX/keyword 本就不可能是自动锚。
            if options.get("old_kind", (None, None))[1] not in anchor_resolver._VALID_ENTRY_SOURCES:
                raise PlanFileError("replace_auto 须配 old_kind 来源 f10 / f10_benchmark")
            options["replace_auto"] = True
    if "replace_override" in doc:
        if not isinstance(doc["replace_override"], bool):
            raise PlanFileError("replace_override 须为布尔")
        if doc["replace_override"]:
            # 换掉已登记的手动锚：旧策略来源只能是 manual，与 replace_auto(自动锚)互斥。
            if options.get("old_kind", (None, None))[1] != "manual":
                raise PlanFileError("replace_override 须配 old_kind 来源 manual")
            if options.get("replace_auto"):
                raise PlanFileError("replace_override 与 replace_auto 不能同时为 true")
            options["replace_override"] = True
    if "admin_sample_holdings" in doc:
        if not isinstance(doc["admin_sample_holdings"], bool):
            raise PlanFileError("admin_sample_holdings 须为布尔")
        if doc["admin_sample_holdings"]:
            options["admin_sample_holdings"] = True
    if "holding_accounts" in doc:
        accounts = doc["holding_accounts"]
        if not isinstance(accounts, list) or not accounts or len(accounts) > _HOLDING_ACCOUNTS_MAX:
            raise PlanFileError(f"holding_accounts 须为 1~{_HOLDING_ACCOUNTS_MAX} 个账户名的数组")
        if any(not isinstance(item, str) or not _HOLDING_ACCOUNT_RE.fullmatch(item) for item in accounts):
            raise PlanFileError("holding_accounts 账户名须为 1~32 位小写字母 / 数字 / 下划线")
        if len(set(accounts)) != len(accounts):
            raise PlanFileError("holding_accounts 含重复账户")
        if "admin" in accounts:
            raise PlanFileError("holding_accounts 不得含 admin(admin 走 admin_sample_holdings)")
        if options.get("any_watchlist_account") is not True:
            raise PlanFileError("holding_accounts 须配 any_watchlist_account=true")
        options["holding_accounts"] = tuple(accounts)
    entries = doc.get("entries")
    if not isinstance(entries, list) or not entries or len(entries) > _PLAN_FILE_MAX_ENTRIES:
        raise PlanFileError(f"entries 须为 1~{_PLAN_FILE_MAX_ENTRIES} 条")
    plan, descs, relations, tickers = {}, {}, {}, {}
    for index, entry in enumerate(entries):
        where = f"entries[{index}]"
        if not isinstance(entry, dict):
            raise PlanFileError(f"{where} 须为对象")
        missing = _PLAN_ENTRY_REQUIRED - set(entry)
        extra = set(entry) - _PLAN_ENTRY_REQUIRED - _PLAN_ENTRY_OPTIONAL
        if missing or extra:
            raise PlanFileError(f"{where} 缺键 {sorted(missing)} / 未知键 {sorted(extra)}")
        code = entry["code"]
        if not isinstance(code, str) or not _PLAN_CODE_RE.fullmatch(code):
            raise PlanFileError(f"{where}.code 须为六位数字串")
        if code in plan:
            raise PlanFileError(f"{where}.code {code} 重复")
        if mutual_identity.is_mutual(code):
            # 互认份额的登记要同时写明对冲方式，撤销靠专门的恢复标记，旧策略为空也过不了下面「旧值必须一致」
            # 的守门。这些都只在页面的参照指数入口里有完整的核对和确认，这里明说不支持，不让它落到
            # 「旧 strategy 偏离」那条看不出原因的拒绝上。
            raise PlanFileError(f"{code} 是香港互认份额：登记要写明对冲方式、撤销另有标记，本脚本不支持，"
                                "请在页面的参照指数入口登记或撤销")
        target = entry["target"]
        if not _valid_anchor(target):
            raise PlanFileError(f"{code} 目标锚非法：{target!r}")
        old_anchor = _plan_text(entry["old_anchor"], f"{code}.old_anchor", max_len=20, allow_empty=True)
        if old_anchor and not _valid_anchor(old_anchor):
            raise PlanFileError(f"{code} 旧锚非法：{old_anchor!r}")
        if options.get("replace_override") and (not old_anchor or "desc" not in entry):
            # 换手动锚必须写明被换的旧锚，且带新文案:整条 override 会被替换，缺文案页面会退回「代码 拟合」。
            raise PlanFileError(f"{code} replace_override 须写旧手动锚 old_anchor 与新文案 desc")
        plan[code] = (
            target,
            _plan_text(entry["name"], f"{code}.name", max_len=100),
            old_anchor,
            _plan_text(entry["old_desc"], f"{code}.old_desc", max_len=_PLAN_DESC_MAX),
            _plan_text_list(entry["quote_names"], f"{code}.quote_names", max_items=5),
        )
        if "desc" in entry:
            desc = _plan_text(entry["desc"], f"{code}.desc", max_len=_PLAN_DESC_MAX)
            shows_code = target in desc or (target[:2] in ("sh", "sz", "bj") and target[2:] in desc)
            if desc.strip() != desc or shows_code:
                raise PlanFileError(f"{code}.desc 不能带首尾空白或直显行情代码：{desc!r}")
            descs[code] = desc
        if "relation" in entry:
            relations[code] = _plan_text(entry["relation"], f"{code}.relation", max_len=30)
        if "quote_tickers" in entry:
            wanted = _plan_text_list(entry["quote_tickers"], f"{code}.quote_tickers", max_items=3)
            if tickers.get(target, wanted) != wanted:
                raise PlanFileError(f"{code} 目标 {target} 的 quote_tickers 与前文不一致")
            tickers[target] = wanted
    return name, plan, options, descs, relations, tickers, digest


def _run_plan_file(args, log):
    """`--plan-file`:严格读计划文件后走与代码内计划同一条守门 / dry-run / 备份 / 回读路径。"""
    try:
        name, plan, options, descs, relations, tickers, digest = load_plan_file(args.plan_file)
    except (PlanFileError, OSError) as exc:
        log.error("计划文件拒绝，未改任何文件：%s", exc)
        return 1
    log.info("计划文件 %s：plan=%s 共 %d 码，sha256=%s", args.plan_file, name, len(plan), digest)
    args.plan = name
    return _run_verified_keyword_plan(args, log, plan, tickers=tickers, descs=descs, relations=relations,
                                      **options)


def _valid_anchor(anchor: str) -> bool:
    """与 monitor._is_valid_anchor 同口径:IDX_TO_QT 池内(含 us/hk 逻辑码)或 domestic 码。"""
    if not isinstance(anchor, str):   # v1.9.24 round-6:与 monitor._is_valid_anchor 同口径
        return False
    return is_valid_anchor(anchor)


def _baseline_guard(force: bool, log) -> bool:

    src = anchor_overrides.overrides_file()
    if not src.exists():
        log.error("★ 基线守门:%s 不存在 —— prod 应已有历史 override,疑似错误环境%s",
                  src, "(--force 已放行,按 fresh 环境从零建表)" if force
                  else ";确系 fresh 环境可 --force 放行")
        return force
    try:
        raw = json.loads(src.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        log.error("★ 基线守门:%s 解析失败(%s)—— 文件损坏必须人工修复,--force 不放行", src, exc)
        return False
    if (not isinstance(raw, dict)
            or raw.get("_schema_version") != anchor_overrides.OVERRIDES_SCHEMA_VERSION
            or not isinstance(raw.get("overrides"), dict)):
        log.error("★ 基线守门:%s 结构异常(root 非 dict / _schema_version ≠ %r 得 %r / "
                  "overrides 非 dict)—— 必须人工修复,--force 不放行(错误 schema 版本"
                  "静默降级 = 丢升级语义)", src,
                  anchor_overrides.OVERRIDES_SCHEMA_VERSION,
                  raw.get("_schema_version") if isinstance(raw, dict) else None)
        return False
    bad = sorted(code for code, entry in raw["overrides"].items()
                 if not isinstance(entry, dict)
                 or not isinstance(entry.get("anchor"), str)
                 or not entry["anchor"].strip())
    if bad:
        log.error("★ 基线守门:%s 含坏 entry %s(非 dict / anchor 非字符串或空)"
                  "—— 必须人工修复,--force 不放行", src, ",".join(bad))
        return False
    if not raw["overrides"]:
        log.error("★ 基线守门:overrides 空表 —— prod 基线应非空,疑似错误环境%s",
                  "(--force 已放行)" if force else ";确系 fresh 环境可 --force 放行")
        return force
    return True


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(allow_abbrev=False, description="核对显式基金锚计划")
    parser.add_argument("--plan-file", required=True, metavar="PATH", help="JSON 计划文件")
    parser.add_argument("--execute", action="store_true", help="校验通过后备份并写入")
    parser.add_argument("--force", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    return _run_plan_file(args, logging.getLogger("set_fund_anchor"))


if __name__ == "__main__":
    raise SystemExit(main())
