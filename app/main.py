# -*- coding: utf-8 -*-
"""
网管盘点页后端（FastAPI）。

职责：
  - 提供盘点页面（static/index.html）；
  - POST /api/inventory/run：触发一轮盘点（同步执行 PySNMP GETBULK 翻页），
    成功且 snmpEngineBoots 未变才更新“上次盘点”快照并持久化；
    失败（重启/超时/最小请求 tooBig/其它 SNMP 错误）则保留旧快照并置 stale；
  - 代理样例交换机控制面：回包上限、重启换表武装、超时注入、复位；
  - GET /api/state：页面初始化/轮询所需的全部状态。

环境变量（Docker Compose 中已配置；本地直跑见 scripts/run_local.sh）：
  AGENT_HOST          SNMP 代理主机，默认 snmp-agent（容器网络）
  AGENT_SNMP_PORT     SNMP UDP 端口，默认 161
  AGENT_CONTROL_URL   控制面基址，默认 http://snmp-agent:9090
  SNMP_COMMUNITY      默认 public
  SNMP_TIMEOUT        单次 SNMP 等待秒数，默认 2.0
  SNMP_INITIAL_REPS   GETBULK 初始 max-repetitions，默认 10
  DATA_DIR            盘点快照持久化目录，默认 /data
"""

import json
import os
import threading
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from fastapi import FastAPI
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from cutover import run_cutover_check
from snmp_poller import PollError, align_rows, run_inventory

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
try:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
except OSError:
    # 本地无 /data 权限时回退到项目下 .runtime-data
    DATA_DIR = BASE_DIR.parent / ".runtime-data"
    DATA_DIR.mkdir(parents=True, exist_ok=True)
SNAPSHOT_FILE = DATA_DIR / "inventory_snapshot.json"

AGENT_HOST = os.environ.get("AGENT_HOST", "snmp-agent")
AGENT_SNMP_PORT = int(os.environ.get("AGENT_SNMP_PORT", "161"))
AGENT_CONTROL_URL = os.environ.get("AGENT_CONTROL_URL", "http://snmp-agent:9090").rstrip("/")
SNMP_COMMUNITY = os.environ.get("SNMP_COMMUNITY", "public")
SNMP_TIMEOUT = float(os.environ.get("SNMP_TIMEOUT", "2.0"))
SNMP_INITIAL_REPS = int(os.environ.get("SNMP_INITIAL_REPS", "10"))
CONTROL_TIMEOUT = 5.0

app = FastAPI(title="接入交换机端口盘点", version="1.0.0")


# ---------------------------------------------------------------------------
# 状态存储：last_good = 最近一次成功盘点（失败时保留）；last_run = 最近一轮尝试
# ---------------------------------------------------------------------------
class Store:
    def __init__(self):
        self.lock = threading.RLock()
        self.run_lock = threading.Lock()  # 同一时刻只允许一轮盘点/核验（共用 SNMP 链路）
        self.last_good: Optional[dict] = None
        self.last_run: Optional[dict] = None
        self.last_cutover: Optional[dict] = None
        self.run_seq = 0
        self._load()

    def _load(self):
        try:
            if SNAPSHOT_FILE.exists():
                data = json.loads(SNAPSHOT_FILE.read_text(encoding="utf-8"))
                if isinstance(data, dict) and data.get("rows") is not None:
                    self.last_good = data
        except Exception as exc:
            print(f"[web] 加载历史快照失败: {exc}", flush=True)

    def _persist_good(self, snapshot: dict):
        tmp = SNAPSHOT_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(SNAPSHOT_FILE)

    def set_good(self, snapshot: dict):
        with self.lock:
            self.last_good = snapshot
            try:
                self._persist_good(snapshot)
            except Exception as exc:
                print(f"[web] 快照持久化失败: {exc}", flush=True)

    def set_last_run(self, run: dict):
        with self.lock:
            self.last_run = run
            self.run_seq += 1

    def set_last_cutover(self, run: dict):
        with self.lock:
            self.last_cutover = run

    def status(self) -> str:
        with self.lock:
            if self.last_good is None:
                return "empty"  # 还没有任何成功盘点
            if self.last_run is not None and not self.last_run.get("ok"):
                return "stale"  # 最近一轮失败，旧快照过时但仍可展示
            return "fresh"


STORE = Store()


