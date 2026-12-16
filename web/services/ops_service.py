"""备份 / 恢复服务。

备份:把 funds.json + 组合历史快照打成 zip 流(不含 auth/cache,前者敏感、后者可重建)
恢复:接收用户上传的本地备份 zip 或 funds.json,验证后写入(原 funds.json 滚到 .bak)
(待结算由 monitor 每轮 `_try_settle_pending` 自动处理;旧「手动结算」端点已删除。)
"""
from __future__ import annotations

import copy
import io
import json
import logging
import zipfile
import zlib
from datetime import datetime
from pathlib import Path

from fastapi import HTTPException

from core import config as _core_config
from core.funds_schema import addressable_codes
from core.user_store import require_store
from web.services import write_requests
from core.config import (
    _decimalize_fund_record,
    _migrate_funds_payload,
    _replace_with_retry,
)
from core.money import MAX_DECIMAL_TEXT_LEN, decimal_default, decimal_over_text_limit, strict_decimal


logger = logging.getLogger(__name__)

# 上传大小上限。funds.json + history.json 实际通常 < 1 MB,10 MB 给压缩比极差或
# 用户备份特别大的场景留足空间,同时挡住明显非业务的大文件 / DoS 探测。
MAX_UPLOAD_BYTES = 10 * 1024 * 1024


# ─── backup ─────────────────────────────────────────────────────────────────

# v1.10.18 T57:以下 helper 一律 store 必传(legacy 全局 FUNDS_FILE / SNAPSHOT_FILE 分支已收口)。
def _funds_file_of(store) -> Path:
    return require_store(store).funds_file


def _history_file_of(store) -> Path:
    return require_store(store).history_file


def _earnings_ledger_file_of(store) -> Path:
    return require_store(store).earnings_ledger_file


def _funds_lock_of(store):
    return require_store(store).lock


def _load_funds_with_status_of(store):
    """状态感知业务加载 —— 恢复链写后 sanity 用(R16-P1#2)。

    普通 `load_funds` 会把 decode_error / list_invalid 折叠成空列表**不抛异常**,
    拿它做写后校验 = 截断写入也被判成恢复成功。"""
    return require_store(store).load_funds_with_status()


def _backup_files(store) -> list[Path]:
    """要打包的文件白名单。auth / cache 不进备份(敏感 / 可重建)。
    v1.9.0:备份/恢复只作用于当前登录用户自己的数据目录。
    收益日历固化账本与组合历史随 zip 归档。上传只采用包里的持仓，按恢复后的持仓更新本机私有缓存。"""
    out = []
    if _funds_file_of(store).exists():
        out.append(_funds_file_of(store))
    if _history_file_of(store).exists():
        out.append(_history_file_of(store))
    if _earnings_ledger_file_of(store).exists():
        out.append(_earnings_ledger_file_of(store))
    return out


def build_backup_zip(store) -> tuple[str, bytes]:
    """打包 funds.json + .fc_portfolio_history.json + .fc_earnings_ledger.json(存在的)成 zip。

    返回 (filename, zip_bytes)。文件名带日期+时分,便于多次备份不重名。
    """
    files = _backup_files(store)
    if not files:
        raise HTTPException(status_code=400, detail="无可备份文件(funds.json 不存在)")
    buf = io.BytesIO()
    # 持锁读以避免读到正在被 save_funds 写一半的 .tmp 之前的旧版(_atomic_write_json
    # 是 tmp+rename,本身保证读不到撕裂,但持锁多一层防御不亏)。
    with _funds_lock_of(store):
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for fp in files:
                # 路径只保留文件名,避免暴露绝对路径到 zip 元数据
                zf.write(fp, arcname=fp.name)
    stamp = datetime.now().strftime("%Y%m%d-%H%M")
    return f"fund-cockpit-backup-{stamp}.zip", buf.getvalue()


# ─── restore (from uploaded local file) ────────────────────────────────────

# 用户可自由填写的文本字段:内容恰好长得像数字也只是文本,从不进金额运算,预检不看。
_BACKUP_FREE_TEXT_KEYS = frozenset({"name", "user_tags", "group", "market_group"})


