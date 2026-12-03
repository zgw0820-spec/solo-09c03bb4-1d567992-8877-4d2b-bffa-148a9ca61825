#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
端到端核验脚本（仅用标准库，通过 FastAPI HTTP 接口驱动整条链路）：

  场景 A 限长续读：cap=200B，强制 tooBig 缩尺，验证按游标续读、两列对齐、缺项未知；
  场景 B 中途重启换表：武装第 2 个 GETBULK 重启，验证 boots 变化被检出、旧盘点保留且标 stale；
  场景 C 最小请求仍 tooBig：cap 调到极小，验证 reps=1 仍 tooBig 时的致命原因与旧快照保留；
  场景 D 超时：武装丢包，验证超时原因与旧快照保留。

用法：
  python3 tests/verify_scenarios.py [--base-url http://127.0.0.1:8000] [--min-cap 58]
退出码 0 表示全部断言通过。
"""

import argparse
import json
import sys
import time
import urllib.error
import urllib.request

PASS = 0
FAIL = 0
RESULTS = []


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        RESULTS.append(("PASS", name, detail))
        print(f"  [PASS] {name} {detail if detail else ''}")
    else:
        FAIL += 1
        RESULTS.append(("FAIL", name, detail))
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
            return resp.status, json.loads(resp.read().decode("utf-8"))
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
    time.sleep(0.2)


def run_inventory(base, payload, timeout=60):
    return http(base, "POST", "/api/inventory/run", payload, timeout=timeout)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--min-cap", type=int, default=58,
                        help="场景 C 使用的极小回包上限（字节），需保证 boots GET 能通过")
    args = parser.parse_args()
    base = args.base_url

    print("=" * 78)
    print(f"盘点链路 E2E 核验  base={base}  min_cap={args.min_cap}")
    print("=" * 78)

    if not wait_health(base):
        return 2

    # ------------------------------------------------------------------
    # 场景 A：限长续读 + 对齐 + 缺项未知
    # ------------------------------------------------------------------
    print("\n[场景 A] 限长续读（cap=200B，预期多次 tooBig 缩尺后续读成功）")
    reset_agent(base)
    t0 = time.time()
    code, resp = run_inventory(base, {"cap_bytes": 200})
    dt = time.time() - t0
    check("A0 HTTP 200", code == 200, f"code={code}")
    check("A1 本轮盘点成功", resp.get("ok") is True,
          f"reason={resp.get('run', {}).get('reason')} kind={resp.get('run', {}).get('error_kind')}")
    run = resp.get("run", {})
    meta = run.get("meta", {})
    check("A2 本轮请求数≥15（含 tooBig 重发/终页/boots）",
          meta.get("requests", 0) >= 15, f"requests={meta.get('requests')}")
    check("A3 出现过 tooBig 且发生缩尺",
          meta.get("toobig_count", 0) >= 1 and
          any(c.get("shrink_path") for c in (meta.get("columns") or {}).values()),
          f"toobig={meta.get('toobig_count')} columns={json.dumps(meta.get('columns'), ensure_ascii=False)}")
    check("A4 boots 起止一致", meta.get("boots_start") == meta.get("boots_end") == 1,
          f"{meta.get('boots_start')}->{meta.get('boots_end')}")
    inv = resp.get("inventory") or {}
    rows = {r["ifIndex"]: r for r in inv.get("rows", [])}
    check("A5 对齐出 25 个 ifIndex（1..25 并集）", sorted(rows) == list(range(1, 26)),
          f"indices={sorted(rows)}")
    ok_names = all(rows[i]["ifName"] == f"GigabitEthernet0/{i}" for i in range(1, 25))
    check("A6 ifName 1..24 全部正确", ok_names)
    ok_oper = all(rows[i]["ifOperStatus"] == (2 if i in (7, 12) else 1) for i in range(1, 24))
    check("A7 ifOperStatus 1..23 正确（7/12=down）", ok_oper,
          f"oper7={rows[7]['ifOperStatus']} oper12={rows[12]['ifOperStatus']}")
    check("A8 ifIndex 24 缺 ifOperStatus -> status_missing/未知",
          rows[24]["status_missing"] is True and rows[24]["ifOperStatus"] is None
          and rows[24]["ifName"] == "GigabitEthernet0/24")
    check("A9 ifIndex 25 缺 ifName -> name_missing/未知",
          rows[25]["name_missing"] is True and rows[25]["ifName"] is None
          and rows[25]["ifOperStatus"] == 1)
    check("A10 快照统计缺项数", inv.get("name_unknown_count") == 1 and
          inv.get("status_unknown_count") == 1,
          f"name_unk={inv.get('name_unknown_count')} status_unk={inv.get('status_unknown_count')}")
    print(f"  -- 场景 A 耗时 {dt:.2f}s，请求明细：{json.dumps(meta, ensure_ascii=False)}")
    baseline_run_id = run.get("run_id")

    # ------------------------------------------------------------------
    # 场景 B：先跑一次正常基线作为“上次盘点”，再模拟中途重启换表
    # ------------------------------------------------------------------
    print("\n[场景 B] 翻页中途重启换表（cap=1400，第 2 个 GETBULK 触发重启）")
    reset_agent(base)
    code, resp = run_inventory(base, {"cap_bytes": 1400})
    check("B0 基线盘点成功（用于后续保留）", resp.get("ok") is True,
          f"reason={resp.get('run', {}).get('reason')}")
    baseline = resp.get("inventory") or {}
    baseline_id = (resp.get("run") or {}).get("run_id")
    check("B0b 基线快照含 25 行", baseline.get("total_indices") == 25,
          f"total={baseline.get('total_indices')}")

    code, resp = run_inventory(base, {"cap_bytes": 1400, "simulate_restart": True})
    run_b = resp.get("run", {})
    check("B1 本轮返回失败", resp.get("ok") is False and run_b.get("ok") is False,
          f"ok={resp.get('ok')} kind={run_b.get('error_kind')}")
    check("B2 失败原因为 restart（boots 变化）",
          run_b.get("error_kind") == "restart" and
          "snmpEngineBoots" in (run_b.get("reason") or "") and
          "1" in (run_b.get("reason") or "") and "2" in (run_b.get("reason") or ""),
          f"kind={run_b.get('error_kind')} reason={run_b.get('reason')}")
    code, state = http(base, "GET", "/api/state")
    check("B3 页面状态为 stale（旧盘点保留并标过时）", state.get("status") == "stale",
          f"status={state.get('status')}")
    kept = state.get("inventory") or {}
    check("B4 保留的是基线快照（run_id 一致，25 行旧表）",
          kept.get("run_id") == baseline_id and kept.get("total_indices") == 25,
          f"kept_run={kept.get('run_id')} baseline={baseline_id}")
    check("B5 失败轮记录保留了 retained_previous 与旧快照时间",
          run_b.get("retained_previous") is True and
          run_b.get("previous_run_id") == baseline_id,
          f"retained={run_b.get('retained_previous')} prev={run_b.get('previous_run_id')}")
    ag = agent_state(base)
    check("B6 样例代理确已重启换表：boots=2 generation=1 表规模=16",
          ag.get("boots") == 2 and ag.get("generation") == 1 and ag.get("table_ports") == 16
          and ag.get("restart_count") >= 1,
          f"agent={json.dumps({k: ag.get(k) for k in ('boots','generation','table_ports','restart_count')}, ensure_ascii=False)}")
    print(f"  -- 场景 B 失败原因：{run_b.get('reason')}")
    print(f"  -- 场景 B 请求明细：{json.dumps(run_b.get('meta', {}), ensure_ascii=False)}")

    # ------------------------------------------------------------------
    # 场景 C：最小请求仍 tooBig
    # ------------------------------------------------------------------
    print(f"\n[场景 C] 极小回包上限 cap={args.min_cap}B（预期 reps 降到 1 仍 tooBig）")
    reset_agent(base)
    code, resp = run_inventory(base, {"cap_bytes": args.min_cap})
    run_c = resp.get("run", {})
    check("C1 本轮失败", resp.get("ok") is False, f"ok={resp.get('ok')}")
    check("C2 失败原因为 toobig_min（最小请求仍 tooBig）",
          run_c.get("error_kind") == "toobig_min",
          f"kind={run_c.get('error_kind')} reason={run_c.get('reason')}")
    meta_c = run_c.get("meta", {})
    cols_c = meta_c.get("columns") or {}
    name_col = cols_c.get("ifName") or cols_c.get("1.1") or {}
    check("C3 ifName 列经历 10→5→2→1 缩尺且每档都收到 tooBig",
          name_col.get("toobig_count", 0) >= 3 and
          [p[1] for p in name_col.get("shrink_path", [])][-1:] == [1],
          f"col={json.dumps(name_col, ensure_ascii=False)}")
    code, state = http(base, "GET", "/api/state")
    check("C4 仍保留上次成功盘点且状态 stale",
          state.get("status") == "stale" and
          (state.get("inventory") or {}).get("run_id") == baseline_id,
          f"status={state.get('status')} kept={ (state.get('inventory') or {}).get('run_id') }")
    print(f"  -- 场景 C 失败原因：{run_c.get('reason')}")
    print(f"  -- 场景 C 明细：{json.dumps(meta_c, ensure_ascii=False)}")

    # ------------------------------------------------------------------
    # 场景 D：超时
    # ------------------------------------------------------------------
    print("\n[场景 D] 样例丢包模拟超时（客户端 timeout 由环境决定，本地脚本为 1.5s）")
    reset_agent(base)
    t0 = time.time()
    code, resp = run_inventory(base, {"cap_bytes": 1400, "simulate_timeout": True}, timeout=30)
    dt = time.time() - t0
    run_d = resp.get("run", {})
    check("D1 本轮失败", resp.get("ok") is False, f"ok={resp.get('ok')}")
    check("D2 失败原因为 timeout", run_d.get("error_kind") == "timeout",
          f"kind={run_d.get('error_kind')} reason={run_d.get('reason')}")
    check("D3 超时在约一个超时周期内返回（< 12s，未被黑hole拖死）", dt < 12, f"elapsed={dt:.2f}s")
    code, state = http(base, "GET", "/api/state")
    check("D4 旧盘点继续保留且 stale", state.get("status") == "stale" and
          (state.get("inventory") or {}).get("run_id") == baseline_id)
    ag = agent_state(base)
    check("D5 代理侧记录到丢包计数", ag.get("dropped_total", 0) >= 1,
          f"dropped={ag.get('dropped_total')}")
    print(f"  -- 场景 D 耗时 {dt:.2f}s；原因：{run_d.get('reason')}")

    # 收尾：复位代理，恢复干净演示状态
    reset_agent(base)
    code, state = http(base, "GET", "/api/state")
    print(f"\n[收尾] 代理已复位；Web 状态 status={state.get('status')}，"
          f"保留快照 run_id={(state.get('inventory') or {}).get('run_id')}")

    print("\n" + "=" * 78)
    print(f"核验结果：PASS={PASS}  FAIL={FAIL}")
    print("=" * 78)
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