# ---------------------------------------------------------------------------
# 样例交换机控制面客户端（标准库 urllib）
# ---------------------------------------------------------------------------
def control_request(method: str, path: str, payload: Optional[dict] = None,
                    timeout: float = CONTROL_TIMEOUT) -> dict:
    url = f"{AGENT_CONTROL_URL}{path}"
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        raise RuntimeError(f"样例控制面返回 HTTP {exc.code}: {body[:200]}") from exc
    except (urllib.error.URLError, OSError) as exc:
        raise RuntimeError(f"无法连接样例交换机控制面 {url}: {exc}") from exc


def cleanup_agent_faults():
    """一轮结束后清除一次性故障武装/丢包，避免影响下一轮；失败不影响主流程。"""
    try:
        control_request("POST", "/control/disarm", {}, timeout=2.0)
        control_request("POST", "/control/fault", {"mode": "none"}, timeout=2.0)
    except Exception as exc:
        print(f"[web] 清理样例故障状态失败（可忽略，可用复位按钮）: {exc}", flush=True)


def agent_state_safe() -> Optional[dict]:
    # 样例 /control/state 直接返回状态快照
    try:
        return control_request("GET", "/control/state")
    except Exception:
        return None


# ---------------------------------------------------------------------------
# 请求模型
# ---------------------------------------------------------------------------
class RunRequest(BaseModel):
    cap_bytes: Optional[int] = Field(default=None, ge=32, le=65535)
    simulate_restart: bool = False
    simulate_timeout: bool = False


class CapRequest(BaseModel):
    max_response_bytes: int = Field(ge=32, le=65535)


class CutoverRunRequest(BaseModel):
    indices: list[int] = Field(min_length=1, max_length=64)
    # 割接时刻：epoch 秒（数字）或 ISO/“YYYY-MM-DD HH:MM:SS” 字符串（ naive 按本机时区）
    cutover_at: Any
    max_wait_seconds: float = Field(default=8.0, ge=0.0, le=60.0)
    first_delay_ms: int = Field(default=0, ge=0, le=4000)
    cap_bytes: Optional[int] = Field(default=None, ge=32, le=65535)
    # 补查期间让指定端口再次变动（样例武装）
    refap_if_index: Optional[int] = None
    refap_on_get: int = Field(default=2, ge=1, le=20)
    # 补查期间设备重启换表（样例武装：第 N 个核验 GET 触发）
    restart_on_get: Optional[int] = Field(default=None, ge=1, le=20)
    # 缺项注入（测试用）：下一个 GET 省略该口 ifLastChange
    omit_lc_index: Optional[int] = None
    # 超时丢包注入（测试用）
    simulate_timeout: bool = False
    blackhole_seconds: float = Field(default=3.0, ge=0.5, le=30.0)


def parse_cutover_epoch(value: Any) -> float:
    """把页面/脚本传入的割接时刻统一成 epoch 秒（float）。"""
    if isinstance(value, bool):
        raise ValueError("割接时刻格式不正确")
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        s = value.strip()
        if not s:
            raise ValueError("割接时刻为空")
        try:
            return float(s)  # 直接给 epoch 秒
        except ValueError:
            pass
        text = s.replace("Z", "+00:00")
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            try:
                dt = datetime.strptime(s, "%Y-%m-%d %H:%M:%S")
            except ValueError as exc:
                raise ValueError(f"无法解析割接时刻 {value!r}") from exc
        return dt.timestamp()  # naive datetime 按本机时区解释
    raise ValueError("割接时刻必须是时间字符串或 epoch 秒")


# ---------------------------------------------------------------------------
# 页面与健康检查
# ---------------------------------------------------------------------------
@app.get("/api/health")
def health():
    return {"ok": True, "service": "switch-inventory-web", "time": time.time()}


@app.get("/")
def index():
    return FileResponse(STATIC_DIR / "index.html")


app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


# ---------------------------------------------------------------------------
# 状态 / 控制代理
# ---------------------------------------------------------------------------
@app.get("/api/state")
def get_state():
    # 锁内只取快照引用，代理状态的 HTTP 调用放到锁外，避免轮询阻塞写状态
    with STORE.lock:
        body = {
            "status": STORE.status(),
            "inventory": STORE.last_good,
            "last_run": STORE.last_run,
            "last_cutover": STORE.last_cutover,
            "run_seq": STORE.run_seq,
            "config": {
                "agent_host": AGENT_HOST,
                "agent_snmp_port": AGENT_SNMP_PORT,
                "agent_control_url": AGENT_CONTROL_URL,
                "community": SNMP_COMMUNITY,
                "snmp_timeout": SNMP_TIMEOUT,
                "initial_reps": SNMP_INITIAL_REPS,
                "snapshot_file": str(SNAPSHOT_FILE),
            },
        }
    body["agent"] = agent_state_safe()
    return body