def _find_bloated_number(node, where: str = "funds") -> str | None:
    """备份里第一个「数量级超出序列化上限」的数值叶子的位置(如 `funds[0].history[2].fee_rate`);没有返回 None。

    v1.14.1:恢复是原样落盘,`"0E-999999999"` 这种值十几个字节就能进资金文件;业务 loader 之后把它读成
    Decimal,下一次保存时 `decimal_default` 拒绝展开(此前是展开成近 1 GB 的定点串),该账户从此每次写盘
    都失败。恢复进来的备份必须还能再存回去,所以与 `decimal_default` 同一判据在动盘前拒绝。
    不按金额键表筛:在途买入、失败归档等条目里的数值不在 loader 的键表里,却会在结算时被解析成 Decimal。
    只有带指数记法或本身超长的文本、整数才可能越限,其余叶子不解析(资金文件可到 MB 级);float 的数量级
    不超过 ±324,不必看。
    """
    stack = [(node, where)]
    while stack:
        current, path = stack.pop()
        if isinstance(current, dict):
            stack.extend((value, f"{path}.{key}") for key, value in current.items()
                         if key not in _BACKUP_FREE_TEXT_KEYS)
        elif isinstance(current, list):
            stack.extend((value, f"{path}[{index}]") for index, value in enumerate(current))
        elif isinstance(current, bool):
            continue
        elif isinstance(current, str):
            if len(current) <= MAX_DECIMAL_TEXT_LEN and "e" not in current and "E" not in current:
                continue
            number = strict_decimal(current)
            if number is not None and decimal_over_text_limit(number):
                return path
        elif isinstance(current, int):
            number = strict_decimal(current)
            if number is not None and decimal_over_text_limit(number):
                return path
    return None


def _parse_backup_payload_or_400(name: str, data: bytes) -> tuple[list, str]:
    """把 funds.json 字节流解析+迁移成 funds list,失败抛 HTTP 400。

    必须在动磁盘之前调用 — 让坏备份在覆盖 funds.json 之前就被拒绝,
    避免 load_json_file 静默吞 JSONDecodeError 把当前数据迁成空。

    ★ v1.9.23 codex R14-P1#2:这里**绝不做金额 Decimal 化** —— 恢复是 verbatim 写入,
    备份里 shares="坏值" 就该原样落回盘上(读取链告警、写链 409,用户自己修)。此前
    `_decimalize_fund_record` 在此把它洗成 Decimal("0") 再由 _persist 直接写盘
    (不经 save_funds_at,没有保真还原),round-trip 实测 "坏值" → "0":备份/恢复
    这条「找回数据」的链自己销毁数据。洗数是业务**内存视图**,恢复后由业务 loader
    在读取时照常做,不需要在持久化前做。结构迁移(pending_sell → pending_sells)
    保留:让旧备份恢复成当前 schema,与 R12 的「迁移只动结构不动金额」同一口径。
    """
    try:
        payload = json.loads(data.decode("utf-8"))
    except UnicodeDecodeError as e:
        raise HTTPException(status_code=400, detail=f"备份 {name} 不是合法 UTF-8") from e
    except json.JSONDecodeError as e:
        raise HTTPException(status_code=400, detail=f"备份 {name} 不是合法 JSON: {e}") from e
    except ValueError as e:
        # v1.15.3(v1.14.1 遗留尾巴):超过 4300 位的 JSON 整数在解析阶段抛普通 ValueError,
        # 原先落到通用 500;同属坏备份,在动盘之前按 400 拒绝。
        raise HTTPException(status_code=400, detail=f"备份 {name} 含无法解析的数值(如超长整数)") from e
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail=f"备份 {name} 顶层不是 JSON 对象")
    declared_version = payload.get("_schema_version")
    if declared_version is not None and str(declared_version) not in {
        "1.0", _core_config.FUNDS_SCHEMA_VERSION,
    }:
        raise HTTPException(
            status_code=400,
            detail=f"备份 {name} schema {declared_version!s} 不受支持，仅接受 1.0/1.1",
        )
    migrated, _ = _migrate_funds_payload(payload)
    funds = migrated.get("funds")
    if not isinstance(funds, list):
        raise HTTPException(status_code=400, detail=f"备份 {name} 缺少 funds 列表")
    version = str(migrated.get("_schema_version", "1.0"))
    if version == _core_config.FUNDS_SCHEMA_VERSION:
        missing = [
            i for i, item in enumerate(funds)
            if isinstance(item, dict) and str(item.get("code") or "").strip()
            and "total_cost" not in item
        ]
        if missing:
            raise HTTPException(
                status_code=400,
                detail=(f"备份 {name} 声明 schema {version}，但 funds 行缺少 total_cost"
                        f"(下标 {missing[:5]})，拒绝恢复不完整资金真源"),
            )
    bloated = _find_bloated_number(funds)
    if bloated is not None:
        raise HTTPException(
            status_code=400,
            detail=f"备份 {name} 的 {bloated[:120]} 数值位数超出可表示范围,拒绝恢复",
        )
    # ★ v1.9.23 codex R15-P1:业务转换预检 —— 在**深拷贝**上跑与 loader 同一份
    # _decimalize_fund_record,转换会炸的备份在动盘之前 400 拒掉(此前一路走到覆盖
    # 后的 sanity 才炸,连续重试逐轮吃掉回滚点)。原对象一律不动,落盘仍 verbatim
    # (R14-P1#2)。
    # R20-P1#1 后语义更新:quantize 溢出(1e99)已在洗数层与"坏值"同轨(内存
    # DirtyDecimal 0、盘上 verbatim、health 上报),loader 不再对它抛 —— 这类备份
    # 因此**照常恢复**(与 shares="坏值" 的备份一致)。预检保留,作为「未来 loader
    # 新增的其它异常类」的安全网;走到步骤 4 才炸仍属极端态,由回滚兜底。
    for i, item in enumerate(funds):
        try:
            _decimalize_fund_record(copy.deepcopy(item))
        except Exception as e:
            raise HTTPException(
                status_code=400,
                detail=(f"备份 {name} 第 {i} 行金额无法按业务口径转换"
                        f"({type(e).__name__}),拒绝恢复"),
            ) from e
    return funds, version


