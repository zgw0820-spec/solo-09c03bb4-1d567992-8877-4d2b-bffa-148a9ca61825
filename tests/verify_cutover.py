#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
割接时刻核验 E2E 核验脚本（仅用 Python 标准库，经 FastAPI HTTP 驱动整条链路）。

覆盖规则（对应需求逐条）：
  S0 页面产物包含割接核验入口；先跑一次基线盘点生成端口快照（供端口名展示）。
  S1 正常核验：多口同包 GET，首查即判——前组 1/2/3=割接前、后组 13/14/15=割接后、
     ifIndex 25 ifLastChange=0=无变化记录不判前后；区间与代理时间线交叉核对；GET 计数对账。
  S2 补查缩窄成功：首查注入 800ms 延迟使 T 落在首查区间，第二次快查同 boots 同 lc，
     取交集把 ~800ms 区间缩到毫秒级并判【割接后】；GET=2 与代理计数一致。
  S3 【必测】补查时单口再变：第 2 个 GET 让端口 13 的 ifLastChange 刷新，
     该口原事件标【无法核实】；同批 1/2/3 已核实的割接前结论不受影响。
  S3b 补查时重启：第 2 个 GET 触发 boots 1→2 换表，目标口标【无法核实(重启)】，其它口保留。
  S4 最长等待耗尽：首查延迟已超过 max_wait，0 轮补查后判【无法判定】并给出原因。
  S5 回包限长：cap=120 时 6 口批次收到 tooBig，自动降级 6 个单口 GET 全部成功；
     GET=7（1 批次 + 6 单口）与代理 get_requests_total 对账。
  S6 缺项：批次中端口 2 的 ifLastChange 被省略，其它口照常判定；端口 2 补查重试成功，
     missing_item_count=1、GET=2。
  S7 超时隔离与恢复：黑hole 下单口超时记 query_failed（不影响流程），复位后同口立即核验成功。
  S8 入参校验：空 indices→422；非法割接时刻→400。