@app.get("/api/agent/state")
def get_agent_state():
    try:
        return {"ok": True, "state": control_request("GET", "/control/state")}
    except RuntimeError as exc:
        return JSONResponse(status_code=502, content={"ok": False, "error": str(exc)})


@app.post("/api/config/cap")
def set_cap(req: CapRequest):
    try:
        resp = control_request("POST", "/control/config",
                               {"max_response_bytes": req.max_response_bytes})
        return {"ok": True, "agent": resp}
    except RuntimeError as exc:
        return JSONResponse(status_code=502, content={"ok": False, "error": str(exc)})


@app.post("/api/agent/reset")
def reset_agent():
    try:
        resp = control_request("POST", "/control/reset", {})
        return {"ok": True, "agent": resp}
    except RuntimeError as exc:
        return JSONResponse(status_code=502, content={"ok": False, "error": str(exc)})


# ---------------------------------------------------------------------------
# 触发一轮盘点
# ---------------------------------------------------------------------------
@app.post("/api/inventory/run")
def run_inventory_api(req: RunRequest):
    if not STORE.run_lock.acquire(blocking=False):
        return JSONResponse(
            status_code=409,
            content={"ok": False, "error": "已有一轮盘点正在执行，请稍候"},
        )

    run_id = uuid.uuid4().hex[:12]
    started_at = time.strftime("%Y-%m-%d %H:%M:%S")
    started_mono = time.monotonic()
    setup_notes = []

    try:
        # 1) 应用回包上限（页面输入框的值随盘点一起提交）
        applied_cap = None
        if req.cap_bytes is not None:
            try:
                cap_resp = control_request(
                    "POST", "/control/config",
                    {"max_response_bytes": req.cap_bytes},
                )
                applied_cap = cap_resp.get("max_response_bytes", req.cap_bytes)
                setup_notes.append(f"回包上限已设为 {applied_cap} 字节")
            except RuntimeError as exc:
                run = _build_failed_run(
                    run_id, started_at, started_mono, "control_unreachable",
                    f"设置回包上限失败，未开始 SNMP 盘点：{exc}",
                    req, None,
                )
                STORE.set_last_run(run)
                return JSONResponse(status_code=502, content=_run_payload(run))

        # 2) 故障武装：超时丢包
        if req.simulate_timeout:
            try:
                control_request("POST", "/control/fault",
                                {"mode": "blackhole", "seconds": max(8.0, SNMP_TIMEOUT * 4)})
                setup_notes.append("已武装超时模拟：样例将在数秒内丢弃 SNMP 报文")
            except RuntimeError as exc:
                run = _build_failed_run(
                    run_id, started_at, started_mono, "control_unreachable",
                    f"武装超时模拟失败：{exc}", req, applied_cap,
                )
                STORE.set_last_run(run)
                return JSONResponse(status_code=502, content=_run_payload(run))

        # 3) 故障武装：翻页中途重启换表（第 2 个 GETBULK 命中触发点）
        if req.simulate_restart:
            try:
                control_request("POST", "/control/arm-restart", {"on_bulk": 2})
                setup_notes.append("已武装重启模拟：第 2 个 GETBULK 到达时样例重启并换表")
            except RuntimeError as exc:
                run = _build_failed_run(
                    run_id, started_at, started_mono, "control_unreachable",
                    f"武装重启模拟失败：{exc}", req, applied_cap,
                )
                STORE.set_last_run(run)
                return JSONResponse(status_code=502, content=_run_payload(run))

        # 4) 执行 SNMP 盘点（阻塞调用；FastAPI 同步端点在线程池中运行）
        result = run_inventory(
            host=AGENT_HOST,
            port=AGENT_SNMP_PORT,
            community=SNMP_COMMUNITY,
            timeout=SNMP_TIMEOUT,
            initial_reps=SNMP_INITIAL_REPS,
        )

        finished_at = time.strftime("%Y-%m-%d %H:%M:%S")
        elapsed_ms = int((time.monotonic() - started_mono) * 1000)

        run = {
            "run_id": run_id,
            "started_at": started_at,
            "finished_at": finished_at,
            "elapsed_ms": elapsed_ms,
            "ok": result.ok,
            "error_kind": result.error_kind,
            "reason": result.reason,
            "applied_cap": applied_cap,
            "flags": {
                "simulate_restart": req.simulate_restart,
                "simulate_timeout": req.simulate_timeout,
            },
            "setup_notes": setup_notes,
            "meta": result.to_meta(),
            "retained_previous": False,
        }

        if result.ok:
            rows = align_rows(result.names, result.oper)
            snapshot = {
                "captured_at": finished_at,
                "captured_at_epoch": time.time(),
                "run_id": run_id,
                "source": f"snmpv2c-getbulk {AGENT_HOST}:{AGENT_SNMP_PORT}",
                "community": SNMP_COMMUNITY,
                "snmp_engine_boots": result.boots_end,
                "request_count": result.requests,
                "applied_cap": applied_cap,
                "total_indices": len(rows),
                "name_unknown_count": sum(1 for r in rows if r["name_missing"]),
                "status_unknown_count": sum(1 for r in rows if r["status_missing"]),
                "rows": rows,
            }
            STORE.set_good(snapshot)
            run["inventory"] = snapshot
        else:
            # 失败：保留上次成功盘点，标记过时
            with STORE.lock:
                previous = STORE.last_good
            run["retained_previous"] = previous is not None
            if previous is not None:
                run["previous_captured_at"] = previous.get("captured_at")
                run["previous_run_id"] = previous.get("run_id")
            run["inventory"] = previous

        STORE.set_last_run(run)
        return _run_payload(run)

    finally:
        # 清除本轮的一次性故障注入（重启武装 / 丢包），保证下一轮是干净状态
        cleanup_agent_faults()
        STORE.run_lock.release()


