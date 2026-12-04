# -*- coding: utf-8 -*-
"""
割接时刻核验引擎（管理端，严格使用 PySNMP 同步 GET）。

核验目标：对用户勾选的多个端口，判断“最近一次链路变化（ifLastChange）”
发生在用户填写的割接时刻 T 之前还是之后。

时间范围推算（核心）
--------------------
每个 GET 在【同一个报文】里读取三个标量/列对象：
  snmpEngineBoots.0            1.3.6.1.6.3.10.2.1.6.0
  sysUpTime.0                  1.3.6.1.2.1.1.3.0        （单位 cs，自本次启动）
  ifLastChange.<ifIndex>       1.3.6.1.2.1.2.2.1.9.<i>  （单位 cs，与 sysUpTime 同一时钟）

客户端在调用 PySNMP 前后各取一次墙钟 t_send / t_recv（包住整个收发过程，
比真实 UDP 发包/收包略宽，是保守包络）。设回包中 sysUpTime=U、ifLastChange=L
（均为百分之一秒），则变化时刻相对 sysUpTime 采样点早
  age = (U - L) / 100 秒；
而 sysUpTime 采样瞬间落在 [t_send, t_recv] 内，因此本次读数给出的
变化时间范围为：
  [ t_send - age,  t_recv - age ]
区间宽度约等于本次请求的往返耗时（含样例注入的首查延迟）。

判定规则
--------
  * 合用区间整体 hi < T            -> before（割接前）
  * 合用区间整体 lo > T            -> after（割接后）
  * T 落在区间内（含边界）          -> 需要补查；
  * 补查得到的新读数只有在【同一 snmpEngineBoots 且 ifLastChange 未变】时，
    才能与原读数取交集缩窄范围（同一真实事件必须同时落在所有区间内）；
  * 补查发现 boots 变化（重启）或该口 ifLastChange 变化（端口又变），
    原事件无法与新读数合用 -> 该口结论 unverifiable（无法核实）；
  * ifLastChange=0（无变化记录）    -> no_record，不判前后；
  * 超过最长等待时间仍跨 T          -> undetermined，并给出原因；
  * 回包 tooBig / 超时 / 缺项：多口批次自动降级为单口报文继续；
    单个口失败只影响该口（query_failed），绝不抹掉其它口已核实的结论。

本轮发出的每一个 GET（含 tooBig 的批次与降级后的单口重发）都计入 get_count，
与样例代理侧 get_requests_total 可交叉核对。
"""

import os
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from pysnmp.hlapi import (
    ContextData,
    CommunityData,
    ObjectIdentity,
    ObjectType,
    SnmpEngine,
    UdpTransportTarget,
    getCmd,
)

OID_SNMP_ENGINE_BOOTS = "1.3.6.1.6.3.10.2.1.6.0"
OID_SYSUPTIME = "1.3.6.1.2.1.1.3.0"
PREFIX_IFLASTCHANGE = "1.3.6.1.2.1.2.2.1.9"

SNMP_ERROR_TOO_BIG = 1

# 逐口结论码（straddle/pending 为内部工作态，输出前会定稿）
STATUS_BEFORE = "before"                # 割接前
STATUS_AFTER = "after"                  # 割接后
STATUS_UNDETERMINED = "undetermined"    # 到最长等待仍无法判定
STATUS_UNVERIFIABLE = "unverifiable"   # 补查发现重启/端口再变，原事件无法核实
STATUS_NO_RECORD = "no_record"         # 无变化记录（ifLastChange=0）
STATUS_QUERY_FAILED = "query_failed"   # 该口查询失败（超时/缺项/最小包仍 tooBig）
STATUS_STRADDLE = "straddle"           # 区间跨过割接时刻，待补查
STATUS_PENDING = "pending"             # 尚未拿到有效读数

TERMINAL_STATUSES = {
    STATUS_BEFORE, STATUS_AFTER, STATUS_UNDETERMINED,
    STATUS_UNVERIFIABLE, STATUS_NO_RECORD, STATUS_QUERY_FAILED,
}

