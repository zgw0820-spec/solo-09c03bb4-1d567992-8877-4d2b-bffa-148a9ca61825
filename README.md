# 接入交换机端口盘点（FastAPI + PySNMP SNMPv2c GETBULK）

检修完接入交换机后，网管在盘点页点击「开始盘点」，后端通过 **PySNMP** 向随仓库附带的
**本地样例交换机**（SNMPv2c 代理）发送 **GETBULK**，按 `ifIndex` 对齐
`ifName`（`1.3.6.1.2.1.31.1.1.1.1`）与 `ifOperStatus`（`1.3.6.1.2.1.2.2.1.8`），
缺项显示「未知」。

- 收到 `tooBig` 自动把 `max-repetitions` 减半，**每一列都从上次读到的游标继续翻页**；
- 只有两列全部读完、且轮次前后 `snmpEngineBoots` 不变，才用本轮结果更新盘点；
- 遇到**中途重启换表**、**超时**、或 **max-repetitions=1 仍收到 tooBig**，
  页面报出原因，**保留上一次成功盘点并标记为「过时」**；
- 页面显示**本轮请求数**（以及 tooBig 次数、各列缩尺路径、boots 变化）；
- 页面可调**样例回包大小上限**，并可勾选**模拟翻页时重启换表**、**模拟超时丢包**；
- `docker compose up --build` 一键启动网页与样例交换机。

---

## 1. 快速开始（Docker Compose，推荐交付方式）

```bash
cd /workspace
docker compose up --build        # 后台运行可加 -d
# 浏览器打开 http://localhost:8080
```