def _extract_funds_json_from_zip(filename: str, raw: bytes) -> bytes:
    """从用户上传的 zip 里挖出 funds.json 的 bytes。

    安全策略:
    - 用 zipfile.ZipFile 解析失败抛 BadZipFile,挡住改名为 .zip 的非 zip 文件
    - 只接受恰好一个名为 "funds.json" 的成员;多个同名成员直接拒绝(防御:
      攻击者可构造 zip 让"按名查找"返回与 size 检查不同的 entry,绕过解压
      大小上限)
    - 单成员解压上限 50 MB,防 zip bomb
    - zf.read(info) 按 ZipInfo 对象读,不再走 NameToInfo 字典 — 即便检查
      错过了重复成员,读出来的也是 size 已检查过的那个
    """
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw))
    except zipfile.BadZipFile as e:
        raise HTTPException(status_code=400, detail=f"上传的 {filename} 不是合法 zip") from e
    try:
        funds_infos = [i for i in zf.infolist() if i.filename == "funds.json"]
        if not funds_infos:
            raise HTTPException(
                status_code=400,
                detail=f"zip {filename} 中未找到 funds.json(请使用从本系统下载的备份 zip)",
            )
        if len(funds_infos) > 1:
            raise HTTPException(
                status_code=400,
                detail=f"zip {filename} 含 {len(funds_infos)} 个 funds.json 成员,拒绝(疑似异常 zip)",
            )
        info = funds_infos[0]
        if info.file_size > 50 * 1024 * 1024:
            raise HTTPException(
                status_code=400,
                detail=f"zip 内 funds.json 解压后过大({info.file_size} 字节),拒绝处理",
            )
        try:
            return zf.read(info)
        except (zipfile.BadZipFile, zlib.error, RuntimeError) as e:
            # 中央目录合法但成员数据损坏 / CRC 失配 / 加密成员未提供密码 →
            # 这些都属于"客户端上传的文件本身有问题",转 400 而不是让它逃出
            # 变成 500
            raise HTTPException(
                status_code=400,
                detail=f"zip {filename} 内 funds.json 解压失败: {e}",
            ) from e
    finally:
        zf.close()


def _exists_strict(p) -> bool:
    """存在性显式探测(R18-P1#2)。Path.exists() 走 os.path.exists,会把权限等
    OSError 折叠成 False —— 在「判不存在就跳过备份/快照/记回滚成功」的写链里,
    这个折叠等于把 stat 不到的现存文件当不存在处理。只有 FileNotFoundError 才算
    不存在;其余异常向上抛,让调用方走各自的失败路径。"""
    try:
        p.lstat()
        return True
    except FileNotFoundError:
        return False


def _write_private_bytes(path: Path, data: bytes) -> None:
    with open(path, "wb", opener=_core_config.private_opener) as stream:
        stream.write(data)