# ---------------------------------------------------------------------------
# 割接时刻核验：多端口 ifLastChange 前/后判定 + 补查缩窄 + 异常标记
# ---------------------------------------------------------------------------
@app.post("/api/cutover/run")
def run_cutover_api(req: CutoverRunRequest):
    if not STORE.run_lock.acquire(blocking=False):
        return JSONResponse(
            status_code=409,
            content={"ok": False, "error": "已有一轮盘点/核验正在执行，请稍候"},
        )

    run_id = uuid.uuid4().hex[:12]
    started_at = time.strftime("%Y-%m-%d %H:%M:%S")
    started_mono = time.monotonic()
    setup_notes = []

    try:
        try:
            cutover_epoch = parse_cutover_epoch(req.cutover_at)
        except ValueError as exc:
            return JSONResponse(status_code=400, content={"ok": False, "error": str(exc)})

        # 端口去重、保序、范围约束（样例表基线为 1..25）
        indices = list(dict.fromkeys(int(i) for i in req.indices))
        bad = [i for i in indices if i < 1 or i > 65535]
        if bad:
            return JSONResponse(
                status_code=400,
                content={"ok": False, "error": f"非法 ifIndex：{bad}"},
            )

        # 1) 回包上限（页面复用盘点卡片的上限输入；脚本可显式传）
        applied_cap = None
        if req.cap_bytes is not None:
            try:
                cap_resp = control_request(
                    "POST", "/control/config",
                    {"max_response_bytes": req.cap_bytes},
                )
                applied_cap = cap_resp.get("max_response_bytes", req.cap_bytes)
                setup_notes.append(f"回包上限已设为 {applied_cap} 字节")
            except RuntimeError as exc:
                return JSONResponse(
                    status_code=502,
                    content={"ok": False, "error": f"设置回包上限失败，未开始核验：{exc}"},
                )

        # 2) 首查回包延迟（一次性，仅作用于本轮第一个 GET）
        if req.first_delay_ms > 0:
            try:
                control_request("POST", "/control/arm-first-delay",
                                 {"delay_ms": req.first_delay_ms})
                setup_notes.append(f"已武装首查回包延迟 {req.first_delay_ms}ms（仅第一个 GET）")
            except RuntimeError as exc:
                return JSONResponse(status_code=502, content={"ok": False, "error": str(exc)})

        # 3) 补查期间单口再变武装
        if req.refap_if_index is not None:
            try:
                control_request("POST", "/control/arm-refap", {
                    "if_index": int(req.refap_if_index),
                    "on_get": req.refap_on_get,
                })
                setup_notes.append(
                    f"已武装补查再变：第 {req.refap_on_get} 个核验 GET 到达时 "
                    f"端口 {req.refap_if_index} 的 ifLastChange 再次更新")
            except RuntimeError as exc:
                return JSONResponse(status_code=502, content={"ok": False, "error": str(exc)})

        # 3b) 补查期间重启换表武装
        if req.restart_on_get is not None:
            try:
                control_request("POST", "/control/arm-restart-get",
                                {"on_get": int(req.restart_on_get)})
                setup_notes.append(
                    f"已武装补查重启：第 {req.restart_on_get} 个核验 GET 到达时 "
                    "样例 snmpEngineBoots+1 并换表")
            except RuntimeError as exc:
                return JSONResponse(status_code=502, content={"ok": False, "error": str(exc)})

        # 4) 缺项注入（核验韧性测试）
        if req.omit_lc_index is not None:
            try:
                control_request("POST", "/control/arm-omit-lc",
                                {"if_index": int(req.omit_lc_index)})
                setup_notes.append(f"已武装缺项：下一个 GET 省略 ifLastChange.{req.omit_lc_index}")
            except RuntimeError as exc:
                return JSONResponse(status_code=502, content={"ok": False, "error": str(exc)})

        # 5) 超时丢包注入
        if req.simulate_timeout:
            try:
                control_request("POST", "/control/fault",
                                {"mode": "blackhole", "seconds": req.blackhole_seconds})
                setup_notes.append(
                    f"已武装超时模拟：样例将在 {req.blackhole_seconds:g}s 内丢弃 SNMP 报文")
            except RuntimeError as exc:
                return JSONResponse(status_code=502, content={"ok": False, "error": str(exc)})

        # 6) 端口名取自最近一次成功盘点快照（仅用于展示；不影响 SNMP 核验）
        with STORE.lock:
            snapshot = STORE.last_good
        names = {}
        if snapshot and isinstance(snapshot.get("rows"), list):
            names = {r.get("ifIndex"): r.get("ifName")
                     for r in snapshot["rows"] if r.get("ifName")}

        result = run_cutover_check(
            host=AGENT_HOST,
            port=AGENT_SNMP_PORT,
            community=SNMP_COMMUNITY,
            timeout=SNMP_TIMEOUT,
            indices=indices,
            cutover_epoch=cutover_epoch,
            max_wait_seconds=req.max_wait_seconds,
            names=names,
        )

        finished_at = time.strftime("%Y-%m-%d %H:%M:%S")
        elapsed_ms = int((time.monotonic() - started_mono) * 1000)
        run = {
            "run_id": run_id,
            "kind": "cutover",
            "started_at": started_at,
            "finished_at": finished_at,
            "elapsed_ms": elapsed_ms,
            "ok": True,  # 核验流程本身完成；逐口结论在 result.ports 中（含失败/无法判定）
            "request": {
                "indices": indices,
                "cutover_at_epoch": cutover_epoch,
                "cutover_at_text": time.strftime(
                    "%Y-%m-%d %H:%M:%S", time.localtime(cutover_epoch)),
                "max_wait_seconds": req.max_wait_seconds,
                "first_delay_ms": req.first_delay_ms,
                "applied_cap": applied_cap,
                "refap_if_index": req.refap_if_index,
                "refap_on_get": req.refap_on_get,
                "restart_on_get": req.restart_on_get,
                "omit_lc_index": req.omit_lc_index,
                "simulate_timeout": req.simulate_timeout,
            },
            "setup_notes": setup_notes,
            "result": result.to_dict(),
        }
        STORE.set_last_cutover(run)
        return {"ok": True, "run": run}

    finally:
        cleanup_agent_faults()
        STORE.run_lock.release()


def _build_failed_run(run_id, started_at, started_mono, kind, reason,
                      req: RunRequest, applied_cap) -> dict:
    return {
        "run_id": run_id,
        "started_at": started_at,
        "finished_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "elapsed_ms": int((time.monotonic() - started_mono) * 1000),
        "ok": False,
        "error_kind": kind,
        "reason": reason,
        "applied_cap": applied_cap,
        "flags": {"simulate_restart": req.simulate_restart,
                  "simulate_timeout": req.simulate_timeout},
        "setup_notes": [],
        "meta": {},
        "retained_previous": STORE.last_good is not None,
        "inventory": STORE.last_good,
    }


def _run_payload(run: dict) -> dict:
    """业务失败也返回 HTTP 200（由页面按 run.ok 渲染原因）；
    控制面装配失败等场景可包成 JSONResponse(502, content=_run_payload(run))。"""
    return {
        "ok": run["ok"],
        "run": run,
        "status": STORE.status(),
        "inventory": STORE.last_good,
    }


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0",
                port=int(os.environ.get("WEB_PORT", "8000")), log_level="info")