| 服务 | 容器内 | 宿主机映射 | 说明 |
|---|---|---|---|
| `web`（FastAPI + PySNMP） | tcp/8000 | **http://localhost:8080** | 盘点页与 API |
| `snmp-agent`（样例交换机） | udp/161 | udp/**16101** | SNMPv2c，community=`public`，可用宿主机 snmpwalk 排障 |
| `snmp-agent` 控制面 | tcp/9090 | http://**localhost:19090** | 调回包上限 / 武装故障 / 复位 |

数据卷 `switch-inventory-web-data` 挂载到 Web 容器 `/data`，持久化最近一次成功盘点快照。

Compose 起来后，也可以在宿主机直接跑端到端核验脚本（仅用 Python 标准库）：

```bash
python3 tests/verify_scenarios.py --base-url http://localhost:8080
# 预期：核验结果 PASS=28  FAIL=0（脚本会自动复位样例代理并跑完 A/B/C/D 四场景）
```

**建议的页面试跑路径：**

1. 打开 http://localhost:8080 ，右上状态 pill 应为「样例交换机在线 · boots=1」；
2. 把「样例回包大小上限」改成 **200**，点「应用上限」（或直接点「开始盘点」，输入框的值会随盘点一起下发）；
   → 盘点成功，「本轮请求数」约 23、tooBig=3，`ifName` 列缩尺路径 `10→5→2`、`ifOperStatus` 列 `10→5`；
   表格 25 个 ifIndex，其中 `ifIndex 24` 状态为「未知」、`ifIndex 25` 端口名为「未知」（样例表故意保留的缺项）；
3. 勾选「模拟翻页时重启换表」（上限保持 1400），再点「开始盘点」；
   → 红色/琥珀色横幅报告 `snmpEngineBoots 由 1 变为 2`，页面保留上一轮 25 行快照并打上
   「当前展示：上次成功盘点（已过时）」标签；右侧代理状态可见 boots=2、表代际=1、端口表换成 16 行的
   `TenGigabitEthernet1/0/*`；
4. 把上限改成 **58** 再盘点 → 报「最小请求仍收到 tooBig」（缩尺路径 `10→5→2→1`），旧快照仍保留；
5. 勾选「模拟样例超时（丢包）」盘点 → 约 2 秒后报超时，旧快照仍保留；
6. 点左侧「恢复样例基线（复位）」可把代理恢复为 boots=1、25 行基线表、上限 1400。

---

## 2. 无 Docker 环境的本地直跑（本仓库实测方式）

本交付环境没有安装/运行 Docker（无 `docker` CLI、无 daemon），因此实测是用与容器
**完全相同的代码和启动命令**、以本机 Python 3.11 直接跑两个进程完成的；Compose YAML
已通过解析校验，两个 Dockerfile 的启动命令与本地直跑一致。

```bash
# 1) 安装依赖（或用 venv）
python3 -m pip install --user -r app/requirements.txt

# 2) 启动样例代理(udp/1161, 控制面 tcp/19090) + FastAPI(127.0.0.1:8000)
scripts/run_local.sh

# 3) 端到端核验（28 条断言，约 10 秒）
python3 tests/verify_scenarios.py --base-url http://127.0.0.1:8000

# 4) 停止
scripts/stop_local.sh
```

本地模式与 Compose 的差异仅在端口/地址：Web 经 `127.0.0.1:1161` 访问 SNMP、
经 `http://127.0.0.1:19090` 访问控制面，`SNMP_TIMEOUT=1.5`。

---

## 3. 目录结构

```
/workspace
├── docker-compose.yml              # 网页 + 样例交换机 一键编排（健康检查/数据卷/端口映射）
├── README.md                       # 本文件：功能、实测结果、遗留事项
├── app/                            # ===== FastAPI 网管盘点页 =====
│   ├── Dockerfile
│   ├── requirements.txt            # pysnmp 4.4.12 / pyasn1 0.5.1 / fastapi / uvicorn（与实测同版本）
│   ├── main.py                     # FastAPI：页面、/api/inventory/run、状态保留、控制面代理、快照持久化
│   ├── snmp_poller.py              # PySNMP 客户端：GETBULK 翻页、tooBig 缩尺续读、boots 闸门、ifIndex 对齐
│   └── static/index.html           # 盘点页（原生 JS，无构建步骤）：控制、本轮请求数、明细表、过滤、状态横幅
├── snmp-agent/                     # ===== 本地样例交换机 =====
│   ├── Dockerfile                  # python:3.11-slim，仅用标准库
│   └── sample_switch.py            # 手写 BER 的 SNMPv2c GET/GETBULK 代理 + HTTP 故障注入控制面
├── tests/
│   ├── verify_scenarios.py         # 四场景 E2E 核验（标准库 urllib，走真实 HTTP 链路，28 条断言）
│   └── results/                    # 实测日志（verify-scenarios.log / jsdom-smoke.log）
└── scripts/
    ├── run_local.sh                # 无 Docker 时本地起两个进程并等待就绪
    └── stop_local.sh
```

---

## 4. 关键实现说明

### 4.1 一轮盘点的状态机（`app/snmp_poller.py`）

1. 建一个 `SnmpSession`（整轮复用一个 `SnmpEngine` 与 `UdpTransportTarget`，
   `timeout` 由 `SNMP_TIMEOUT` 配置、`retries=0`，保证每个请求只发一次、计数精确）；
2. `GET snmpEngineBoots.0` → `boots_start`（计入请求数）；
3. 翻 `ifName` 列、再翻 `ifOperStatus` 列（每列独立维护游标与 `max-repetitions`）；
4. 两列完成后再 `GET snmpEngineBoots.0` → `boots_end`；
5. `boots_end == boots_start` 才返回 `ok=True` 与对齐后的行；否则返回
   `error_kind="restart"`，整轮数据作废。

**请求计数**：每发出一个 SNMP 请求（两次 boots GET + 每个 GETBULK，包括 tooBig 后的
重发）都累加；失败的请求在发出前即计数。实测客户端计数与样例代理侧
`snmp_requests_total` 完全一致（场景 A 两边都是 23）。

> PySNMP 4.4 的 `hlapi.bulkCmd` 是「漫游生成器」：一个响应里的多个 varbind 会被拆成
> 多次 `yield`，继续 `next` 还会自动翻下一页。代码用 `maxCalls=1` 限定每个生成器只处理
> 一个网络响应并排空全部绑定，因此一次 `session.bulk()` 严格对应一个 GETBULK 请求，
> 游标、缩尺、计数全部可控。

### 4.2 tooBig 缩尺与断点续读

- 初始 `max-repetitions=10`（`SNMP_INITIAL_REPS` 可调）；
- 收到 `error-status=1 (tooBig)`：`reps = max(1, reps // 2)`（10→5→2→1），
  **游标 `cursor` 不变**，用缩小后的请求从上次成功读到的 OID 之后继续；
- `reps==1` 仍收到 tooBig → 抛 `toobig_min`，原因明确提示「回包上限过低，单个变量绑定
  都装不下」；
- 翻页终止条件：本页出现列前缀之外的 OID（GETBULK 一次取多个后继、越过列尾）、
  空绑定、或游标不推进（防御死循环，上限 2000 页）。

### 4.3 对齐与「未知」

以 OID 末段 `ifIndex` 为键取两列并集：样例基线表含 1..25 个索引，其中
`ifIndex 24` 只有 `ifName`（缺 `ifOperStatus`）、`ifIndex 25` 只有 `ifOperStatus`
（缺 `ifName`），用于真实走通「缺项标未知」。页面用灰色「未知」徽标渲染，
「异常/未知」过滤器可筛出 4 行（7/12 为 down、24/25 缺项）。

### 4.4 失败保留与过时标记（`app/main.py`）

- `Store.last_good` 只在 `result.ok` 时替换，并原子写入 `/data/inventory_snapshot.json`
  （本地为 `.runtime-data/inventory_snapshot.json`）；
- 任何失败（`restart` / `timeout` / `toobig_min` / `snmp_error` / 控制面不可达）
  都不动 `last_good`，最近一轮尝试写入 `last_run`；`GET /api/state` 据此返回
  `status = fresh | stale | empty`；
- 页面在 stale 时显示琥珀色横幅与「当前展示：上次成功盘点（已过时）」标签，表格继续
  展示旧快照，并注明旧快照时间与 run_id；
- 同一时刻只允许一轮盘点（`threading.Lock` 非阻塞获取，并发返回 409）；
- 每轮结束的 `finally`  best-effort 清理代理侧一次性故障武装/丢包，避免影响下一轮。

### 4.5 样例交换机与故障注入（`snmp-agent/sample_switch.py`）

纯 Python 标准库实现 BER/SNMPv2c（GET / GETBULK，含 GETNEXT 兜底），维护有序 OID 视图：

- 基线表：boots=1、generation=0、25 个 ifIndex（`GigabitEthernet0/1..24`，
  7/12 为 `down`；24 缺 oper、25 缺 name）；
- **回包上限** `max_response_bytes`（默认 1400，控制面可改 32..65535）：
  编码后的完整响应超长即回 `tooBig`（空 varbind），模拟交换机自身的回包大小限制；
- **重启换表武装** `POST /control/arm-restart {"on_bulk": 2}`：第 N 个 GETBULK
  到达时、构造回包之前执行 `boots += 1`、`generation += 1`、整表换成 16 行
  `TenGigabitEthernet1/0/*`（本页即来自新表，形成真实的跨代际混读）；
- **超时注入** `POST /control/fault {"mode":"blackhole","seconds":N}`：窗口期内
  丢弃所有 SNMP 报文并计数；
- `POST /control/reset` 恢复基线；`GET /control/state` 输出 boots/代际/计数/最近事件，
  页面左下「样例代理」卡片直接展示。

---

## 5. 实测结果（真实运行记录）

测试时间：2026-12-03；环境：Linux x86_64、Python 3.11.2、PySNMP 4.4.12、
FastAPI 0.165.1、Uvicorn 0.55.0。所有测试均经过 **浏览器同构的 HTTP API →
FastAPI → PySNMP → UDP 样例代理** 全链路。

### 5.1 四场景 E2E：`tests/verify_scenarios.py`

完整日志：[`tests/results/verify-scenarios.log`](tests/results/verify-scenarios.log)
（同一套脚本在开发过程中与最终代码上共跑 4 次，每次均 `PASS=28 FAIL=0`；
归档日志为最后一次、针对最终代码的运行）。最终一次关键数据：

| 场景 | 操作 | 结果 |
|---|---|---|
| **A 限长续读** | `cap_bytes=200` | ✅ 成功，耗时 0.50s；**本轮 23 个请求**（2 GET + 21 GETBULK），tooBig=3；ifName 15 个 GETBULK、2 次 tooBig、缩尺 `10→5→2`、读到 24 个名称；ifOper 6 个 GETBULK、1 次 tooBig、缩尺 `10→5`、读到 24 个状态；对齐 25 个 ifIndex；7/12=down；24 缺状态、25 缺名称均标未知；boots 1→1。客户端请求数与代理计数 **23=23** |
| **B 中途重启换表** | 先成功基线，再 `simulate_restart=true`（第 2 个 GETBULK 触发） | ✅ 正确失败：`error_kind=restart`，原因含 `snmpEngineBoots 由 1 变为 2`；本轮 6 请求、boots 1→2；代理侧确认 boots=2、generation=1、表规模 16、restart_count=1；`/api/state` 为 `stale`，保留的快照 run_id 与基线一致（25 行） |
| **C 最小请求仍 tooBig** | `cap_bytes=58` | ✅ 正确失败：`error_kind=toobig_min`；ifName 4 个 GETBULK **全部 tooBig**，缩尺路径 `10→5→2→1`；全轮 5 请求；旧快照仍保留且状态 stale |
| **D 超时** | `simulate_timeout=true`（代理丢包 8s，客户端 timeout=1.5s、retries=0） | ✅ 正确失败：`error_kind=timeout`，2.02s 返回；代理 `dropped_total=1`；旧快照保留 |

脚本断言覆盖 HTTP 状态、成功/失败语义、错误类别与文案、请求数下限、缩尺路径、
对齐数据正确性、缺项标记、stale 状态、保留快照 run_id、代理侧状态交叉核对，共 28 条。

### 5.2 页面交互 DOM 冒烟（jsdom 执行真实 `index.html` 脚本）

日志：[`tests/results/jsdom-smoke.log`](tests/results/jsdom-smoke.log)
（测试脚手架在 `/tmp` 临时目录，不属于交付物）。用 jsdom 加载真实页面、把 `fetch`
代理到本机运行中的 FastAPI，真实点击「应用上限」「开始盘点」等按钮，**21 项断言全部
通过**，包括：代理 pill 在线、25 行渲染、24/25 的「未知」徽标、cap=200 盘点后
`本轮请求数=23 / tooBig=3 / 缩尺路径 10→5、5→2`、重启勾选高亮与取消、重启横幅
（stale + boots 1→2 + 保留提示）、过时标签、表格仍 25 行、过滤器「异常/未知=4 行」
「仅 up=22 行」。内嵌 JS 另经 `node --check` 语法校验。

### 5.3 交付前核对

- `python3 -m py_compile` 全部 Python 文件通过；`docker-compose.yml` YAML 解析通过，
  含 `snmp-agent`、`web` 两服务与 `web-data` 卷；
- 前端内嵌脚本 `node --check` 通过；
- E2E 套件共跑 4 次（含最终代码），每次均 28/28；UI 冒烟在最终页面/接口上 21/21；
- 另用一个指向不存在控制面（端口 19999）的临时 Web 实例验证装配失败路径：
  `POST /api/inventory/run` 返回 HTTP 502 与 `error_kind=control_unreachable` 的
  结构化 JSON（不会因错误响应包装产生 500）；
- 服务日志无 `Traceback`/清理失败；测试后已复位代理并跑过一次干净盘点（status=fresh）。

---

## 6. 遗留事项与已知限制

1. **本沙箱无 Docker**（无 `docker`/`dockerd`，且无 root/sudo 安装），因此没有在本机
   真正执行 `docker compose up --build`；Compose 与 Dockerfile 已做 YAML/语法核对，
   且容器内执行的命令（`python /app/sample_switch.py`、`uvicorn main:app`）与本地
   实测进程一致。**在有 Docker 的环境请先跑 `docker compose up --build` 做最终验收**，
   预期页面 `http://localhost:8080`、代理健康检查通过。
2. 样例交换机是**手写标准库 SNMPv2c 代理**而非 PySNMP agent——这是为了确定性地实现
   「回包字节上限→tooBig」「第 N 个 GETBULK 中途重启换表」「丢包超时」三类注入；
   管理端客户端严格使用 PySNMP。代理仅实现 GET/GETBULK（GETNEXT 兜底）与本场景 OID，
   不含完整 MIB、SET、Trap 与 SNMPv3。
3. 固定 community `public`、无认证加密，仅用于本地样例与教学/验收。
4. 盘点状态为单进程内存 + 单文件 JSON 快照；`uvicorn` 单 worker、进程内互斥锁，
   不适合多副本/多 worker 部署（如需可把锁与存储换成 Redis/DB）。
5. 超时与初始批大小可经环境变量 `SNMP_TIMEOUT`（Compose 默认 2.0s）、
   `SNMP_INITIAL_REPS`（默认 10）调整；真实交换机上建议按 MTU/名字长度调小初始 reps。
6. 重启模拟是**确定性夹具**（第 2 个 GETBULK 触发 boots+1 与换表），不等同真实设备
   重启时序；页面未做真实浏览器截图/视觉回归，交互逻辑由 jsdom 全量执行验证。
7. 按约定未执行 git commit；全部交付改动保留在工作区，可用 `git status` /
   `git diff` 核对。