def _write_verified_rescue(p, data: bytes, ts: str):
    """把快照字节写成救援文件并**回读校验**;成功返回路径,失败返回 None(只记日志)。

    R17-P2:救援副本必须真实存在且字节正确才有资格出现在错误文案里。
    R18-P2:先写 candidate 名,回读校验通过后才改名成正式 .rescue.tmp,改名后再
    验收一次;一切失败路径清理 candidate —— 盘上凡是顶着 .rescue.tmp 名字的文件
    必然是已校验的完整副本,不会有半写截断文件冒充救援快照误导人工恢复。"""
    candidate = p.with_name(f"{p.name}.rollback.{ts}.rescue.candidate")
    final = p.with_name(f"{p.name}.rollback.{ts}.rescue.tmp")
    try:
        _write_private_bytes(candidate, data)
        if candidate.read_bytes() == data:
            _replace_with_retry(candidate, final)
            if final.read_bytes() == data:
                return final
            logger.error("救援快照改名后回读不一致,弃用: %s", final.name)
        else:
            logger.error("救援快照 candidate 回读不一致,弃用: %s", candidate.name)
    except Exception as e:
        logger.error("写救援快照失败 %s: %s", p.name, e, exc_info=True)
    # ★ R19-P2:统一清理**两个**名字。此前只清 candidate —— 而 rename 之后的任何
    # 失败(尤其最终回读**抛异常**、直接落进 broad except)都会把一个未经验证、
    # 甚至已损坏的文件留在正式 .rescue.tmp 名下,违反「该后缀必为已校验完整副本」
    # 的契约,人工恢复时正好误用(codex 注入实测:返回 None 但坏文件仍在盘上)。
    for leftover in (candidate, final):
        # ★ R20-P2#2 → R22-P2#2:清理与本链其它写盘同故障模型 —— unlink/replace
        # **正常返回 ≠ 成功**,每步都 lstat 显式验收落盘结果:
        #   1. unlink 后验收「确实消失」(假成功时文件仍在,此前直接 continue 放过);
        #   2. 仍在 → 正式名改名隔离成 .invalid;
        #   3. 改名后验收「正式名消失 **且** .invalid 真实存在」(replace 吞掉源但
        #      没生成目标时,此前照样宣称"已隔离")。
        try:
            leftover.unlink(missing_ok=True)
        except Exception as e:
            logger.error("救援快照残留文件清理失败 %s: %s", leftover.name, e, exc_info=True)
        try:
            gone = not _exists_strict(leftover)
        except Exception:
            gone = False               # 探测不了按最坏计
        if gone:
            continue
        logger.error("清理后 %s 仍在盘上", leftover.name)
        if leftover is final:
            quarantine = final.with_name(final.name + ".invalid")
            try:
                _replace_with_retry(final, quarantine)
            except Exception as e2:
                logger.error(
                    "★ 未验证文件残留在正式救援名下且无法隔离,人工恢复勿用: %s: %s",
                    final.name, e2, exc_info=True)
                continue
            try:
                final_gone = not _exists_strict(final)
                quarantine_there = _exists_strict(quarantine)
            except Exception:
                final_gone = False
                quarantine_there = False
            if final_gone and quarantine_there:
                logger.error("未验证救援文件已隔离为 %s", quarantine.name)
            else:
                logger.error(
                    "★ 隔离改名验收失败(正式名消失=%s, .invalid 存在=%s),人工恢复勿用: %s",
                    final_gone, quarantine_there, final.name)
    return None