POLL_INTERVAL = float(os.environ.get("CUTOVER_POLL_INTERVAL", "0.2"))
MAX_SUPPLEMENT_ROUNDS = 200  # 防御性上限（最长等待本身已约束循环）


class CutoverPacketError(Exception):
    """单个 GET 报文的传输级失败（超时/网络错误）。"""

    def __init__(self, kind: str, reason: str):
        super().__init__(reason)
        self.kind = kind
        self.reason = reason


@dataclass
class Reading:
    """一次成功 GET 对某个事件给出的时间范围读数（同一包内所有口共享包级时刻）。"""
    seq: int
    t_send: float
    t_recv: float
    boots: int
    uptime_cs: int
    lc_cs: int
    range_lo: float
    range_hi: float
    rtt_ms: float


@dataclass
class PortCheck:
    if_index: int
    if_name: Optional[str] = None
    status: str = STATUS_PENDING
    reason: str = ""
    readings: List[Reading] = field(default_factory=list)
    baseline_boots: Optional[int] = None
    baseline_lc: Optional[int] = None
    range_lo: Optional[float] = None   # 合用（交集）后的下界
    range_hi: Optional[float] = None    # 合用（交集）后的上界
    first_lo: Optional[float] = None     # 首查区间
    first_hi: Optional[float] = None
    packets: int = 0                    # 涉及该口的 GET 包数（含失败/tooBig 包）
    warnings: List[str] = field(default_factory=list)
    last_error: Optional[str] = None
    change_detected: Optional[dict] = None

    def to_dict(self, cutover_epoch: float) -> dict:
        return {
            "if_index": self.if_index,
            "if_name": self.if_name,
            "status": self.status,
            "reason": self.reason,
            "cutover_epoch": cutover_epoch,
            "range_lo": self.range_lo,
            "range_hi": self.range_hi,
            "first_range": (
                {"lo": self.first_lo, "hi": self.first_hi}
                if self.first_lo is not None else None
            ),
            "reading_count": len(self.readings),
            "packet_count": self.packets,
            "baseline_boots": self.baseline_boots,
            "baseline_lc_cs": self.baseline_lc,
            "change_detected": self.change_detected,
            "warnings": self.warnings,
            "last_error": self.last_error,
            "readings": [
                {
                    "seq": r.seq,
                    "t_send": r.t_send,
                    "t_recv": r.t_recv,
                    "boots": r.boots,
                    "uptime_cs": r.uptime_cs,
                    "lc_cs": r.lc_cs,
                    "lo": r.range_lo,
                    "hi": r.range_hi,
                    "rtt_ms": r.rtt_ms,
                }
                for r in self.readings
            ],
        }


@dataclass
class CutoverResult:
    cutover_epoch: float
    max_wait_seconds: float
    ports: Dict[int, PortCheck] = field(default_factory=dict)
    get_count: int = 0
    toobig_count: int = 0
    fallback_groups: int = 0     # 多口批次因 tooBig/传输失败降级为单口的次数
    missing_item_count: int = 0
    supplement_rounds: int = 0
    deadline_exceeded: bool = False
    elapsed_ms: int = 0

    def counts(self) -> dict:
        c = {s: 0 for s in (
            STATUS_BEFORE, STATUS_AFTER, STATUS_UNDETERMINED,
            STATUS_UNVERIFIABLE, STATUS_NO_RECORD, STATUS_QUERY_FAILED,
            STATUS_STRADDLE, STATUS_PENDING,
        )}
        for p in self.ports.values():
            c[p.status] = c.get(p.status, 0) + 1
        return c

    def to_dict(self) -> dict:
        return {
            "cutover_epoch": self.cutover_epoch,
            "max_wait_seconds": self.max_wait_seconds,
            "get_count": self.get_count,
            "toobig_count": self.toobig_count,
            "fallback_groups": self.fallback_groups,
            "missing_item_count": self.missing_item_count,
            "supplement_rounds": self.supplement_rounds,
            "deadline_exceeded": self.deadline_exceeded,
            "elapsed_ms": self.elapsed_ms,
            "counts": self.counts(),
            "ports": [
                self.ports[i].to_dict(self.cutover_epoch)
                for i in sorted(self.ports)
            ],
        }


