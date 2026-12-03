# -*- coding: utf-8 -*-
"""
SNMP 盘点轮询核心（管理端）。

严格使用 PySNMP（同步 hlapi）发送 SNMPv2c GET / GETBULK：
  1. 轮次开始先 GET snmpEngineBoots，记录 boots_start；
  2. 分别翻页读取 ifName 与 ifOperStatus 两列：
       - 每次请求只发一个 GETBULK（non-repeaters=0, max-repetitions=当前 reps）；
       - 收到 tooBig(error-status=1)：reps 减半后【用同一游标重发】，
         即“各列从上次读到的位置继续”；
       - 游标 = 本列最后一个已接受的 OID（下一次 GETBULK 取其严格后继）；
       - reps 已降到 1 仍收到 tooBig -> 致命错误 toobig_min；
       - errorIndication（超时等）-> 致命错误 timeout/network；
  3. 两列读完后再 GET 一次 snmpEngineBoots：
       - boots 变化 -> 判定重启/换表，整轮数据作废（error_kind=restart）；
  4. 按 ifIndex（OID 末段）对齐两列，缺项为 None，由上层渲染为“未知”。

本轮发出的每一个 SNMP 请求（含 boots GET、tooBig 重发）都计入 request_count，
且与样例代理侧的请求计数一一对应（实测可交叉核对）。

实现说明：pysnmp 4.4 的 hlapi.bulkCmd 是“漫游生成器”，一个响应中的多个
varbind 会被拆成多次 yield，继续 next 还会自动翻页。这里以 maxCalls=1
限定每个生成器只处理一个网络响应并排空其全部行，因此一次 session.bulk()
恰好对应一个 GETBULK 请求。每轮复用一个 SnmpEngine/UdpTransportTarget，
避免每次请求重建异步分发器（本机实测单次调用从 ~500ms 降到 ~2ms）。
"""

import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from pysnmp.hlapi import (
    ContextData,
    CommunityData,
    ObjectIdentity,
    ObjectType,
    SnmpEngine,
    UdpTransportTarget,
    getCmd,
    bulkCmd,
)

# 标准 MIB OID（点分字符串，PySNMP 可直接识别）
OID_SNMP_ENGINE_BOOTS = "1.3.6.1.6.3.10.2.1.6.0"
PREFIX_IFNAME = "1.3.6.1.2.1.31.1.1.1.1"      # ifName
PREFIX_IFOPERSTATUS = "1.3.6.1.2.1.2.2.1.8"  # ifOperStatus

SNMP_ERROR_TOO_BIG = 1
MIN_REPETITIONS = 1
MAX_PAGES_PER_COLUMN = 2000  # 防御性上限，避免异常代理导致死循环


class PollError(Exception):
    """本轮盘点的致命失败；kind 供上层区分原因。"""

    def __init__(self, kind: str, reason: str):
        super().__init__(reason)
        self.kind = kind
        self.reason = reason


@dataclass
class ColumnStats:
    key: str
    title: str
    requests: int = 0          # 该列发出的 GETBULK 总数（含 tooBig 重试）
    toobig_count: int = 0
    cells: int = 0             # 收集到的本列单元格数
    final_reps: int = 0
    shrink_path: list = field(default_factory=list)  # 每次缩小时的 (old_reps, new_reps)
    cells_map: Dict[int, str] = field(default_factory=dict)  # ifIndex -> 原始值文本