def _rollback_restore_files(snapshots: dict, paths: tuple) -> list:
    """恢复失败时把 current / .bak / .bak.1 回写到动盘前的字节快照。

    返回**失败记录列表**(空 = 全量回滚成功且逐文件验收通过),每条为
    `{"path": Path, "problem": str, "rescue": Path|None}`;调用方必须按记录逐文件
    如实措辞,不得无条件宣称"已回滚"(R16-P1#1),也不得宣称不存在的救援快照
    (R17-P2)。

    ★ R17-P1:回滚每一步都**验收实际落盘结果**,与正向写入链同故障模型 ——
    write/replace 不抛异常不等于成功:
    - 快照里有的文件:还原后目标**回读必须逐字节 == 快照**;
    - 快照里没有的文件(动盘前不存在):删除后目标必须**确实不存在**;
    - 验收失败:停手 + 如实记录,并保证留下**已回读校验**的救援快照
      (工作 tmp 已被 replace 消耗的场景另写一份 .rescue.tmp)。

    ★ 顺序敏感 + 失败即停手:paths 必须按 current → .bak → .bak.1 传入,任一文件
    验收失败立即停止、**不再动后面的文件** —— 此时后面的文件正保存着被顶下去的
    旧副本(步骤 2 把「恢复前 current」拷进了 .bak、步骤 1 把「原 .bak」滚进了
    .bak.1),继续还原会把这些仅存副本覆盖成更老的快照。停手时未处理文件的内存
    快照**也落盘成救援文件**(R17-P2:不落盘的话随请求结束消失,原 .bak.1 就再也
    找不回),一并计入返回记录。

    tmp / 救援文件都用时间戳唯一名,不被下一次恢复的回滚覆盖。"""
    failures: list = []
    for i, p in enumerate(paths):
        ts = datetime.now().strftime("%Y%m%d%H%M%S%f")
        problem = None
        rescue = None
        if p in snapshots:
            data = snapshots[p]
            tmp = p.with_name(f"{p.name}.rollback.{ts}.tmp")
            try:
                _write_private_bytes(tmp, data)
                if tmp.read_bytes() != data:
                    raise OSError(f"回滚工作 tmp 回读不一致: {tmp.name}")
                _replace_with_retry(tmp, p)
            except Exception as e:
                logger.error("回滚还原 %s 失败: %s", p.name, e, exc_info=True)
                problem = f"还原失败({e})"
            if problem is None:
                # ★ 验收:replace 不抛 ≠ 成功,目标回读必须逐字节等于快照(R17-P1)
                try:
                    verified = p.read_bytes() == data
                except Exception as e:
                    logger.error("回滚后回读 %s 失败: %s", p.name, e, exc_info=True)
                    verified = False
                if not verified:
                    problem = "还原后回读与快照不一致"
                    logger.error("回滚还原 %s 验收失败:盘上字节 != 快照", p.name)
            if problem is not None:
                # 保证留下已校验的救援副本:replace 没走到就复用已校验的工作 tmp,
                # 已被 replace 消耗(或字节不对)则另写一份
                try:
                    if tmp.read_bytes() == data:
                        rescue = tmp
                except Exception:
                    pass
                if rescue is None:
                    rescue = _write_verified_rescue(p, data, ts)
                if rescue is None:
                    problem += ",且救援快照也未能写入"
        else:
            try:
                p.unlink(missing_ok=True)
            except Exception as e:
                logger.error("回滚删除 %s 失败: %s", p.name, e, exc_info=True)
            # ★ 验收:动盘前不存在的文件,回滚后必须**确实**不存在(R17-P1)。
            # R18-P1#2:不能用 exists() —— 它把权限等 OSError 折叠成 False,
            # unlink 与 stat 同时被权限故障打掉时会误判"已删除"→ 谎报完整回滚。
            # 只有 FileNotFoundError 才算删除成功,其余异常一律记回滚失败。
            try:
                p.lstat()
            except FileNotFoundError:
                pass
            except Exception as e:
                logger.error("回滚删除 %s 后状态无法确认: %s", p.name, e, exc_info=True)
                problem = f"应删除的文件删除状态无法确认({e})"
            else:
                problem = "应删除的文件仍存在(恢复前本不存在,无需快照)"
        if problem is not None:
            failures.append({"path": p, "problem": problem, "rescue": rescue})
            # 停手:后面的文件保存着被顶下去的旧副本,不再触碰;但它们的内存快照
            # 要先落盘成救援文件,否则随请求结束消失(R17-P2);救援没写成也要
            # 逐文件明说(R18-P2)
            for q in paths[i + 1:]:
                if q in snapshots:
                    q_rescue = _write_verified_rescue(q, snapshots[q], ts)
                    q_problem = "未处理(前序回滚失败停手)"
                    if q_rescue is None:
                        q_problem += ",且救援快照未能写入"
                    failures.append({"path": q, "problem": q_problem, "rescue": q_rescue})
                    continue
                try:
                    q_on_disk = _exists_strict(q)
                except Exception as e:
                    failures.append({
                        "path": q,
                        "problem": f"未处理(前序回滚失败停手;存在性无法确认: {e})",
                        "rescue": None,
                    })
                    continue
                if q_on_disk:
                    failures.append({
                        "path": q,
                        "problem": "未处理(前序回滚失败停手;恢复前本不存在)",
                        "rescue": None,
                    })
                # 快照里没有且盘上也没有 = 已处于目标状态,无需记录
            return failures
    return failures


def _rollback_outcome_note(detail: str, failures: list) -> str:
    """按回滚真实结果给错误文案收尾 —— 全回滚且逐文件验收通过才说"已回滚"
    (R16-P1#1 + R17-P1);失败时逐文件列出问题与**真实存在**的救援路径,
    没有救援快照就不提(R17-P2)。"""
    if not failures:
        return f"{detail};已回滚到恢复前状态"
    parts = []
    for rec in failures:
        seg = f"{rec['path'].name}:{rec['problem']}"
        if rec["rescue"] is not None:
            seg += f"(已校验快照:{rec['rescue'].name})"
        parts.append(seg)
    return (
        f"{detail};且回滚未完全成功 —— {';'.join(parts)}。"
        "当前数据可能不一致,需人工核查数据目录"
    )


def _restored_user_cache(raw, restored_funds):
    """保留行情与分红资料，解除冻结金额与旧份额的绑定，裁去已退出本账户的基金。"""
    try:
        payload = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return None  # 读侧无法取得快照，保留原件供排查。
    funds = payload.get("funds") if isinstance(payload, dict) else None
    if not isinstance(funds, dict):
        return None
    codes = addressable_codes(restored_funds)
    changed = False
    for code, slot in list(funds.items()):
        if code not in codes:
            del funds[code]
            changed = True
            continue
        snapshot = slot.get("intraday_pnl_snapshot") if isinstance(slot, dict) else None
        if isinstance(snapshot, dict) and "daily_est_pnl" in snapshot:
            del snapshot["daily_est_pnl"]
            snapshot["recalculate_amount"] = True
            changed = True
    return payload if changed else None