# ---------------------------------------------------------------------------
# PySNMP GET（带墙钟包络）
# ---------------------------------------------------------------------------
class CutoverSnmpClient:
    def __init__(self, host: str, port: int, community: str, timeout: float):
        self.engine = SnmpEngine()
        self.target = UdpTransportTarget((host, port), timeout=timeout, retries=0)
        self.auth = CommunityData(community, mpModel=1)  # SNMPv2c
        self.seq = 0

    def get_timed(self, oids: List[str]) -> dict:
        """发送一个 GET 并返回 {seq, error_status, binds:{oid: int|None}, t_send, t_recv}。
        errorIndication（超时等）抛 CutoverPacketError；SNMP error-status 原样返回。"""
        self.seq += 1
        seq = self.seq
        gen = getCmd(
            self.engine, self.auth, self.target, ContextData(),
            *[ObjectType(ObjectIdentity(o)) for o in oids],
            lookupMib=False,
        )
        t_send = time.time()
        try:
            try:
                indication, error_status, _error_index, var_binds = next(gen)
            except StopIteration:
                raise CutoverPacketError("network", "SNMP GET 生成器未返回任何结果")
        finally:
            gen.close()
        t_recv = time.time()

        if indication is not None:
            text = str(indication)
            name = type(indication).__name__
            if "Timeout" in name or "timeout" in text.lower() or "timed out" in text.lower():
                raise CutoverPacketError(
                    "timeout", f"SNMP 超时：{text}（retries=0，单个请求只发一次）")
            raise CutoverPacketError("network", f"SNMP 通信错误：{name}: {text}")

        status = int(error_status) if error_status is not None else 0
        binds: Dict[str, Optional[int]] = {}
        for vb in var_binds:
            oid_str = str(vb[0].prettyPrint())
            try:
                binds[oid_str] = int(vb[1])
            except (TypeError, ValueError):
                binds[oid_str] = None
        return {
            "seq": seq,
            "error_status": status,
            "binds": binds,
            "t_send": t_send,
            "t_recv": t_recv,
        }


def packet_oids(indices: List[int]) -> List[str]:
    return [OID_SNMP_ENGINE_BOOTS, OID_SYSUPTIME] + [
        f"{PREFIX_IFLASTCHANGE}.{i}" for i in indices
    ]


def change_interval(t_send: float, t_recv: float, uptime_cs: int, lc_cs: int):
    """按任务规定的公式由收发时刻与两个 TimeTicks 推算变化时间范围。"""
    age_seconds = (int(uptime_cs) - int(lc_cs)) / 100.0
    return t_send - age_seconds, t_recv - age_seconds


