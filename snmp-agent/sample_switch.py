#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
样例接入交换机 —— 最小 SNMPv2c 代理（纯 Python 标准库实现）

为什么不用 PySNMP 的 agent：
  本项目需要确定性地注入三类故障（tooBig 回包上限、翻页中途重启换表、
  超时丢包），手写 BER/SNMP 编解码可以精确控制每一个回包的大小与重启
  时机；管理端（FastAPI 侧）仍然严格使用 PySNMP 发 GETBULK。

实现的 MIB 对象：
  1.3.6.1.6.3.10.2.1.6.0   snmpEngineBoots        INTEGER
  1.3.6.1.2.1.1.1.0        sysDescr               OCTET STRING
  1.3.6.1.2.1.2.2.1.1.<i>  ifIndex               INTEGER
  1.3.6.1.2.1.2.2.1.8.<i>  ifOperStatus          INTEGER (1 up / 2 down / ...)
  1.3.6.1.2.1.31.1.1.1.1.<i> ifName              OCTET STRING

控制面（HTTP，默认 9090）：
  GET  /healthz
  GET  /control/state
  GET  /control/events
  POST /control/config        {"max_response_bytes": 120}
  POST /control/arm-restart    {"on_bulk": 2}   # 第 N 个 GETBULK 到达时重启换表
  POST /control/fault         {"mode": "blackhole", "seconds": 6}
  POST /control/reset         # 恢复出厂样例表、boots=1、清除故障与武装

环境变量：
  SNMP_PORT                 UDP 监听端口（默认 161）
  CONTROL_PORT              HTTP 控制端口（默认 9090）
  AGENT_MAX_RESPONSE_BYTES  初始回包大小上限（默认 1400）