用法：
  python3 tests/verify_cutover.py [--base-url http://127.0.0.1:8000] [--first-delay 800]
退出码 0 表示全部断言通过。本地直跑用 scripts/run_local.sh（SNMP_TIMEOUT=1.5）；
Docker Compose 验收用 --base-url http://localhost:8080（容器内 SNMP_TIMEOUT=2.0）。
"""

import argparse
import json
import sys
import time
import urllib.error
import urllib.request

PASS = 0
FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [PASS] {name} {detail if detail else ''}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name} {detail if detail else ''}")


def http(base, method, path, body=None, timeout=60):
    url = base.rstrip("/") + path
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            try:
                return resp.status, json.loads(raw)
            except json.JSONDecodeError:
                return resp.status, {"raw": raw}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            return exc.code, json.loads(raw)
        except Exception:
            return exc.code, {"raw": raw}
    except Exception as exc:
        raise RuntimeError(f"HTTP {method} {path} failed: {type(exc).__name__}: {exc}")


def wait_health(base, seconds=30):
    deadline = time.time() + seconds
    last = None
    while time.time() < deadline:
        try:
            code, data = http(base, "GET", "/api/health", timeout=3)
            if code == 200 and data.get("ok"):
                return True
        except Exception as exc:
            last = exc
        time.sleep(0.5)
    print(f"  [FATAL] web 健康检查未通过: {last}")
    return False


def agent_state(base):
    code, data = http(base, "GET", "/api/agent/state", timeout=10)
    assert code == 200 and data.get("ok"), f"agent state proxy failed: {code} {data}"
    return data["state"]


def reset_agent(base):
    code, data = http(base, "POST", "/api/agent/reset", {}, timeout=10)
    assert code == 200 and data.get("ok"), f"reset failed: {code} {data}"
    time.sleep(0.25)


def run_cutover(base, payload, timeout=60):
    return http(base, "POST", "/api/cutover/run", payload, timeout=timeout)


def port_map(res):
    return {p["if_index"]: p for p in res["ports"]}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--first-delay", type=int, default=800,
                        help="补查类场景使用的首查延迟 ms（本地 SNMP_TIMEOUT=1.5 下建议 ≤1000）")
    args = parser.parse_args()
    base = args.base_url
    D = args.first_delay

    print("=" * 80)
    print(f"割接时刻核验 E2E  链路={base}  首查延迟={D}ms")
    print("=" * 80)

    if not wait_health(base):
        return 2

    # ------------------------------------------------------------------
    # S0：页面产物 + 基线盘点（生成快照与端口名）
    # ------------------------------------------------------------------
    print("\n[S0] 页面入口与基线盘点")
    code, html_doc = http(base, "GET", "/", timeout=10)
    # http() 对非 JSON 会返回 {"raw": ...}
    page = html_doc.get("raw", "") if isinstance(html_doc, dict) else ""
    check("S0a 首页 HTTP 200 且含割接核验入口", code == 200 and
          'id="cutRunBtn"' in page and "割接时刻核验" in page and 'id="cutTbody"' in page,
          f"code={code} bytes={len(page)}")

    reset_agent(base)
    code, resp = http(base, "POST", "/api/inventory/run", {"cap_bytes": 1400}, timeout=60)
    check("S0b 基线盘点成功（新 OID 不影响 GETBULK 翻页）",
          code == 200 and resp.get("ok") is True,
          f"code={code} reason={resp.get('run', {}).get('reason')}")
    inv = resp.get("inventory") or {}
    check("S0c 基线快照仍为 25 个 ifIndex", inv.get("total_indices") == 25,
          f"total={inv.get('total_indices')}")

    # ------------------------------------------------------------------
    # S1：正常核验——首查即判前/后/无记录
    # ------------------------------------------------------------------
    print("\n[S1] 正常核验：[1,2,3] 割接前 / [13,14,15] 割接后 / 25 无记录")
    reset_agent(base)
    ag = agent_state(base)
    tl = ag["cutover"]
    T = tl["suggested_cutover_epoch"]
    check("S1a 样例时间线建议割接时刻位于前组(-60s 起)与后组(-30s 止)之间",
          tl["ports"]["1"]["last_change_epoch"] < T < tl["ports"]["13"]["last_change_epoch"],
          f"T={T:.3f} ce1={tl['ports']['1']['last_change_epoch']:.3f} ce13={tl['ports']['13']['last_change_epoch']:.3f}")

    t0 = time.time()
    code, resp = run_cutover(base, {
        "indices": [1, 2, 3, 13, 14, 15, 25],
        "cutover_at": T, "max_wait_seconds": 5,
    })
    dt = time.time() - t0
    check("S1b HTTP 200 且核验流程 ok", code == 200 and resp.get("ok") is True, f"code={code}")
    res = (resp.get("run") or {}).get("result") or {}
    pm = port_map(res)
    check("S1c 本次 GET 次数=1（7 口同包）且无补查轮次",
          res.get("get_count") == 1 and res.get("supplement_rounds") == 0,
          f"get={res.get('get_count')} rounds={res.get('supplement_rounds')} elapsed={res.get('elapsed_ms')}ms wall={dt:.2f}s")
    check("S1d 结论计数 before=3 after=3 no_record=1 其余=0",
          res.get("counts", {}).get("before") == 3 and
          res.get("counts", {}).get("after") == 3 and
          res.get("counts", {}).get("no_record") == 1 and
          res.get("counts", {}).get("unverifiable") == 0 and
          res.get("counts", {}).get("undetermined") == 0 and
          res.get("counts", {}).get("query_failed") == 0,
          f"counts={res.get('counts')}")

    for i in (1, 2, 3):
        p = pm.get(i, {})
        ce = tl["ports"][str(i)]["last_change_epoch"]
        width_ms = (p.get("range_hi") or 0) - (p.get("range_lo") or 0)
        check(f"S1e 端口 {i} 判割接前且整个范围在 T 之前",
              p.get("status") == "before" and p.get("range_hi") is not None and
              p["range_hi"] < T and p["reading_count"] == 1 and width_ms < 1.5,
              f"status={p.get('status')} hi-T={((p.get('range_hi') or 0) - T):.3f}s width={width_ms*1000:.0f}ms")
        check(f"S1f 端口 {i} 推算范围包住样例设计变化时刻且 lc 与代理一致",
              p.get("range_lo") is not None and p["range_lo"] <= ce + 0.05 and
              p["range_hi"] >= ce - 0.05 and
              p["readings"][0]["lc_cs"] == tl["ports"][str(i)]["last_change_cs"] and
              p["readings"][0]["boots"] == 1,
              f"ce={ce:.3f} range=[{p.get('range_lo'):.3f},{p.get('range_hi'):.3f}] lc={p.get('baseline_lc_cs')}")
    for i in (13, 14, 15):
        p = pm.get(i, {})
        ce = tl["ports"][str(i)]["last_change_epoch"]
        width_ms = (p.get("range_hi") or 0) - (p.get("range_lo") or 0)
        check(f"S1g 端口 {i} 判割接后且整个范围在 T 之后",
              p.get("status") == "after" and p.get("range_lo") is not None and
              p["range_lo"] > T and p["reading_count"] == 1 and width_ms < 1.5,
              f"status={p.get('status')} lo-T={((p.get('range_lo') or 0) - T):.3f}s width={width_ms*1000:.0f}ms")
        check(f"S1h 端口 {i} 推算范围包住设计变化时刻",
              p["range_lo"] <= ce + 0.05 and p["range_hi"] >= ce - 0.05,
              f"ce={ce:.3f} range=[{p['range_lo']:.3f},{p['range_hi']:.3f}]")
    p25 = pm.get(25, {})
    check("S1i 端口 25 ifLastChange=0 -> 无变化记录、不判前后、无时间范围",
          p25.get("status") == "no_record" and p25.get("range_lo") is None and
          "ifLastChange=0" in (p25.get("reason") or ""),
          f"status={p25.get('status')} reason={p25.get('reason','')[:80]}")
    check("S1j 端口名来自盘点快照（13=GigabitEthernet0/13）",
          pm.get(13, {}).get("if_name") == "GigabitEthernet0/13",
          f"name={pm.get(13, {}).get('if_name')}")
    ag2 = agent_state(base)
    check("S1k 客户端 GET 数与代理 get_requests_total 对账（=1）",
          ag2.get("get_requests_total") == 1,
          f"web_get={res.get('get_count')} agent_gets={ag2.get('get_requests_total')}")
    print(f"  -- S1 耗时 {dt:.2f}s；端口13 范围相对 T: "
          f"[{pm[13]['range_lo']-T:+.3f}, {pm[13]['range_hi']-T:+.3f}]s")

    # ------------------------------------------------------------------
    # S2：补查缩窄成功（首查延迟跨 T，二次快查合用 -> 割接后）
    # ------------------------------------------------------------------
    print(f"\n[S2] 补查缩窄：端口13，首查延迟 {D}ms，T=ce-D/2（落在首查区间）")
    reset_agent(base)
    ag = agent_state(base)
    ce13 = ag["cutover"]["ports"]["13"]["last_change_epoch"]
    T2 = ce13 - D / 1000.0 / 2.0
    code, resp = run_cutover(base, {
        "indices": [13], "cutover_at": T2,
        "max_wait_seconds": 6, "first_delay_ms": D,
    })
    check("S2a HTTP 200 ok", code == 200 and resp.get("ok") is True, f"code={code}")
    res = resp["run"]["result"]
    p = port_map(res)[13]
    fr = p.get("first_range") or {}
    check("S2b 发出 2 个 GET、1 轮补查、端口读数 2 次",
          res.get("get_count") == 2 and res.get("supplement_rounds") == 1 and
          p.get("reading_count") == 2 and p.get("packet_count") == 2,
          f"get={res.get('get_count')} rounds={res.get('supplement_rounds')} rc={p.get('reading_count')}")
    check("S2c 首查区间确实跨过 T（引擎因此补查）",
          fr.get("lo") is not None and fr["lo"] <= T2 <= fr["hi"],
          f"first=[{fr.get('lo')-T2:+.3f},{fr.get('hi')-T2:+.3f}] relT")
    first_w = fr["hi"] - fr["lo"]
    comb_w = p["range_hi"] - p["range_lo"]
    check("S2d 同启动同 lc 合用取交集后范围大幅缩窄（< 首查 1/4）",
          comb_w < first_w / 4 and comb_w < 0.2,
          f"first_w={first_w*1000:.0f}ms combined_w={comb_w*1000:.1f}ms "
          f"rtts={[r['rtt_ms'] for r in p['readings']]}ms")
    check("S2e 缩窄后整个范围在 T 之后 -> 割接后，且包住真实变化时刻",
          p.get("status") == "after" and p["range_lo"] > T2 and
          p["range_lo"] <= ce13 + 0.05 and p["range_hi"] >= ce13 - 0.05,
          f"status={p.get('status')} combRelT=[{p['range_lo']-T2:+.3f},{p['range_hi']-T2:+.3f}] "
          f"ce-T={ce13-T2:+.3f}")
    check("S2f 两次读数 boots/lc 相同（合用前提）",
          p["readings"][0]["boots"] == p["readings"][1]["boots"] == 1 and
          p["readings"][0]["lc_cs"] == p["readings"][1]["lc_cs"],
          f"boots={[r['boots'] for r in p['readings']]} lc={[r['lc_cs'] for r in p['readings']]}")
    ag2 = agent_state(base)
    check("S2g GET 计数与代理对账（=2）", ag2.get("get_requests_total") == 2,
          f"agent_gets={ag2.get('get_requests_total')}")

    # ------------------------------------------------------------------
    # S3：【必测】补查时单口再次变动 -> 原事件无法核实，其它口保留
    # ------------------------------------------------------------------
    print("\n[S3] 必测：补查时端口13 再次变动（第 2 个 GET 触发）")
    reset_agent(base)
    ag = agent_state(base)
    ce13 = ag["cutover"]["ports"]["13"]["last_change_epoch"]
    old_lc13 = ag["cutover"]["ports"]["13"]["last_change_cs"]
    T3 = ce13 - D / 1000.0 / 2.0
    code, resp = run_cutover(base, {
        "indices": [13, 1, 2, 3], "cutover_at": T3,
        "max_wait_seconds": 6, "first_delay_ms": D,
        "refap_if_index": 13, "refap_on_get": 2,
    })
    check("S3a HTTP 200 ok", code == 200 and resp.get("ok") is True, f"code={code}")
    run3 = resp["run"]
    res = run3["result"]
    pm = port_map(res)
    p13 = pm[13]
    check("S3b 共 2 个 GET（首查打包 4 口 + 补查单口 13）",
          res.get("get_count") == 2, f"get={res.get('get_count')}")
    check("S3c 端口13 结论=无法核实，且检出 kind=port_reflap、lc 由旧变新",
          p13.get("status") == "unverifiable" and
          (p13.get("change_detected") or {}).get("kind") == "port_reflap" and
          p13["change_detected"]["baseline_lc_cs"] == old_lc13 and
          p13["change_detected"]["observed_lc_cs"] > old_lc13 and
          "无法核实" in (p13.get("reason") or "") and "ifLastChange" in (p13.get("reason") or ""),
          f"status={p13.get('status')} det={json.dumps(p13.get('change_detected'), ensure_ascii=False)[:220]}")
    check("S3d 端口13 保留了原事件首查范围与 1 次基线读数（原事件可追溯）",
          p13.get("first_range") is not None and p13.get("reading_count") == 1 and
          p13["baseline_lc_cs"] == old_lc13,
          f"rc={p13.get('reading_count')} first={p13.get('first_range')} baseline_lc={p13.get('baseline_lc_cs')}")
    for i in (1, 2, 3):
        p = pm[i]
        check(f"S3e 同批端口 {i} 不受再变影响，仍为割接前且有范围",
              p.get("status") == "before" and p.get("range_hi") is not None and
              p["range_hi"] < T3 and p.get("reading_count") == 1,
              f"status={p.get('status')} hi-T={(p.get('range_hi') or 0)-T3:+.2f}s")
    ag = agent_state(base)
    fired = ag.get("refap_fired") or {}
    check("S3f 代理侧确认第 2 个 GET 触发再变：13 lc 刷新、oper 翻转、boots 仍=1",
          fired.get("if_index") == 13 and fired.get("on_get") == 2 and
          fired.get("old_last_change_cs") == old_lc13 and
          fired.get("new_last_change_cs") > old_lc13 and
          ag.get("boots") == 1 and ag["cutover"]["ports"]["13"]["oper"] == 2 and
          ag.get("refap_armed") is False,
          f"fired={json.dumps(fired, ensure_ascii=False)[:240]} boots={ag.get('boots')} oper13={ag['cutover']['ports']['13']['oper']}")
    check("S3g GET 计数与代理对账（=2）", ag.get("get_requests_total") == 2,
          f"agent_gets={ag.get('get_requests_total')}")
    check("S3h 响应 setup_notes 记录了再变武装",
          any("再变" in n for n in run3.get("setup_notes", [])),
          f"notes={run3.get('setup_notes')}")
    print("  -- S3 端口13 原因：", p13["reason"][:150])

    # ------------------------------------------------------------------
    # S3b：补查时重启 -> 目标口无法核实(重启)，其它口保留
    # ------------------------------------------------------------------
    print("\n[S3b] 补查时重启：第 2 个 GET 触发 boots+1 换表")
    reset_agent(base)
    ag = agent_state(base)
    ce13 = ag["cutover"]["ports"]["13"]["last_change_epoch"]
    T3b = ce13 - D / 1000.0 / 2.0
    code, resp = run_cutover(base, {
        "indices": [13, 1, 2], "cutover_at": T3b,
        "max_wait_seconds": 6, "first_delay_ms": D,
        "restart_on_get": 2,
    })
    check("S3b-HTTP 200 ok", code == 200 and resp.get("ok") is True, f"code={code}")
    res = resp["run"]["result"]
    pm = port_map(res)
    p13 = pm[13]
    check("S3b-1 端口13 因重启标无法核实，detect kind=reboot 1->2",
          p13.get("status") == "unverifiable" and
          (p13.get("change_detected") or {}).get("kind") == "reboot" and
          p13["change_detected"]["baseline_boots"] == 1 and
          p13["change_detected"]["observed_boots"] == 2 and
          "重启" in (p13.get("reason") or ""),
          f"det={json.dumps(p13.get('change_detected'), ensure_ascii=False)}")
    check("S3b-2 端口 1/2 仍为割接前",
          pm[1]["status"] == "before" and pm[2]["status"] == "before",
          f"1={pm[1]['status']} 2={pm[2]['status']}")
    ag = agent_state(base)
    check("S3b-3 代理确已重启换表 boots=2 generation=1 表规模=16",
          ag.get("boots") == 2 and ag.get("generation") == 1 and
          ag.get("table_ports") == 16 and ag.get("restart_count") >= 1 and
          ag.get("get_requests_total") == 2,
          f"boots={ag.get('boots')} gen={ag.get('generation')} ports={ag.get('table_ports')} gets={ag.get('get_requests_total')}")

    # ------------------------------------------------------------------
    # S4：最长等待耗尽仍无法判定
    # ------------------------------------------------------------------
    print("\n[S4] 最长等待 0.2s < 首查延迟，到时仍跨 T -> 无法判定")
    reset_agent(base)
    ag = agent_state(base)
    ce13 = ag["cutover"]["ports"]["13"]["last_change_epoch"]
    T4 = ce13 - D / 1000.0 / 2.0
    t0 = time.time()
    code, resp = run_cutover(base, {
        "indices": [13], "cutover_at": T4,
        "max_wait_seconds": 0.2, "first_delay_ms": D,
    })
    wall = time.time() - t0
    check("S4a HTTP 200 ok", code == 200 and resp.get("ok") is True, f"code={code}")
    res = resp["run"]["result"]
    p = port_map(res)[13]
    check("S4b 状态=undetermined 且 deadline_exceeded、0 轮补查、仅 1 次读数",
          p.get("status") == "undetermined" and res.get("deadline_exceeded") is True and
          res.get("supplement_rounds") == 0 and p.get("reading_count") == 1 and
          res.get("get_count") == 1,
          f"status={p.get('status')} deadline={res.get('deadline_exceeded')} rounds={res.get('supplement_rounds')}")
    check("S4c 原因说明：范围仍包含 T 且达到最长等待",
          "无法判定" in (p.get("reason") or "") and "最长等待" in (p.get("reason") or "") and
          "仍包含" in (p.get("reason") or ""),
          f"reason={p.get('reason','')[:200]}")
    check("S4d 总耗时受首查延迟约束（< 5s，未被等待逻辑拖死）", wall < 5, f"wall={wall:.2f}s")
    ag = agent_state(base)
    check("S4e 代理 GET 计数=1", ag.get("get_requests_total") == 1,
          f"agent_gets={ag.get('get_requests_total')}")

    # ------------------------------------------------------------------
    # S5：回包限长 -> 多口批次 tooBig -> 单口继续
    # ------------------------------------------------------------------
    print("\n[S5] 回包上限 120B：6 口批次 tooBig，降级 6 个单口")
    reset_agent(base)
    ag = agent_state(base)
    T5 = ag["cutover"]["suggested_cutover_epoch"]
    code, resp = run_cutover(base, {
        "indices": [1, 2, 3, 13, 14, 15], "cutover_at": T5,
        "max_wait_seconds": 5, "cap_bytes": 120,
    })
    check("S5a HTTP 200 ok", code == 200 and resp.get("ok") is True, f"code={code}")
    res = resp["run"]["result"]
    pm = port_map(res)
    check("S5b GET 总数=7（1 个 tooBig 批次 + 6 个单口），toobig=1、fallback=1",
          res.get("get_count") == 7 and res.get("toobig_count") == 1 and
          res.get("fallback_groups") == 1,
          f"get={res.get('get_count')} toobig={res.get('toobig_count')} fb={res.get('fallback_groups')}")
    check("S5c 6 口全部判定正确（1-3 前，13-15 后），每口涉及 2 个包、1 次读数",
          all(pm[i]["status"] == "before" for i in (1, 2, 3)) and
          all(pm[i]["status"] == "after" for i in (13, 14, 15)) and
          all(pm[i]["packet_count"] == 2 and pm[i]["reading_count"] == 1 for i in pm),
          "statuses={" + ", ".join(f"{i}:{pm[i]['status']}" for i in sorted(pm)) + "}")
    ag = agent_state(base)
    check("S5d 代理侧 GET 计数=7、tooBig 已发=1",
          ag.get("get_requests_total") == 7 and ag.get("toobig_sent_total") == 1,
          f"agent_gets={ag.get('get_requests_total')} toobig={ag.get('toobig_sent_total')}")

    # ------------------------------------------------------------------
    # S6：缺项不抹其它口，缺项口补查重试成功
    # ------------------------------------------------------------------
    print("\n[S6] 缺项注入：批次省略 ifLastChange.2，其它口照常，2 补查恢复")
    reset_agent(base)
    ag = agent_state(base)
    T6 = ag["cutover"]["suggested_cutover_epoch"]
    code, resp = run_cutover(base, {
        "indices": [1, 2, 3], "cutover_at": T6,
        "max_wait_seconds": 5, "omit_lc_index": 2,
    })
    check("S6a HTTP 200 ok", code == 200 and resp.get("ok") is True, f"code={code}")
    res = resp["run"]["result"]
    pm = port_map(res)
    check("S6b 缺项计数=1、补查 1 轮、GET=2（批次 + 端口2 单口）",
          res.get("missing_item_count") == 1 and res.get("supplement_rounds") == 1 and
          res.get("get_count") == 2,
          f"missing={res.get('missing_item_count')} rounds={res.get('supplement_rounds')} get={res.get('get_count')}")
    check("S6c 三个口最终都判割接前；端口2 有缺项告警且读数 1 次、涉及 2 包",
          all(pm[i]["status"] == "before" for i in (1, 2, 3)) and
          pm[2]["reading_count"] == 1 and pm[2]["packet_count"] == 2 and
          any("缺少 ifLastChange.2" in w for w in pm[2]["warnings"]) and
          pm[1]["packet_count"] == 1 and pm[3]["packet_count"] == 1,
          f"p2 warnings={pm[2]['warnings']} packets={pm[2]['packet_count']}")
    ag = agent_state(base)
    check("S6d 代理 GET 计数=2", ag.get("get_requests_total") == 2,
          f"agent_gets={ag.get('get_requests_total')}")

    # ------------------------------------------------------------------
    # S7：超时单口失败隔离 + 复位后恢复
    # ------------------------------------------------------------------
    print("\n[S7] 黑hole 超时：单口 query_failed；复位后同口核验成功")
    reset_agent(base)
    t0 = time.time()
    code, resp = run_cutover(base, {
        "indices": [7], "cutover_at": time.time() + 9999,
        "max_wait_seconds": 0, "simulate_timeout": True, "blackhole_seconds": 2.0,
    }, timeout=30)
    wall = time.time() - t0
    check("S7a HTTP 200（业务逐口失败而非 500）", code == 200 and resp.get("ok") is True, f"code={code}")
    p7 = port_map(resp["run"]["result"])[7]
    check("S7b 端口7 记 query_failed 且原因含超时",
          p7.get("status") == "query_failed" and "超时" in (p7.get("reason") or ""),
          f"status={p7.get('status')} reason={p7.get('reason','')[:120]} wall={wall:.2f}s")
    ag = agent_state(base)
    check("S7c 代理记录到丢包", ag.get("dropped_total", 0) >= 1,
          f"dropped={ag.get('dropped_total')}")

    reset_agent(base)
    ag = agent_state(base)
    T7 = ag["cutover"]["suggested_cutover_epoch"]
    code, resp = run_cutover(base, {"indices": [7], "cutover_at": T7, "max_wait_seconds": 5})
    p7b = port_map(resp["run"]["result"])[7]
    check("S7d 故障清除并复位后端口7 正常判割接前（失败不污染后续）",
          code == 200 and p7b.get("status") == "before" and
          resp["run"]["result"].get("get_count") == 1,
          f"status={p7b.get('status')} reason={p7b.get('reason','')[:100]}")

    # ------------------------------------------------------------------
    # S8：入参校验
    # ------------------------------------------------------------------
    print("\n[S8] 入参校验")
    code, data = http(base, "POST", "/api/cutover/run",
                      {"indices": [], "cutover_at": time.time()}, timeout=10)
    check("S8a 空 indices -> 422", code == 422, f"code={code}")
    code, data = http(base, "POST", "/api/cutover/run",
                      {"indices": [1], "cutover_at": "not-a-time"}, timeout=10)
    check("S8b 非法割接时刻 -> 400 结构化错误",
          code == 400 and data.get("ok") is False and "割接时刻" in (data.get("error") or ""),
          f"code={code} data={json.dumps(data, ensure_ascii=False)[:160]}")

    # 收尾：复位代理并跑一次干净盘点，让交付环境停在 fresh 状态
    reset_agent(base)
    http(base, "POST", "/api/inventory/run", {"cap_bytes": 1400}, timeout=60)
    code, state = http(base, "GET", "/api/state", timeout=10)
    check("S9 收尾 /api/state 带 last_cutover 且代理复位在线",
          state.get("last_cutover") is not None and (state.get("agent") or {}).get("boots") == 1,
          f"has_last_cutover={state.get('last_cutover') is not None} boots={(state.get('agent') or {}).get('boots')}")

    print("\n" + "=" * 80)
    print(f"割接核验 E2E 结果：PASS={PASS}  FAIL={FAIL}")
    print("=" * 80)
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