@dataclass
class PollResult:
    ok: bool
    error_kind: Optional[str] = None
    reason: Optional[str] = None
    names: Dict[int, str] = field(default_factory=dict)
    oper: Dict[int, int] = field(default_factory=dict)
    boots_start: Optional[int] = None
    boots_end: Optional[int] = None
    requests: int = 0          # 本轮全部 SNMP 请求数
    get_requests: int = 0
    bulk_requests: int = 0
    toobig_count: int = 0
    elapsed_ms: int = 0
    columns: Dict[str, ColumnStats] = field(default_factory=dict)

    def to_meta(self) -> dict:
        return {
            "requests": self.requests,
            "get_requests": self.get_requests,
            "bulk_requests": self.bulk_requests,
            "toobig_count": self.toobig_count,
            "elapsed_ms": self.elapsed_ms,
            "boots_start": self.boots_start,
            "boots_end": self.boots_end,
            "columns": {
                k: {
                    "title": c.title,
                    "requests": c.requests,
                    "toobig_count": c.toobig_count,
                    "cells": c.cells,
                    "final_reps": c.final_reps,
                    "shrink_path": c.shrink_path,
                }
                for k, c in self.columns.items()
            },
        }


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------
def _oid_dotted(oid_object) -> str:
    # lookupMib=False 时 ObjectIdentity.prettyPrint() 即点分 OID
    return str(oid_object.prettyPrint())


def _decode_value(value) -> str:
    as_octets = getattr(value, "asOctets", None)
    if callable(as_octets):
        try:
            return as_octets().decode("utf-8")
        except Exception:
            pass
    return str(value.prettyPrint())


def _classify_indication(error_indication) -> Tuple[str, str]:
    text = str(error_indication)
    name = type(error_indication).__name__
    if "Timeout" in name or "timeout" in text.lower() or "timed out" in text.lower():
        return "timeout", f"SNMP 超时：{text}（retries=0，单个请求只发一次）"
    return "network", f"SNMP 通信错误：{name}: {text}"


# ---------------------------------------------------------------------------
# 一轮盘点共享的 PySNMP 会话（一个 SnmpEngine / 一个传输目标）
# ---------------------------------------------------------------------------
class SnmpSession:
    def __init__(self, host: str, port: int, community: str, timeout: float):
        self.host = host
        self.port = port
        self.timeout = timeout
        self.engine = SnmpEngine()
        self.target = UdpTransportTarget(
            (host, port), timeout=timeout, retries=0
        )
        self.auth = CommunityData(community, mpModel=1)  # mpModel=1 => SNMPv2c

    def get_integer(self, oid: str) -> int:
        gen = getCmd(
            self.engine, self.auth, self.target, ContextData(),
            ObjectType(ObjectIdentity(oid)),
            lookupMib=False,
        )
        try:
            indication, error_status, _error_index, var_binds = next(gen)
        except StopIteration:
            raise PollError("network", "SNMP GET 生成器未返回任何结果")
        finally:
            gen.close()

        if indication is not None:
            kind, reason = _classify_indication(indication)
            raise PollError(kind, reason)
        if error_status is not None and int(error_status) != 0:
            raise PollError(
                "snmp_error",
                f"GET {oid} 返回 SNMP 错误：{error_status.prettyPrint()}"
            )
        if not var_binds:
            raise PollError("snmp_error", f"GET {oid} 没有返回变量绑定")
        return int(var_binds[0][1])

    def bulk(self, base_oid: str, max_reps: int) -> Tuple[int, List[Tuple[str, object]]]:
        """
        发送一个 GETBULK 并排空该响应的全部 varbind。
        返回 (error_status, [(oid_str, raw_value), ...])；
        errorIndication 抛 PollError；tooBig 时 error_status=1、列表为空。
        """
        gen = bulkCmd(
            self.engine, self.auth, self.target, ContextData(),
            0,                          # non-repeaters = 0
            max_reps,
            ObjectType(ObjectIdentity(base_oid)),
            lookupMib=False,
            maxCalls=1,                 # 只处理一个网络响应，不自动翻下一页
        )
        collected: List[Tuple[str, object]] = []
        indication = None
        status_int = 0
        try:
            while True:
                try:
                    tup = next(gen)
                except StopIteration:
                    break
                ind, error_status, _error_index, row = tup
                if indication is None:
                    indication = ind
                    status_int = int(error_status) if error_status is not None else 0
                if ind is not None or status_int != 0:
                    break
                for vb in row:
                    collected.append((_oid_dotted(vb[0]), vb[1]))
        finally:
            gen.close()

        if indication is not None:
            kind, reason = _classify_indication(indication)
            raise PollError(kind, reason)
        return status_int, collected