def _persist_funds_with_rollover(
    restored_funds: list,
    source_label: str,
    store,
    *,
    schema_version: str,
) -> int:
    """把已经验证过的 funds list 落盘,带 .bak 滚动。返回最终基金数。

    流程(必须在 FUNDS_LOCK 内调用):
    0. ★ R15-P1:动盘前对 current / .bak / .bak.1 逐文件拍字节快照(存在性判定
       走 _exists_strict,R18-P1#2:exists() 会把权限错误折叠成"不存在",现存
       current 就会不进快照、不备份、直接被覆盖;这一步失败 = 恢复未开始)
    1. 滚动 .bak → .bak.1(快照里有才滚;R16-P2:失败即中止 → 统一回滚,不再
       warning 继续 —— 滚动失败 + 后续成功 = 原 .bak 从三文件链里彻底消失;
       R18-P1#1:replace 后 .bak.1 回读必须逐字节 == 原 .bak,不一致同样中止)
    2. 当前 funds.json → 新 .bak(让"恢复"操作本身可回退;R18-P1#1:.bak 是
       「恢复前 current」的唯一去处,replace 后 .bak 回读必须逐字节 == 原 current
       才允许步骤 3 覆盖 current —— 此前 replace 不抛即过,备份被截断照样覆盖,
       原数据从磁盘彻底消失且接口报成功,codex 注入坐实)
    3. 写标准化 payload 到 funds.json
    4. 写后校验(R16-P1#2 两道):a) funds.json 逐字节回读必须 == 写入内容
       (挡截断/写坏 —— 业务 loader 会把 decode_error 折叠成空列表不抛,只靠它
       sanity 形同虚设);b) 状态感知业务加载(load_funds_with_status),异常或
       status != ok 都算失败。
    任一步(1~4)失败:三文件按 current → .bak → .bak.1 顺序回写快照后再抛 ——
    一次失败的恢复**绝不**留下坏 current,也绝不吃掉回滚点(此前 sanity 失败时坏
    备份已覆盖 current,连续重试三次会把 current/.bak/.bak.1 全部吃成坏备份,违反
    本模块「坏文件不会污染当前数据」的契约;codex R15 实测坐实)。回滚本身也可能
    失败:每步验收实际落盘结果(回读 == 快照 / 确实已删除,R17-P1),失败即停手
    保住被顶下去的旧副本并留已校验救援快照,错误文案按逐文件真实结果措辞,绝不
    谎报"已回滚"、不宣称不存在的快照(R16-P1#1 + R17,见 _rollback_restore_files)。

    注:funds list 必须是已通过 _parse_backup_payload_or_400 验证过的
    (含 R15 的业务转换预检,所以走到步骤 4 还失败属于极端态,回滚是安全网)。

    ★ R14-P1#2:本函数是**有意的平行写入者**,不走 save_funds_at —— 恢复的
    「备份当前文件失败即中止 + 失败全量回滚」语义比咽喉的「备份失败告警继续」更严
    (恢复是破坏性覆盖)。代价是它拿不到保真还原,因此**必须**只接 verbatim 数据:
    restored_funds 一律未经 Decimal 化(见 _parse 的 R14 注),
    往这里传业务内存视图 = 把 D() 兜 0 的结果写盘。
    """
    store.lock.require_process_lock()
    normalized_payload = {
        "_schema_version": schema_version,
        "funds": restored_funds,
    }
    normalized_bytes = json.dumps(
        normalized_payload, ensure_ascii=False, indent=2, default=decimal_default
    ).encode("utf-8")

    funds_file = _funds_file_of(store)
    store.ensure_dirs()
    bak1 = funds_file.with_name(funds_file.name + ".bak")
    bak2 = funds_file.with_name(funds_file.name + ".bak.1")

    # 0. 动盘前快照(funds 文件是 KB 级,进内存无压力;调用方持锁,快照即真相)。
    #    R18-P1#2:存在性判定用 _exists_strict —— exists() 把权限错误折叠成 False,
    #    会把 stat 不到的现存 current 当不存在 → 不进快照、跳过备份、直接被覆盖。
    #    这里还没动盘,任何异常都如实报"恢复未开始"。
    paths = (funds_file, bak1, bak2)
    try:
        snapshots = {p: p.read_bytes() for p in paths if _exists_strict(p)}
        cache_path = store.user_cache_file
        cache_payload = None
        if _exists_strict(cache_path):
            cache_bytes = cache_path.read_bytes()
            cache_payload = _restored_user_cache(cache_bytes, restored_funds)
            if cache_payload is not None:
                snapshots[cache_path] = cache_bytes
    except Exception as e:
        logger.error("恢复前无法确认现有文件状态 (source=%s): %s", source_label, e, exc_info=True)
        raise HTTPException(
            status_code=500, detail=f"无法确认现有文件状态,恢复未开始: {e}"
        ) from e

    try:
        # 1. 滚 .bak → .bak.1(R16-P2:失败即中止,走统一回滚;判据用快照 ——
        #    锁内快照即真相,不二次 stat)
        if bak1 in snapshots:
            try:
                bak1.chmod(0o600, follow_symlinks=False)
                _replace_with_retry(bak1, bak2)
            except Exception as e:
                logger.error("恢复前 .bak → .bak.1 轮转失败,中止: %s", e, exc_info=True)
                raise HTTPException(status_code=500, detail=f"恢复前备份轮转失败: {e}") from e
            # ★ R18-P1#1 验收:replace 不抛 ≠ 成功,.bak.1 回读必须 == 原 .bak
            try:
                rotated_ok = bak2.read_bytes() == snapshots[bak1]
            except Exception as e:
                logger.error("恢复前 .bak.1 轮转后回读失败: %s", e, exc_info=True)
                rotated_ok = False
            if not rotated_ok:
                raise HTTPException(
                    status_code=500,
                    detail="恢复前 .bak 轮转后回读与原 .bak 不一致(疑似写入损坏)",
                )

        # 2. 当前 funds.json → 新 .bak(覆盖 current 前必须验收这份备份,R18-P1#1:
        #    .bak 是"恢复前 current"的唯一去处,验收不过就覆盖 = 原数据全盘丢失)
        if funds_file in snapshots:
            try:
                tmp_bak = bak1.with_name(f"{bak1.name}.restore.tmp")
                _write_private_bytes(tmp_bak, snapshots[funds_file])
                _replace_with_retry(tmp_bak, bak1)
            except Exception as e:
                logger.error("恢复前拷当前 funds.json 到 .bak 失败,中止: %s", e, exc_info=True)
                raise HTTPException(status_code=500, detail=f"备份当前文件失败: {e}") from e
            # ★ R18-P1#1 验收:.bak 回读必须 == 原 current,才允许步骤 3 覆盖 current
            try:
                bak_ok = bak1.read_bytes() == snapshots[funds_file]
            except Exception as e:
                logger.error("恢复前 .bak 备份后回读失败: %s", e, exc_info=True)
                bak_ok = False
            if not bak_ok:
                raise HTTPException(
                    status_code=500,
                    detail="恢复前备份当前文件后回读与原 funds.json 不一致(疑似写入损坏)",
                )

        # 先失效旧金额，再换持仓。中途退出也不会让新份额读到旧金额。
        if cache_payload is not None:
            paths = (*paths, cache_path)
            _core_config.save_json_file(cache_path, cache_payload, mode=0o600)
            if json.loads(cache_path.read_bytes()) != cache_payload:
                raise ValueError("恢复时用户缓存回读不一致")

        # 3. 写标准化 payload
        try:
            tmp_funds = funds_file.with_name(f"{funds_file.name}.restore.tmp")
            _write_private_bytes(tmp_funds, normalized_bytes)
            _replace_with_retry(tmp_funds, funds_file)
        except Exception as e:
            logger.error("恢复 funds.json 失败 (source=%s): %s", source_label, e, exc_info=True)
            raise HTTPException(status_code=500, detail=f"恢复失败: {e}") from e

        # 4a. 逐字节回读(R16-P1#2:先挡截断/写坏,再谈业务口径)
        try:
            written_back = funds_file.read_bytes()
        except Exception as e:
            logger.error("恢复后回读 funds.json 失败 (source=%s): %s", source_label, e, exc_info=True)
            raise HTTPException(status_code=500, detail=f"恢复后回读 funds.json 失败: {e}") from e
        if written_back != normalized_bytes:
            logger.error(
                "恢复后 funds.json 与写入内容不一致 (source=%s, 盘上 %d 字节 vs 应写 %d 字节)",
                source_label, len(written_back), len(normalized_bytes),
            )
            raise HTTPException(
                status_code=500, detail="恢复后 funds.json 与写入内容不一致(疑似写入损坏)"
            )
        # 4b. 状态感知业务加载(异常或 status != ok 都算失败;不用吞状态的 load_funds)
        try:
            restored, status = _load_funds_with_status_of(store)
        except Exception as e:
            logger.error("恢复后读 funds.json 异常 (source=%s): %s", source_label, e, exc_info=True)
            raise HTTPException(status_code=500, detail="恢复后未通过业务加载校验") from e
        if status != _core_config.FUNDS_STATUS_OK:
            logger.error("恢复后业务加载状态异常 (source=%s, status=%s)", source_label, status)
            raise HTTPException(status_code=500, detail=f"恢复后业务加载状态异常({status})")
        return len(restored)
    except HTTPException as he:
        unrestored = _rollback_restore_files(snapshots, paths)
        raise HTTPException(
            status_code=he.status_code, detail=_rollback_outcome_note(he.detail, unrestored)
        ) from he
    except Exception as e:
        unrestored = _rollback_restore_files(snapshots, paths)
        logger.error("恢复过程异常 (source=%s): %s", source_label, e, exc_info=True)
        raise HTTPException(
            status_code=500, detail=_rollback_outcome_note(f"恢复失败: {e}", unrestored)
        ) from e