"""

import json
import os
import socket
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# ---------------------------------------------------------------------------
# SNMP OID 常量（元组形式，便于按数值做字典序比较）
# ---------------------------------------------------------------------------
OID_BOOTS = (1, 3, 6, 1, 6, 3, 10, 2, 1, 6, 0)
OID_SYSDESCR = (1, 3, 6, 1, 2, 1, 1, 1, 0)
PREFIX_IFINDEX = (1, 3, 6, 1, 2, 1, 2, 2, 1, 1)
PREFIX_IFOPER = (1, 3, 6, 1, 2, 1, 2, 2, 1, 8)
PREFIX_IFNAME = (1, 3, 6, 1, 2, 1, 31, 1, 1, 1, 1)

SNMP_VERSION_V2C = 1
PDU_GET = 0xA0
PDU_GETNEXT = 0xA1
PDU_GETRESPONSE = 0xA2
PDU_GETBULK = 0xA5

ERR_TOO_BIG = 1
ERR_NO_SUCH_NAME = 2


# ---------------------------------------------------------------------------
# 最小 BER 编解码
# ---------------------------------------------------------------------------
def ber_tlv(tag: int, content: bytes) -> bytes:
    """把 (tag, content) 编码成 BER TLV。"""
    n = len(content)
    if n < 0x80:
        len_bytes = bytes((n,))
    elif n <= 0xFF:
        len_bytes = bytes((0x81, n))
    elif n <= 0xFFFF:
        len_bytes = bytes((0x82, n >> 8, n & 0xFF))
    else:
        len_bytes = bytes((0x83, (n >> 16) & 0xFF, (n >> 8) & 0xFF, n & 0xFF))
    return bytes((tag,)) + len_bytes + content


class BerReader:
    def __init__(self, data: bytes):
        self.data = data
        self.pos = 0

    def read_tlv(self):
        if self.pos >= len(self.data):
            raise ValueError("BER: unexpected end of data")
        tag = self.data[self.pos]
        self.pos += 1
        first = self.data[self.pos]
        self.pos += 1
        if first < 0x80:
            length = first
        else:
            num = first & 0x7F
            length = int.from_bytes(self.data[self.pos:self.pos + num], "big")
            self.pos += num
        content = self.data[self.pos:self.pos + length]
        self.pos += length
        return tag, content


def encode_oid(arcs) -> bytes:
    arcs = tuple(arcs)
    out = [40 * arcs[0] + arcs[1]]
    for arc in arcs[2:]:
        arc = int(arc)
        if arc == 0:
            out.append(0)
            continue
        chunks = [arc & 0x7F]
        arc >>= 7
        while arc:
            chunks.append(0x80 | (arc & 0x7F))
            arc >>= 7
        out.extend(reversed(chunks))
    return ber_tlv(0x06, bytes(out))


def decode_oid(content: bytes):
    arcs = [content[0] // 40, content[0] % 40]
    value = 0
    for byte in content[1:]:
        value = (value << 7) | (byte & 0x7F)
        if not (byte & 0x80):
            arcs.append(value)
            value = 0
    return tuple(arcs)


def oid_to_str(arcs) -> str:
    return ".".join(str(a) for a in arcs)


def enc_integer(value: int) -> bytes:
    value = int(value)
    if value == 0:
        body = b"\x00"
    else:
        body = value.to_bytes((value.bit_length() + 8) // 8, "big", signed=True)
    return ber_tlv(0x02, body)


def enc_octet_string(text: str) -> bytes:
    return ber_tlv(0x04, text.encode("utf-8"))


def enc_null() -> bytes:
    return b"\x05\x00"


def parse_snmp_message(packet: bytes) -> dict:
    """解析一个 SNMPv2c 报文，返回 version/community/pdu_tag/reqid/errstat/erridx/variables。"""
    outer = BerReader(packet)
    tag, msg_content = outer.read_tlv()
    if tag != 0x30:
        raise ValueError("not an SNMP message (outer SEQUENCE expected)")
    r = BerReader(msg_content)

    ver_tag, ver_content = r.read_tlv()
    version = int.from_bytes(ver_content, "big")
    comm_tag, comm_content = r.read_tlv()
    community = comm_content.decode("utf-8", "replace")

    pdu_tag, pdu_content = r.read_tlv()
    p = BerReader(pdu_content)
    _, reqid_b = p.read_tlv()
    reqid = int.from_bytes(reqid_b, "big", signed=True)
    _, errstat_b = p.read_tlv()
    errstat = int.from_bytes(errstat_b, "big")
    _, erridx_b = p.read_tlv()
    erridx = int.from_bytes(erridx_b, "big")
    vb_tag, vb_content = p.read_tlv()
    if vb_tag != 0x30:
        raise ValueError("variable-bindings SEQUENCE expected")

    variables = []
    vr = BerReader(vb_content)
    while vr.pos < len(vb_content):
        _, vb_content_inner = vr.read_tlv()  # VarBind ::= SEQUENCE
        vb = BerReader(vb_content_inner)
        oid_tag, oid_content = vb.read_tlv()
        if oid_tag != 0x06:
            raise ValueError("VarBind OID expected")
        oid = decode_oid(oid_content)
        val_tag, val_content = vb.read_tlv()
        variables.append({"oid": oid, "value_tag": val_tag, "value_content": val_content})

    return {
        "version": version,
        "community": community,
        "pdu_tag": pdu_tag,
        "request_id": reqid,
        "error_status": errstat,
        "error_index": erridx,
        "variables": variables,
    }


def build_snmp_response(community: str, request_id: int, error_status: int,
                        error_index: int, varbinds) -> bytes:
    """
    构造 SNMPv2c GetResponse 报文。
    varbinds: [(oid_arcs, value_tlv_bytes), ...]，value_tlv 为完整 TLV。
    """
    vb_content = b""
    for oid_arcs, value_tlv in varbinds:
        vb_content += ber_tlv(0x30, encode_oid(oid_arcs) + value_tlv)
    vbs_tlv = ber_tlv(0x30, vb_content)
    pdu_content = (
        enc_integer(request_id)
        + enc_integer(error_status)
        + enc_integer(error_index)
        + vbs_tlv
    )
    pdu_tlv = ber_tlv(PDU_GETRESPONSE, pdu_content)
    message_content = enc_integer(SNMP_VERSION_V2C) + enc_octet_string(community) + pdu_tlv
    return ber_tlv(0x30, message_content)


# ---------------------------------------------------------------------------
# 样例交换机状态 + 故障注入
# ---------------------------------------------------------------------------
def make_baseline_table() -> dict:
    """
    基线表（boots=1）：
      ifIndex 1..23 完整（7、12 为 down，其余 up）
      ifIndex 24 有 ifName、故意缺 ifOperStatus  -> 盘点状态列应显示“未知”
      ifIndex 25 有 ifOperStatus、故意缺 ifName  -> 盘点名称列应显示“未知”
    """
    table = {}
    for i in range(1, 24):
        table[i] = {
            "name": f"GigabitEthernet0/{i}",
            "oper": 2 if i in (7, 12) else 1,
        }
    table[24] = {"name": "GigabitEthernet0/24", "oper": None}
    table[25] = {"name": None, "oper": 1}
    return table


def make_restart_table() -> dict:
    """重启换表后的新表（boots=2，generation=1）：端口布局完全不同。"""
    table = {}
    for i in range(1, 17):
        table[i] = {
            "name": f"TenGigabitEthernet1/0/{i}",
            "oper": 2 if i == 9 else 1,
        }
    return table


class SwitchState:
    def __init__(self):
        self.lock = threading.RLock()
        self.boot_time = time.time()
        self.boots = 1
        self.generation = 0
        self.table = make_baseline_table()
        self.max_response_bytes = int(
            os.environ.get("AGENT_MAX_RESPONSE_BYTES", "1400")
        )
        # 重启武装：收到第 trigger_on_bulk 个 GETBULK 时执行重启换表
        self.restart_armed = False
        self.trigger_on_bulk = 2
        self.bulks_since_arm = 0
        self.restart_count = 0
        # 超时注入：drop_until 之前丢弃所有 SNMP 报文（模拟无响应）
        self.drop_until = 0.0
        self.blackhole_seconds = 0
        # 计数
        self.snmp_requests_total = 0
        self.bulk_requests_total = 0
        self.get_requests_total = 0
        self.toobig_sent_total = 0
        self.dropped_total = 0
        self.events = deque(maxlen=40)

    def log(self, message: str):
        line = f"{time.strftime('%H:%M:%S')} {message}"
        print(f"[agent] {line}", flush=True)
        self.events.append({"ts": round(time.time(), 3), "message": message})

    def snapshot(self) -> dict:
        with self.lock:
            now = time.time()
            return {
                "boots": self.boots,
                "generation": self.generation,
                "table_ports": len(self.table),
                "max_response_bytes": self.max_response_bytes,
                "restart_armed": self.restart_armed,
                "trigger_on_bulk": self.trigger_on_bulk,
                "bulks_since_arm": self.bulks_since_arm,
                "restart_count": self.restart_count,
                "snmp_requests_total": self.snmp_requests_total,
                "bulk_requests_total": self.bulk_requests_total,
                "get_requests_total": self.get_requests_total,
                "toobig_sent_total": self.toobig_sent_total,
                "dropped_total": self.dropped_total,
                "fault_active": now < self.drop_until,
                "fault_remaining_seconds": max(0.0, round(self.drop_until - now, 2)),
                "uptime_seconds": round(now - self.boot_time, 1),
                "recent_events": list(self.events)[-12:],
            }

    def reset(self):
        with self.lock:
            self.boots = 1
            self.generation = 0
            self.table = make_baseline_table()
            self.max_response_bytes = int(
                os.environ.get("AGENT_MAX_RESPONSE_BYTES", "1400")
            )
            self.restart_armed = False
            self.trigger_on_bulk = 2
            self.bulks_since_arm = 0
            self.restart_count = 0
            self.drop_until = 0.0
            self.blackhole_seconds = 0
            self.snmp_requests_total = 0
            self.bulk_requests_total = 0
            self.get_requests_total = 0
            self.toobig_sent_total = 0
            self.dropped_total = 0
            self.events.clear()
            self.log("control: reset -> baseline table, boots=1, cap=%d"
                     % self.max_response_bytes)

    def set_cap(self, cap: int):
        cap = max(32, min(65535, int(cap)))
        with self.lock:
            self.max_response_bytes = cap
            self.log(f"control: max_response_bytes -> {cap}")
        return cap

    def arm_restart(self, on_bulk: int):
        with self.lock:
            self.restart_armed = True
            self.trigger_on_bulk = max(1, int(on_bulk))
            self.bulks_since_arm = 0
            self.log(f"control: arm restart-on-bulk #{self.trigger_on_bulk}")
        return self.snapshot()

    def disarm(self):
        with self.lock:
            was_armed = self.restart_armed
            self.restart_armed = False
            self.bulks_since_arm = 0
            if was_armed:
                self.log("control: restart arm cleared (round cleanup)")
        return self.snapshot()

    def set_blackhole(self, seconds: float):
        seconds = max(0.0, min(60.0, float(seconds)))
        with self.lock:
            self.blackhole_seconds = seconds
            self.drop_until = time.time() + seconds if seconds > 0 else 0.0
            self.log(f"control: blackhole for {seconds}s"
                     if seconds > 0 else "control: blackhole cleared")
        return self.snapshot()

    def maybe_restart_on_bulk(self) -> bool:
        """GETBULK 到达时调用；命中触发点则执行重启换表。返回是否发生重启。"""
        with self.lock:
            if not self.restart_armed:
                return False
            self.bulks_since_arm += 1
            if self.bulks_since_arm < self.trigger_on_bulk:
                return False
            self.restart_armed = False
            old_boots = self.boots
            self.boots += 1
            self.generation += 1
            self.table = make_restart_table()
            self.restart_count += 1
            self.log(
                f"*** SIMULATED RESTART + TABLE SWAP: boots {old_boots} -> {self.boots}, "
                f"generation={self.generation}, new table has {len(self.table)} ports"
            )
            return True


STATE = SwitchState()


# ---------------------------------------------------------------------------
# MIB 视图：把当前表展开成有序的 (oid, value_tlv) 列表
# ---------------------------------------------------------------------------
def build_mib_view() -> list:
    """返回按 OID 数值字典序排序的全部可读实例 [(oid_arcs, value_tlv), ...]。"""
    with STATE.lock:
        view = [
            (OID_BOOTS, enc_integer(STATE.boots)),
            (OID_SYSDESCR, enc_octet_string(
                f"GSB sample access switch; gen={STATE.generation}; boots={STATE.boots}"
            )),
        ]
        for idx, row in STATE.table.items():
            view.append((PREFIX_IFINDEX + (idx,), enc_integer(idx)))
            if row.get("name") is not None:
                view.append((PREFIX_IFNAME + (idx,), enc_octet_string(row["name"])))
            if row.get("oper") is not None:
                view.append((PREFIX_IFOPER + (idx,), enc_integer(row["oper"])))
    view.sort(key=lambda item: item[0])
    return view


def find_exact(oid_arcs, view):
    for oid, value_tlv in view:
        if oid == oid_arcs:
            return value_tlv
    return None


# ---------------------------------------------------------------------------
# SNMP 请求处理
# ---------------------------------------------------------------------------
def handle_snmp_packet(packet: bytes, addr, sock: socket.socket):
    try:
        # 超时注入：直接丢弃
        if time.time() < STATE.drop_until:
            with STATE.lock:
                STATE.dropped_total += 1
            STATE.log(f"drop SNMP packet from {addr} (blackhole active)")
            return

        msg = parse_snmp_message(packet)
        if msg["version"] != SNMP_VERSION_V2C:
            STATE.log(f"ignore unsupported SNMP version {msg['version']} from {addr}")
            return
        if msg["community"] != "public":
            # 样例交换机只接受 public；仍按 v2c 处理会让管理端看到错误，
            # 这里选择静默丢弃非 public 报文（与真实设备一致的常见行为）。
            STATE.log(f"ignore bad community {msg['community']!r} from {addr}")
            return

        with STATE.lock:
            STATE.snmp_requests_total += 1

        if msg["pdu_tag"] == PDU_GET:
            response = handle_get(msg)
        elif msg["pdu_tag"] == PDU_GETBULK:
            response = handle_get_bulk(msg)
        elif msg["pdu_tag"] == PDU_GETNEXT:
            response = handle_get_next(msg)
        else:
            STATE.log(f"ignore unsupported PDU tag 0x{msg['pdu_tag']:02x}")
            return

        if response is not None:
            sock.sendto(response, addr)
    except Exception as exc:  # 代理自身不能因单个报文崩溃
        STATE.log(f"handler error for {addr}: {type(exc).__name__}: {exc}")


def too_big_response(msg: dict) -> bytes:
    with STATE.lock:
        STATE.toobig_sent_total += 1
    return build_snmp_response(
        "public", msg["request_id"], ERR_TOO_BIG, 0, []
    )


def enforce_size(msg: dict, response: bytes) -> bytes:
    """超过可调回包上限时，改回 tooBig（空 varbind）。"""
    cap = STATE.max_response_bytes
    if len(response) > cap:
        STATE.log(
            f"response {len(response)} bytes > cap {cap}; reply tooBig "
            f"(reqid={msg['request_id']})"
        )
        return too_big_response(msg)
    return response


def handle_get(msg: dict) -> bytes:
    with STATE.lock:
        STATE.get_requests_total += 1
    view = build_mib_view()
    varbinds = []
    error_index = 0
    for pos, var in enumerate(msg["variables"], start=1):
        value_tlv = find_exact(var["oid"], view)
        if value_tlv is None:
            error_index = pos
            return build_snmp_response(
                "public", msg["request_id"], ERR_NO_SUCH_NAME, error_index, []
            )
        varbinds.append((var["oid"], value_tlv))
    response = build_snmp_response(
        "public", msg["request_id"], 0, 0, varbinds
    )
    return enforce_size(msg, response)


def handle_get_next(msg: dict) -> bytes:
    view = build_mib_view()
    oids = [item[0] for item in view]
    varbinds = []
    for var in msg["variables"]:
        base = var["oid"]
        greater = [o for o in oids if o > base]
        if not greater:
            # 视图末尾：返回原 OID + endOfMibView（这里用 noSuch 风格空值不合适，
            # 简单起见返回 tooBig 之外的空响应由管理端按越界处理）
            varbinds.append((base, enc_null()))
            continue
        oid = greater[0]
        value = dict(view)[oid]
        varbinds.append((oid, value))
    response = build_snmp_response("public", msg["request_id"], 0, 0, varbinds)
    return enforce_size(msg, response)


def handle_get_bulk(msg: dict) -> bytes:
    # 翻页重启注入点：必须在构造回包之前换表，使本页就来自新表
    restarted = STATE.maybe_restart_on_bulk()

    with STATE.lock:
        STATE.bulk_requests_total += 1

    # GETBULK 的 non-repeaters / max-repetitions 位于 PDU 头部之后？
    # 注意：本解析器把 PDU 内容的前三个 INTEGER 当作 reqid/errstat/erridx，
    # 而 GETBULK PDU 复用同一布局：reqid, non-repeaters, max-repetitions。
    # 我们在 parse 阶段读出的 error_status/error_index 对 GETBULK 即
    # non_repeaters / max_repetitions。
    non_repeaters = msg["error_status"]
    max_reps = max(0, msg["error_index"])
    if max_reps == 0:
        max_reps = 1  # 防御：管理端最小也会给 1

    view = build_mib_view()
    oids = [item[0] for item in view]
    value_by_oid = dict(view)

    varbinds = []
    request_vars = msg["variables"]
    for var_pos, var in enumerate(request_vars):
        base = var["oid"]
        greater = [o for o in oids if o > base]
        if var_pos < non_repeaters:
            # non-repeater：只取一个后继
            picked = greater[:1]
        else:
            picked = greater[:max_reps]
        for oid in picked:
            varbinds.append((oid, value_by_oid[oid]))

    base_desc = oid_to_str(request_vars[0]["oid"]) if request_vars else "-"
    STATE.log(
        f"GETBULK base={base_desc} nonrep={non_repeaters} maxrep={max_reps} "
        f"-> {len(varbinds)} vbs" + (" [RESTARTED]" if restarted else "")
    )

    response = build_snmp_response(
        "public", msg["request_id"], 0, 0, varbinds
    )
    return enforce_size(msg, response)


def snmp_serve(snmp_port: int):
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("0.0.0.0", snmp_port))
    STATE.log(f"SNMPv2c agent listening on udp/0.0.0.0:{snmp_port} "
              f"(cap={STATE.max_response_bytes} bytes)")
    while True:
        try:
            packet, addr = sock.recvfrom(65535)
        except OSError as exc:
            STATE.log(f"recvfrom error: {exc}")
            continue
        threading.Thread(
            target=handle_snmp_packet,
            args=(packet, addr, sock),
            daemon=True,
        ).start()


# ---------------------------------------------------------------------------
# HTTP 控制面
# ---------------------------------------------------------------------------
class ControlHandler(BaseHTTPRequestHandler):
    server_version = "SampleSwitchControl/1.0"

    def log_message(self, fmt, *args):
        STATE.log(f"control http: {self.address_string()} {fmt % args}")

    def _send_json(self, status: int, payload: dict):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length", 0) or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/healthz":
            self._send_json(200, {"ok": True, "service": "sample-switch"})
        elif path == "/control/state":
            self._send_json(200, STATE.snapshot())
        elif path == "/control/events":
            self._send_json(200, {"events": list(STATE.events)})
        else:
            self._send_json(404, {"ok": False, "error": "not found", "path": path})

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        data = self._read_json()
        if path == "/control/config":
            cap = data.get("max_response_bytes")
            if cap is None:
                self._send_json(400, {"ok": False, "error": "missing max_response_bytes"})
                return
            cap = STATE.set_cap(int(cap))
            self._send_json(200, {"ok": True, "max_response_bytes": cap,
                                  "state": STATE.snapshot()})
        elif path == "/control/arm-restart":
            on_bulk = int(data.get("on_bulk", 2))
            snap = STATE.arm_restart(on_bulk)
            self._send_json(200, {"ok": True, "armed": True, "state": snap})
        elif path == "/control/disarm":
            snap = STATE.disarm()
            self._send_json(200, {"ok": True, "state": snap})
        elif path == "/control/fault":
            mode = str(data.get("mode", "none"))
            if mode == "blackhole":
                seconds = float(data.get("seconds", 5))
                snap = STATE.set_blackhole(seconds)
            else:
                snap = STATE.set_blackhole(0)
            self._send_json(200, {"ok": True, "mode": mode, "state": snap})
        elif path == "/control/reset":
            STATE.reset()
            self._send_json(200, {"ok": True, "state": STATE.snapshot()})
        else:
            self._send_json(404, {"ok": False, "error": "not found", "path": path})

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()


def main():
    snmp_port = int(os.environ.get("SNMP_PORT", "161"))
    control_port = int(os.environ.get("CONTROL_PORT", "9090"))

    httpd = ThreadingHTTPServer(("0.0.0.0", control_port), ControlHandler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    STATE.log(f"control HTTP listening on tcp/0.0.0.0:{control_port}")

    snmp_serve(snmp_port)


if __name__ == "__main__":
    main()