# ---------------------------------------------------------------------------
# 单列翻页（带 tooBig 缩尺 + 游标续读）
# ---------------------------------------------------------------------------
def walk_column(*, session: SnmpSession, prefix: str, title: str,
                initial_reps: int, counter: dict) -> ColumnStats:
    stats = ColumnStats(key=prefix, title=title, final_reps=initial_reps)
    cursor = prefix            # 首次请求以列对象 OID 为基，取其严格后继
    reps = initial_reps
    seen_cells: Dict[int, str] = {}
    pages = 0

    while True:
        pages += 1
        if pages > MAX_PAGES_PER_COLUMN:
            raise PollError(
                "walk_limit",
                f"{title} 翻页超过 {MAX_PAGES_PER_COLUMN} 页仍未结束，"
                "可能代理 OID 序列异常"
            )

        # 请求一旦发出即计数（即使随后超时抛错，也应计入本轮请求数）
        counter["requests"] += 1
        counter["bulk"] += 1
        stats.requests += 1
        status, rows = session.bulk(cursor, reps)

        if status == SNMP_ERROR_TOO_BIG:
            stats.toobig_count += 1
            counter["toobig"] += 1
            if reps <= MIN_REPETITIONS:
                exc = PollError(
                    "toobig_min",
                    f"{title} 列在 max-repetitions={MIN_REPETITIONS}（最小请求）时"
                    "仍收到 tooBig：样例回包大小上限设置过低，单个变量绑定都装不下。"
                    "请调大“回包大小上限”后重试。"
                )
                exc.column_stats = stats  # type: ignore[attr-defined]
                raise exc
            new_reps = max(MIN_REPETITIONS, reps // 2)
            if new_reps >= reps:
                new_reps = reps - 1
            stats.shrink_path.append((reps, new_reps))
            stats.final_reps = new_reps
            reps = new_reps
            # 关键：游标不动，用缩小后的请求从上次读到的位置继续
            continue

        if status != 0:
            raise PollError(
                "snmp_error",
                f"{title} 列 GETBULK(base={cursor}) 返回 SNMP 错误码 {status}"
            )

        if not rows:
            # 空回包且无错误：该列已到 MIB 视图末尾
            break

        last_in_prefix_oid = None
        crossed_prefix = False
        for oid_str, value in rows:
            if oid_str.startswith(prefix + "."):
                try:
                    if_index = int(oid_str.rsplit(".", 1)[1])
                except ValueError:
                    continue
                seen_cells[if_index] = _decode_value(value)
                last_in_prefix_oid = oid_str
            else:
                # 本页已经扫到本列子树之外（GETBULK 一次取多个后继，越过列尾）
                crossed_prefix = True

        stats.cells = len(seen_cells)

        if crossed_prefix or last_in_prefix_oid is None:
            # 列读完：越界条目属于其它列/标量，丢弃
            break

        if last_in_prefix_oid == cursor:
            # 代理没有推进游标，避免死循环
            raise PollError(
                "walk_stuck",
                f"{title} 翻页游标未推进（{cursor}），代理行为异常"
            )
        cursor = last_in_prefix_oid

    stats.final_reps = reps
    stats.cells = len(seen_cells)
    stats.cells_map = seen_cells
    return stats


# ---------------------------------------------------------------------------
# 一轮完整盘点
# ---------------------------------------------------------------------------
def run_inventory(*, host: str = "127.0.0.1", port: int = 1161,
                  community: str = "public", timeout: float = 2.0,
                  initial_reps: int = 10) -> PollResult:
    started = time.monotonic()
    counter = {"requests": 0, "get": 0, "bulk": 0, "toobig": 0}
    result = PollResult(ok=False)
    session = SnmpSession(host, port, community, timeout)

    def finish_error(exc: PollError) -> PollResult:
        result.ok = False
        result.error_kind = exc.kind
        result.reason = exc.reason
        result.requests = counter["requests"]
        result.get_requests = counter["get"]
        result.bulk_requests = counter["bulk"]
        result.toobig_count = counter["toobig"]
        result.elapsed_ms = int((time.monotonic() - started) * 1000)
        return result

    # 1) 轮次开始时的 boots
    counter["requests"] += 1
    counter["get"] += 1
    try:
        boots_start = session.get_integer(OID_SNMP_ENGINE_BOOTS)
    except PollError as exc:
        return finish_error(exc)
    result.boots_start = boots_start

    # 2a) ifName 列
    try:
        name_stats = walk_column(
            session=session, prefix=PREFIX_IFNAME, title="ifName 端口名",
            initial_reps=initial_reps, counter=counter,
        )
    except PollError as exc:
        partial = getattr(exc, "column_stats", None)
        if partial is not None:
            result.columns["ifName"] = partial
        return finish_error(exc)

    # 2b) ifOperStatus 列
    try:
        oper_stats = walk_column(
            session=session, prefix=PREFIX_IFOPERSTATUS, title="ifOperStatus 链路状态",
            initial_reps=initial_reps, counter=counter,
        )
    except PollError as exc:
        result.columns["ifName"] = name_stats
        partial = getattr(exc, "column_stats", None)
        if partial is not None:
            result.columns["ifOperStatus"] = partial
        return finish_error(exc)

    result.columns["ifName"] = name_stats
    result.columns["ifOperStatus"] = oper_stats
    result.names = dict(name_stats.cells_map)
    # oper 值在翻页时按文本解码，这里转回 int
    oper_map: Dict[int, int] = {}
    for idx, raw in oper_stats.cells_map.items():
        try:
            oper_map[idx] = int(str(raw).strip())
        except (TypeError, ValueError):
            oper_map[idx] = -1  # 无法解析的状态值
    result.oper = oper_map

    # 3) 轮次结束时再读 boots
    counter["requests"] += 1
    counter["get"] += 1
    try:
        boots_end = session.get_integer(OID_SNMP_ENGINE_BOOTS)
    except PollError as exc:
        return finish_error(exc)
    result.boots_end = boots_end

    # 4) boots 未变才允许更新盘点
    if boots_end != boots_start:
        return finish_error(PollError(
            "restart",
            f"盘点期间检测到交换机重启/换表：snmpEngineBoots 由 {boots_start} 变为 "
            f"{boots_end}。两列数据可能来自不同代际，本轮盘点作废，"
            "保留上一次成功盘点并标记为过时。"
        ))

    result.ok = True
    result.error_kind = None
    result.reason = None
    result.requests = counter["requests"]
    result.get_requests = counter["get"]
    result.bulk_requests = counter["bulk"]
    result.toobig_count = counter["toobig"]
    result.elapsed_ms = int((time.monotonic() - started) * 1000)
    return result


# ifOperStatus 标准枚举
OPER_STATUS_LABELS = {
    1: ("up", "正常 (up)"),
    2: ("down", "断开 (down)"),
    3: ("testing", "测试中 (testing)"),
    4: ("unknown", "未知 (unknown)"),
    5: ("dormant", "休眠 (dormant)"),
    6: ("notPresent", "未安装 (notPresent)"),
    7: ("lowerLayerDown", "下层断开 (lowerLayerDown)"),
}


def align_rows(names: Dict[int, str], oper: Dict[int, int]) -> list:
    """按 ifIndex 并集对齐两列；缺项为 None（前端显示“未知”）。"""
    rows = []
    for idx in sorted(set(names) | set(oper)):
        name = names.get(idx)
        status_code = oper.get(idx)
        label = OPER_STATUS_LABELS.get(status_code, (None, None)) if status_code is not None else (None, None)
        rows.append({
            "ifIndex": idx,
            "ifName": name,                       # None -> 前端“未知”
            "ifOperStatus": status_code,          # None -> 前端“未知”
            "oper_text": label[0],
            "oper_label": label[1],
            "name_missing": name is None,
            "status_missing": status_code is None,
        })
    return rows