# ---------------------------------------------------------------------------
# 一轮割接核验状态机
# ---------------------------------------------------------------------------
def run_cutover_check(*, host: str = "127.0.0.1", port: int = 1161,
                      community: str = "public", timeout: float = 1.5,
                      indices: List[int], cutover_epoch: float,
                      max_wait_seconds: float = 8.0,
                      names: Optional[Dict[int, str]] = None) -> CutoverResult:
    started_mono = time.monotonic()
    result = CutoverResult(
        cutover_epoch=float(cutover_epoch),
        max_wait_seconds=float(max_wait_seconds),
    )
    result.ports = {
        i: PortCheck(if_index=i, if_name=(names or {}).get(i))
        for i in indices
    }
    # 每轮核验新建一个 PySNMP 引擎/传输目标并在本轮各 GET 间复用：
    # 同步 hlapi 基于 asyncore 分发器，跨请求/跨 FastAPI 工作线程复用同一
    # SnmpEngine 会出现响应错配；与 snmp_poller 的“一轮一会话”模式保持一致。
    # 首轮冷启动约数百毫秒，被收发包络保守地计入区间宽度，不影响单侧判定。
    client = CutoverSnmpClient(host, port, community, timeout)
    # 最长等待只约束“补查阶段”；首查（含可调延迟）与降级单口总是尽力完成。
    deadline_mono = started_mono + max(0.0, float(max_wait_seconds))

    def send_one(oids: List[str]) -> dict:
        # 请求一旦发出即计数（即使随后超时抛错），保证 GET 次数精确
        result.get_count += 1
        pkt = client.get_timed(oids)
        # 报文序号按本轮 GET 顺序编号（客户端内部序号跨轮累加，仅作底层标记）
        pkt["seq"] = result.get_count
        return pkt

    def combine_ranges(p: PortCheck):
        """同启动、同 ifLastChange 的多次读数取区间交集缩窄范围。
        TimeTicks 以 1cs(10ms) 量化，极暖的补查包（RTT 1~2ms）与首查区间
        边缘可能在亚刻度量级交叉，使交集为空/退化；此时退回最窄读数区间，
        保证合用结果非空且仍显著窄于首查区间。"""
        lo = max(r.range_lo for r in p.readings)
        hi = min(r.range_hi for r in p.readings)
        if lo <= hi:
            p.range_lo, p.range_hi = lo, hi
            return
        tight = min(p.readings, key=lambda r: r.range_hi - r.range_lo)
        p.range_lo = tight.range_lo
        p.range_hi = tight.range_hi

    def classify(port: PortCheck):
        """按合用区间与割接时刻的位置定稿为 before/after/straddle。"""
        if port.range_lo is None or port.range_hi is None:
            return
        t = result.cutover_epoch
        if port.range_hi < t:
            port.status = STATUS_BEFORE
            width_ms = int((port.range_hi - port.range_lo) * 1000)
            port.reason = (
                f"合用 {len(port.readings)} 次同启动、ifLastChange 未变的读数后，"
                f"变化时间范围整体早于割接时刻 {_fmt_epoch(t)}"
                f"（合用区间宽约 {width_ms} ms），判定为【割接前】。"
            )
        elif port.range_lo > t:
            port.status = STATUS_AFTER
            width_ms = int((port.range_hi - port.range_lo) * 1000)
            port.reason = (
                f"合用 {len(port.readings)} 次同启动、ifLastChange 未变的读数后，"
                f"变化时间范围整体晚于割接时刻 {_fmt_epoch(t)}"
                f"（合用区间宽约 {width_ms} ms），判定为【割接后】。"
            )
        else:
            port.status = STATUS_STRADDLE

    def apply_packet(pkt: dict, group: List[int]):
        """把一个成功响应的读数应用到 group 内各口（含重启/再变/缺项检测）。"""
        binds = pkt["binds"]
        boots = binds.get(OID_SNMP_ENGINE_BOOTS)
        uptime = binds.get(OID_SYSUPTIME)
        if boots is None or uptime is None:
            for idx in group:
                p = result.ports[idx]
                p.last_error = "回包缺少 snmpEngineBoots/sysUpTime"
                p.warnings.append("回包缺少 boots/sysUpTime 标量")
            return

        for idx in group:
            p = result.ports[idx]
            lc = binds.get(f"{PREFIX_IFLASTCHANGE}.{idx}")

            # 缺项：本包没有该口的 ifLastChange（可能被代理注入省略）
            if lc is None:
                result.missing_item_count += 1
                p.warnings.append(
                    f"GET seq={pkt['seq']} 回包缺少 ifLastChange.{idx} 项")
                p.last_error = "missing_ifLastChange"
                continue

            # 无变化记录：不判前后（ifLastChange=0）
            if lc == 0:
                if p.status not in TERMINAL_STATUSES:
                    p.status = STATUS_NO_RECORD
                    p.reason = (
                        "ifLastChange=0：该口没有可用于核验的链路变化记录"
                        "（当前状态在网管子系统上次初始化前已进入，或样例未记录变化），"
                        "按规则不判定割接前/后。"
                    )
                continue

            lo, hi = change_interval(pkt["t_send"], pkt["t_recv"], uptime, lc)
            reading = Reading(
                seq=pkt["seq"], t_send=pkt["t_send"], t_recv=pkt["t_recv"],
                boots=int(boots), uptime_cs=int(uptime), lc_cs=int(lc),
                range_lo=lo, range_hi=hi,
                rtt_ms=max(0, int((pkt["t_recv"] - pkt["t_send"]) * 1000)),
            )

            if p.baseline_boots is None:
                # 该事件的首次有效读数：建立基线
                p.baseline_boots = int(boots)
                p.baseline_lc = int(lc)
                p.readings.append(reading)
                p.first_lo, p.first_hi = lo, hi
                p.range_lo, p.range_hi = lo, hi
                classify(p)
                continue

            # 已有基线读数：只有同一次启动且 ifLastChange 没变才可合用
            if int(boots) != p.baseline_boots:
                p.status = STATUS_UNVERIFIABLE
                p.change_detected = {
                    "kind": "reboot",
                    "baseline_boots": p.baseline_boots,
                    "observed_boots": int(boots),
                    "at_seq": pkt["seq"],
                }
                p.reason = (
                    f"补查 GET seq={pkt['seq']} 发现 snmpEngineBoots 由 "
                    f"{p.baseline_boots} 变为 {boots}：样例交换机在核验期间重启，"
                    "原最近链路变化属于上一次启动纪元，读数不能跨启动合用，"
                    "受影响的原事件标记为【无法核实】。"
                )
                continue

            if int(lc) != p.baseline_lc:
                p.status = STATUS_UNVERIFIABLE
                p.change_detected = {
                    "kind": "port_reflap",
                    "if_index": idx,
                    "baseline_lc_cs": p.baseline_lc,
                    "observed_lc_cs": int(lc),
                    "baseline_boots": p.baseline_boots,
                    "baseline_range": (
                        {"lo": p.first_lo, "hi": p.first_hi}
                        if p.first_lo is not None else None),
                    "observed_range": {"lo": lo, "hi": hi},
                    "at_seq": pkt["seq"],
                }
                p.reason = (
                    f"补查 GET seq={pkt['seq']} 发现端口 {idx} 的 ifLastChange "
                    f"由 {p.baseline_lc} 变为 {lc}（同一 boots={boots}）："
                    "该口在补查期间又发生了一次链路变化，割接时看到的“最近一次变化”"
                    "已被新事件取代且无法与原读数合用，受影响的原事件标记为【无法核实】。"
                )
                continue

            # 同启动、同 ifLastChange：取所有区间交集缩窄范围
            p.readings.append(reading)
            combine_ranges(p)
            classify(p)

    def fetch_group(group: List[int]):
        """发送一个包含 group 全部端口的 GET；tooBig/传输失败时多口降级为单口。"""
        if not group:
            return
        for idx in group:
            result.ports[idx].packets += 1
        oids = packet_oids(group)
        try:
            pkt = send_one(oids)
        except CutoverPacketError as exc:
            if len(group) > 1:
                # 批次报文失败：拆成单口继续，保证“装得下单口就继续查”，
                # 且各口成败互不影响。
                result.fallback_groups += 1
                for idx in group:
                    fetch_group([idx])
            else:
                p = result.ports[group[0]]
                p.last_error = f"{exc.kind}: {exc.reason}"
                p.warnings.append(f"GET 失败：{exc.reason}")
            return

        if pkt["error_status"] == SNMP_ERROR_TOO_BIG:
            result.toobig_count += 1
            if len(group) > 1:
                result.fallback_groups += 1
                for idx in group:
                    fetch_group([idx])
            else:
                p = result.ports[group[0]]
                p.status = STATUS_QUERY_FAILED
                p.last_error = "toobig_single"
                p.reason = (
                    "单口 GET（snmpEngineBoots+sysUpTime+该口 ifLastChange）"
                    "仍收到 tooBig：样例回包大小上限过低，连一个端口的绑定都装不下，"
                    "该口无法完成核验；其它端口结果不受影响。"
                )
            return

        if pkt["error_status"] != 0:
            if len(group) > 1:
                result.fallback_groups += 1
                for idx in group:
                    fetch_group([idx])
            else:
                p = result.ports[group[0]]
                p.status = STATUS_QUERY_FAILED
                p.last_error = f"snmp_error_{pkt['error_status']}"
                p.reason = (
                    f"单口 GET 返回 SNMP 错误码 {pkt['error_status']}"
                    "（如 noSuchName：该 ifIndex 不在当前端口表中），该口无法核验。"
                )
            return

        apply_packet(pkt, group)

    def unresolved_group() -> List[int]:
        return [
            i for i, p in result.ports.items()
            if p.status in (STATUS_PENDING, STATUS_STRADDLE)
        ]

    # 0) 首查：所有勾选口尽量打包在同一个 GET 里
    fetch_group(list(indices))

    # 1) 补查循环：只查仍跨 T / 尚未取到读数的口；受最长等待约束
    rounds = 0
    while True:
        group = unresolved_group()
        if not group:
            break
        if rounds >= MAX_SUPPLEMENT_ROUNDS:
            break
        if time.monotonic() >= deadline_mono:
            result.deadline_exceeded = True
            break
        rounds += 1
        result.supplement_rounds = rounds
        fetch_group(group)
        if not unresolved_group():
            break
        time.sleep(POLL_INTERVAL)

    # 2) 定稿：仍跨 T -> 无法判定（说明原因）；仍无读数 -> 查询失败
    for p in result.ports.values():
        if p.status == STATUS_STRADDLE:
            p.status = STATUS_UNDETERMINED
            waited = max(0.0, time.monotonic() - started_mono)
            narrowing = ""
            if p.first_lo is not None and p.range_lo is not None:
                first_w = p.first_hi - p.first_lo
                final_w = p.range_hi - p.range_lo
                narrowing = (
                    f"首查区间宽约 {int(first_w * 1000)} ms，"
                    f"经 {len(p.readings)} 次同事件读数合用后宽约 {int(final_w * 1000)} ms；"
                )
            deadline_txt = (
                f"已达到最长等待时间 {max_wait_seconds:g}s"
                if result.deadline_exceeded or waited >= max_wait_seconds
                else f"已等待 {waited:.1f}s"
            )
            p.reason = (
                f"割接时刻 {_fmt_epoch(result.cutover_epoch)} 落在变化时间范围内，"
                f"{narrowing}经过 {rounds} 轮补查仍无法把整个范围挪到割接时刻一侧"
                f"（合用范围 [{_fmt_epoch(p.range_lo)}, {_fmt_epoch(p.range_hi)}] "
                f"仍包含 T={_fmt_epoch(result.cutover_epoch)}）；{deadline_txt}，"
                "按规则判为【无法判定】，请稍后重试或调大最长等待时间/缩小查询间隔。"
            )
        elif p.status == STATUS_PENDING:
            p.status = STATUS_QUERY_FAILED
            detail = p.last_error or "回包缺项或无有效读数"
            p.reason = (
                f"该口未能取得可用于判定的 ifLastChange 读数（{detail}），"
                "按规则记为【查询失败】；同批次其它端口的结论不受影响。"
            )

    result.elapsed_ms = int((time.monotonic() - started_mono) * 1000)
    return result


def _fmt_epoch(epoch: Optional[float]) -> str:
    if epoch is None:
        return "—"
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(epoch)) + \
        f".{int((epoch - int(epoch)) * 1000):03d}"