def restore_from_uploaded_bytes(filename: str, raw: bytes, store) -> dict:
    """接收用户上传的本地备份(zip 或裸 funds.json),验证后写入。

    自动按 magic bytes 检测格式(不信任文件后缀):
    - zip(PK\\x03\\x04):解压找 funds.json
    - json({...} 或 [...]):直接当 funds.json 内容

    安全策略:
    - 大小上限 MAX_UPLOAD_BYTES,挡住误传或 DoS 探测
    - zip 二次校验 + 成员白名单 + 解压大小上限,挡 zip bomb
    - JSON 解析 + 顶层 object + funds 列表 + 金额业务转换预检(深拷贝上跑,R15)
      四重校验,任一失败立即 400
    - 验证全部通过才动磁盘(滚 .bak + 写 funds.json);备份/轮转写入与写后一样
      逐字节回读验收(R16+R18),外加状态感知业务加载,任一失败则三文件回滚
      (R15)—— 坏文件不会污染当前数据,也不会吃掉 .bak 回滚点;回滚每步验收
      落盘结果(存在性走 lstat 显式探测,R18)、失败留已校验救援快照(candidate
      先行,校验过才转正名,R18),文案逐文件如实,绝不谎报"已回滚"或不存在的
      快照(R16+R17+R18)
    - 全程 FUNDS_LOCK 串行,避免与 buy/sell 并发覆盖
    """
    if not raw:
        raise HTTPException(status_code=400, detail="上传内容为空")
    if len(raw) > MAX_UPLOAD_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"上传文件过大({len(raw)} 字节,上限 {MAX_UPLOAD_BYTES})",
        )

    # 按 magic bytes 自动检测格式(不信任 filename 后缀,用户可能改名)
    head = raw[:4]
    if head[:2] == b"PK":
        funds_bytes = _extract_funds_json_from_zip(filename, raw)
        source_label = f"zip:{filename}"
    else:
        # 视为裸 funds.json — 解析阶段会做严格校验,非 JSON 直接 400
        funds_bytes = raw
        source_label = f"json:{filename}"

    with _funds_lock_of(store):
        restored_funds, schema_version = _parse_backup_payload_or_400(filename, funds_bytes)
        fund_count = _persist_funds_with_rollover(
            restored_funds,
            source_label,
            store=store,
            schema_version=schema_version,
        )
        # v1.14.3:funds.json 已整体替换,旧的写请求去重记录指向的写入未必还在,一并作废(仍在资金锁内):
        #   只留标识,同一标识再来 409,既不当作已记录、也不当作新的一笔。
        write_requests.forget_all(store)

        from web.cache_state import WRITE_INVALIDATION_KEYS, invalidate_read_cache
        from web.services.page_refresh import retire_after_hard_write
        retire_after_hard_write(store)
        try:
            invalidate_read_cache(*WRITE_INVALIDATION_KEYS, scope=store.username)
        except Exception:  # noqa: BLE001 — 持仓已落盘，页面读取还会核对磁盘身份。
            logger.warning("恢复后清理读缓存失败", exc_info=True)
    try:
        # v1.6.16(deep-audit):恢复整体替换了 funds.json(shares/cost 变更),必须一并清今日快照
        # 标记 —— 否则 record_daily_snapshot 因标记==today 早退,组合走势图今日点
        # 会固化为恢复前的市值直到次日翻篇。这是七条写路径里唯一漏掉 invalidate_today_snapshot 的。
        from web.services.snapshot_service import invalidate_today_snapshot
        invalidate_today_snapshot(scope=store.username)
    except Exception:
        pass

    return {
        "ok": True,
        "source": source_label,
        "fund_count": fund_count,
        "message": f"已从 {filename} 恢复({fund_count} 只基金),原 funds.json 已滚到 funds.json.bak",
    }
