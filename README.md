# 接入交换机端口盘点 + 割接时刻核验（FastAPI + PySNMP SNMPv2c）

检修完接入交换机后，网管在盘点页点击「开始盘点」，后端通过 **PySNMP** 向随仓库附带的
**本地样例交换机**（SNMPv2c 代理）发送 **GETBULK**，按 `ifIndex` 对齐
`ifName`（`1.3.6.1.2.1.31.1.1.1.1`）与 `ifOperStatus`（`1.3.6.1.2.1.2.2.1.8`），
缺项显示「未知」。

**割接结束后的时刻核验（本次新增）**：在盘点页端口表第一列勾选多个端口，填写
**割接时刻**与**最长等待时间**，后端对每个所选端口用**同一个 SNMP GET** 同包读取
`snmpEngineBoots`、`sysUpTime` 与本包各端口的 `ifLastChange`
（`1.3.6.1.2.1.2.2.1.9.<ifIndex>`），用客户端发包/收包墙钟推算最近一次链路变化的
时间范围：**只有整个范围落在割接时刻一侧才判「割接前/割接后」**；割接时刻落在范围内
就自动补查，超过最长等待仍无法判定则说明原因；只有**同一次启动且 ifLastChange 未变**
的读数才能合用取交集缩窄范围；补查发现**重启**或**端口再次变动**，受影响的原事件标为
**「无法核实」**；`ifLastChange=0`（无变化记录）的口不判前后；回包受限时多口批次
自动降级为单口 GET，缺项/超时只影响对应口，不抹掉其它口已核实的结果。样例代理可调
**首查回包延迟**，并能在补查时让**指定的一个端口再次变动**。网页逐口列出结论、
时间范围与本次 GET 次数。

盘点侧既有能力保持不变：

- 收到 `tooBig` 自动把 `max-repetitions` 减半，**每一列都从上次读到的游标继续翻页**；
- 只有两列全部读完、且轮次前后 `snmpEngineBoots` 不变，才用本轮结果更新盘点；
- 遇到**中途重启换表**、**超时**、或 **max-repetitions=1 仍收到 tooBig**，
  页面报出原因，**保留上一次成功盘点并标记为「过时」**；
- 页面显示**本轮请求数**（以及 tooBig 次数、各列缩尺路径、boots 变化）；
- 页面可调**样例回包大小上限**，并可勾选**模拟翻页时重启换表**、**模拟超时丢包**；
- `docker compose up --build` 一键启动网页与样例。

---

## 1. 快速开始（Docker Compose，推荐交付方式）

```bash
cd /workspace
docker compose up --build        # 后台运行可加 -d
# 浏览器打开 http://localhost:8080
```

| 服务 | 容器内 | 宿主机映射 | 说明 |
|---|---|---|---|
| `web`（FastAPI + PySNMP） | tcp/8000 | **http://localhost:8080** | 盘点页 + 割接核验页与 API |
| `snmp-agent`（样例交换机） | udp/161 | udp/**16101** | SNMPv2c，community=`public`，可用宿主机 snmpwalk 排障 |
| `snmp-agent` 控制面 | tcp/9090 | http://**localhost:19090** | 调回包上限 / 首查延迟 / 武装故障与再变 / 复位 |

数据卷 `switch-inventory-web-data` 挂载到 Web 容器 `/data`，持久化最近一次成功盘点快照。

Compose 起来后，可在宿主机直接跑两套端到端核验脚本（仅用 Python 标准库 + 本机 Python）：

```bash
python3 tests/verify_scenarios.py  --base-url http://localhost:8080
# 盘点四场景：预期 PASS=28 FAIL=0
python3 tests/verify_cutover.py    --base-url http://localhost:8080
# 割接核验 S0..S9：预期 PASS=63 FAIL=0（默认首查延迟 800ms，兼容 Compose 的 SNMP_TIMEOUT=2.0）
```

**建议的页面试跑路径（盘点）：**

1. 打开 http://localhost:8080 ，右上状态 pill 应为「样例交换机在线 · boots=1」；
2. 把「样例回包大小上限」改成 **200**，点「应用上限」（或直接点「开始盘点」，输入框的值会随盘点一起下发）；
   → 盘点成功，「本轮请求数」约 23、tooBig=3，`ifName` 列缩尺路径 `10→5→2`、`ifOperStatus` 列 `10→5`；
   表格 25 个 ifIndex，其中 `ifIndex 24` 状态为「未知」、`ifIndex 25` 端口名为「未知」；
3. 勾选「模拟翻页时重启换表」（上限保持 1400），再点「开始盘点」；
   → 横幅报告 `snmpEngineBoots 由 1 变为 2`，页面保留上一轮 25 行快照并打「已过时」标签；
4. 把上限改成 **58** 再盘点 → 报「最小请求仍收到 tooBig」（缩尺 `10→5→2→1`），旧快照仍保留；
5. 勾选「模拟样例超时（丢包）」盘点 → 约 2 秒后报超时，旧快照仍保留；
6. 点「恢复样例基线（复位）」恢复 boots=1、25 行基线表、上限 1400 与割接时间线。

**建议的页面试跑路径（割接核验）：**

1. 先做一次成功盘点（让端口表与「再变端口」下拉有 25 个端口；不盘点也能按 ifIndex 直接核验，端口名显示为 ifIndex）；
2. 在端口表第一列勾选 `1、13、25`（或点表头全选）；
3. 割接卡片点「**填入样例时刻**」（不勾再变、延迟为 0 时填入时间线前/后组之间的建议时刻
   `锚点-45s`），最长等待保持 8s，点「开始割接核验」；
   → 结果表：`1`=**割接前**、`13`=**割接后**、`25`=**无变化记录**；统计卡「本次 GET 次数=1」；
4. 勾选「补查时让一个端口再次变动」（下拉保持 `13`，勾选后延迟自动填 1200ms），
   再点「填入样例时刻」（会按 `端口13 变化时刻 − 延迟/2` 填入保证触发补查的 T），
   只勾选端口 `13` 后运行；
   → 端口 13 徽标为「**无法核实**」，原因给出 `ifLastChange 27000 → 新值`；
   左侧样例代理卡片与事件流可见 `*** SIMULATED RE-FLAP port 13 ...`；本次 GET=2；
5. 也可把「首查回包延迟」设 800~1500ms、不勾再变，对 `13` 运行并点「填入样例时刻」，
   可看到首查宽区间（约 0.8~1.6s）跨 T、补查后合用区间缩到毫秒级并给出前/后结论。

---

## 2. 割接时刻核验（本次新增）

### 2.1 逐口结论状态

| 状态码 | 页面徽标 | 含义 |
|---|---|---|
| `before` | 割接前（绿） | 合用后的整个变化时间范围 `hi < T` |
| `after` | 割接后（蓝） | 合用后的整个变化时间范围 `lo > T` |
| `undetermined` | 无法判定（琥珀） | T 始终落在合用区间内，或超过最长等待仍无法移到一侧；原因中给出区间、读数次数与等待情况 |
| `unverifiable` | 无法核实（红） | 补查发现 `snmpEngineBoots` 变化（重启）或该口 `ifLastChange` 变化（端口又变）；**受影响的原事件**不可与新读数合用 |
| `no_record` | 无变化记录（灰） | 读到 `ifLastChange=0`，按规则不判前后 |
| `query_failed` | 查询失败（红灰） | 该口超时 / 回包缺项且重试无果 / 单口最小包仍 tooBig；只影响该口 |
| `straddle`/`pending` | （内部工作态） | 跨 T 待补查 / 尚未取到读数，定稿时转为上述终态 |

### 2.2 变化时间范围的推算（与题目公式一致）

每个核验 GET 在同一报文里携带：

- `snmpEngineBoots.0`（`1.3.6.1.6.3.10.2.1.6.0`，INTEGER）
- `sysUpTime.0`（`1.3.6.1.2.1.1.3.0`，**TimeTicks，单位 1/100 秒**）
- `ifLastChange.<i>`（`1.3.6.1.2.1.2.2.1.9.<i>`，TimeTicks，与 sysUpTime 同一启动时钟）

管理端在一次 PySNMP `getCmd` 调用前后取墙钟 `t_send`、`t_recv`（包住整个收发过程，
比真实 UDP 发包/收包略宽，是**保守包络**）。设回包中 `sysUpTime=U`、`ifLastChange=L`
（均为 cs），则最近一次链路变化比 sysUpTime 采样点早 `age=(U-L)/100` 秒；
sysUpTime 采样瞬间落在 `[t_send, t_recv]` 内，故本次读数给出的变化时间范围为

```
lo = t_send - (U - L) / 100
hi = t_recv - (U - L) / 100
```

区间宽度≈本次 GET 的往返包络（含样例注入的首查延迟与 PySNMP 冷启动）。
判定严格按题意：`hi < T` 判前、`lo > T` 判后，否则（T 落在闭区间内，含边界）进入补查。

### 2.3 补查、合用缩窄与异常标记

- **首查**把所有勾选端口放进一个 GET（「本包所查端口」）；
- 首查后逐口计算：单侧即定稿；跨 T 的口进入补查队列；
- 补查每轮把所有待查口打包成一个 GET；每轮之间等待 `CUTOVER_POLL_INTERVAL`
  （默认 0.2s），整个补查阶段受 `max_wait_seconds` 约束（API 上限 60s，页面默认 8s）；
- 新读数只有在 **boots 与该口基线相同且 ifLastChange 与基线相同** 时才与原读数合用：
  同一真实事件必须同时落在所有区间内，合用范围取所有区间的交集
  `[max(lo_i), min(hi_i)]`，逐轮缩窄；
- 若交集因 TimeTicks 1cs 量化与毫秒级包络噪声出现空/退化，退回最窄一次读数区间，
  保证合用结果非空（实测暖补查区间可窄到 2~6ms）；
- 补查报文里某口 boots 变化 → 该口 `unverifiable(kind=reboot)`；
  同 boots 但 `ifLastChange` 变化 → 该口 `unverifiable(kind=port_reflap)`，
  响应中保留 `baseline_lc_cs / observed_lc_cs / baseline_range / at_seq`；
- 超过最长等待仍跨 T → `undetermined`，原因文本列出首查宽度、合用宽度、轮数、
  最终区间与 T；
- 已定稿的口不会再被后续报文重查，因此任何后发失败都不可能抹掉其它口的结论。

### 2.4 限长降级、缺项与超时的逐口隔离

- 多口批次收到 `tooBig`（error-status=1）或传输级失败（超时/网络）/其它 SNMP 错误时，
  自动把该组**拆成单口**逐个重发（每个单口包仍含 boots+sysUpTime+一个 ifLastChange）；
  只要单口包能装下（样例默认上限 1400、单口响应约 78 字节；6 口批次约 171 字节，
  cap=120 时批次 tooBig、单口全部成功），核验继续；
- 单口包仍 tooBig → 该口 `query_failed(toobig_single)`；单口超时 → 记录最后错误并在
  等待窗口内随补查重试，窗口耗尽则 `query_failed(timeout)`；
- 回包缺少某个 `ifLastChange.<i>` 绑定 → 计 `missing_item_count`、给该口加告警并在
  后续轮次以单口补查（样例有 `arm-omit-lc` 注入可确定性复现）；
- **GET 计数**：每发出一个 GET（含 tooBig 批次、降级单口、补查包）`get_count` 加一，
  与样例代理侧 `get_requests_total` 可按轮对账（E2E 中多场景两边完全相等）。

### 2.5 样例交换机的割接时间线与新注入

`snmp-agent/sample_switch.py` 仍为纯标准库 BER/SNMPv2c 代理，本次新增：

- MIB 对象 `sysUpTime.0`（tag `0x43` TimeTicks）与
  `ifLastChange.<i>`（`...2.2.1.9.<i>`，TimeTicks），进入有序 OID 视图，
  因此既有 GETBULK 翻页会自然越过新列（实测盘点请求数/缩尺路径不变，28/28 回归）；
- 每次 `reset`（或进程启动）以当前时刻为**时间线锚点**、并把时钟纪元假装设在
  300s 前，按固定偏移给 25 个口写 `ifLastChange` 刻度（`/control/state` 的
  `cutover` 块给出每口 `last_change_cs / last_change_epoch` 与
  `suggested_cutover_epoch`）：

| 端口 | 最近变化相对锚点 | 对建议 T=锚点−45s |
|---|---|---|
| 1..12 | −60s … −170s（每口 −10s） | 全部**割接前**（最近的 1 号也早 15s） |
| 13..23 | −30s … −10s（每口 +2s） | 全部**割接后**（最旧的 13 号也晚 15s） |
| 24 | −15s | 割接后 |
| 25 | `ifLastChange=0` | **无变化记录，不判前后** |

- 新增控制面端点：

| 端点 | 作用 |
|---|---|
| `POST /control/arm-first-delay {"delay_ms":800}` | 一次性：下一个 GET 在采样 sysUpTime **之前**等待指定毫秒（0..4000），把首查区间向变化时刻之前展宽以稳定触发补查；实测 D=800 时首查区间宽约 0.8~1.2s（含新引擎冷启动），D=1200 约 1.6s |
| `POST /control/arm-refap {"if_index":13,"on_get":2}` | 一次性：第 N 个 GET 处理时、构造回包前把目标口 `ifLastChange` 刷为当前 uptime 并翻转 ifOperStatus（up↔down），记录 `refap_fired`；命中的那个回包本身即携带新值 |
| `POST /control/arm-restart-get {"on_get":2}` | 一次性：第 N 个 GET 时执行 boots+1、换 16 行 `TenGigabitEthernet1/0/*` 表并重置时钟/时间线（割接补查重启场景；既有 `arm-restart` 仍按 GETBULK 计数，供盘点场景） |
| `POST /control/arm-omit-lc {"if_index":2}` | 一次性：下一个 GET 响应中省略指定口的 ifLastChange 绑定（缺项韧性测试） |
| `POST /control/disarm` | 清除全部一次性武装（重启/GET 重启/再变/缺项/首查延迟）；Web 每轮结束的 finally 自动调用 |
| `GET /control/state` | 新增 `first_delay_armed/first_delay_ms`、`refap_armed/refap_if_index/refap_on_get/gets_since_arm/refap_fired`、`restart_get_armed/trigger_on_get/gets_since_restart_arm` 与 `cutover{clock,timeline_anchor_epoch,suggested_cutover_epoch,ports}` |

### 2.6 Web API

`POST /api/cutover/run`（与盘点共用进程内 `run_lock`，同一时刻只允许一轮
盘点/核验，并发返回 409；控制面装配失败返回 502 结构化 JSON；入参非法 422/400）：

```json
{
  "indices": [1, 13, 25],
  "cutover_at": "2026-12-04T00:44:38",
  "max_wait_seconds": 8,
  "first_delay_ms": 0,
  "cap_bytes": 1400,
  "refap_if_index": null,
  "refap_on_get": 2,
  "restart_on_get": null,
  "omit_lc_index": null,
  "simulate_timeout": false,
  "blackhole_seconds": 3.0
}
```

`cutover_at` 接受 epoch 秒数字、ISO 字符串或 `YYYY-MM-DD HH:MM:SS`；
naive 时间按 Web 进程本机时区解释。业务上每口的成败都在
`run.result.ports[]` 中返回（HTTP 200，`run.ok=true` 表示核验流程完成）：

```json
{
  "run_id": "…", "kind": "cutover", "elapsed_ms": 1660,
  "request": {"indices": [13], "cutover_at_epoch": 1796345…, "first_delay_ms": 1200,
               "refap_if_index": 13, …},
  "setup_notes": ["已武装首查回包延迟 1200ms…", "已武装补查再变…"],
  "result": {
    "get_count": 2, "toobig_count": 0, "fallback_groups": 0,
    "missing_item_count": 0, "supplement_rounds": 1, "deadline_exceeded": false,
    "counts": {"before": 0, "after": 0, "unverifiable": 1, "no_record": 0,
               "undetermined": 0, "query_failed": 0},
    "ports": [{
      "if_index": 13, "if_name": "GigabitEthernet0/13", "status": "unverifiable",
      "reason": "补查 GET seq=2 发现…ifLastChange 由 27000 变为 30212…",
      "range_lo": null, "range_hi": null,
      "first_range": {"lo": …, "hi": …},
      "reading_count": 1, "packet_count": 2,
      "baseline_boots": 1, "baseline_lc_cs": 27000,
      "change_detected": {"kind": "port_reflap", "baseline_lc_cs": 27000,
                          "observed_lc_cs": 30212, "at_seq": 2, …},
      "warnings": [], "readings": [ { "seq":1, "t_send":…, "t_recv":…,
          "boots":1, "uptime_cs":…, "lc_cs":27000, "lo":…, "hi":…, "rtt_ms":1597 } ]
    }]
  }
}
```

最近一轮割接结果保存在内存 `STORE.last_cutover`，`GET /api/state` 新增
`last_cutover` 字段，页面每 5s 轮询时会恢复展示。

### 2.7 页面（`app/static/index.html`，原生 JS 无构建）

- 端口盘点表新增首列勾选框（青色 accent）与表头全选/半选框；选择集合 `cutSel`
  在 5s 状态重渲染与筛选切换后保持；工具栏计数同步显示「割接已选 N」；
- 左栏新增「② 割接时刻核验」卡片：割接时刻 `datetime-local(step=1)`、
  最长等待（秒）、首查延迟（ms）、「补查时让一个端口再次变动」勾选 + 端口下拉
  （由最近盘点快照填充 25 项，默认 13；勾选时延迟自动建议 1200ms）、
  「填入样例时刻」按钮；
- 右栏新增「⑥ 割接核验结果」卡片：5 个统计卡（本次 GET 次数 / 割接前 / 割接后 /
  无法核实 / 未判定·无记录·失败）、逐口表（端口名、彩色结论徽标、合用时间范围
  含起止毫秒与区间宽/读数次数/T 标记、读数次数与 GET 包数、原因与检出明细/告警）、
  run 元信息；无法核实行红底、无法判定行琥珀底；
- 「样例代理」卡片新增首查延迟/再变/GET 重启武装状态与最近一次再变注入事件。

### 2.8 端到端核验脚本 `tests/verify_cutover.py`（仅标准库）

```bash
python3 tests/verify_cutover.py --base-url http://127.0.0.1:8000
# 或 Compose：--base-url http://localhost:8080
```

脚本自动复位样例代理、先跑一次基线盘点，然后依次执行 S0..S9，共 **63 条断言**，
日志归档于 [`tests/results/verify-cutover.log`](tests/results/verify-cutover.log)：

| 场景 | 构造 | 关键断言与实测 |
|---|---|---|
| S0 | 首页含割接入口；基线盘点 25 行 | ✅ |
| S1 正常核验 | 选 1/2/3、13/14/15、25，T=建议时刻，无延迟 | 1 个 GET 同包 7 口；`before=3 after=3 no_record=1`；各口区间整体在 T 一侧且包住代理设计变化时刻、lc 与代理时间线一致；25 口 `ifLastChange=0` 不判；客户端 GET=1 与代理 `get_requests_total=1` 对账 |
| S2 补查缩窄 | 单口 13，D=800，T=ce−D/2 | GET=2、补查 1 轮、2 次读数 boots/lc 相同；首查区间宽 1223ms 且跨 T，合用交集宽 **5.4ms**，判割接后且包住真实 ce；代理计数=2 |
| **S3 补查时单口再变（必测）** | 选 [13,1,2,3]，D=800，武装 13 在第 2 个 GET 再变 | 端口 13 `unverifiable/port_reflap`，`27000→30144`（代理侧一致、oper 1→2、boots 仍 1）；1/2/3 仍 `before`（距 T 约 29.6/39.6/49.6s）；GET=2 对账 |
| S3b 补查时重启 | 武装第 2 个 GET 重启 | 13 `unverifiable/reboot 1→2`；1/2 仍 before；代理 boots=2、generation=1、表 16 行 |
| S4 等待耗尽 | 单口 13，D=800，`max_wait=0.2` | 首查返回时预算已过：0 轮补查、`undetermined`、`deadline_exceeded=true`，原因含区间/T/最长等待；wall 1.15s |
| S5 限长降级 | 6 口，`cap_bytes=120` | 批次 171B>120 收 tooBig → 6 个单口（78B）成功；**GET=7**（1 批次+6 单口）、toobig=1、fallback=1；6 口结论全对；代理 gets=7/toobig=1 |
| S6 缺项 | 武装省略 `ifLastChange.2` | `missing_item_count=1`；批次中 1/3 照常判定；端口 2 告警并在补查单口成功；GET=2 |
| S7 超时隔离/恢复 | 单口 7 + blackhole 2s，`max_wait=0` | 该口 `query_failed`（原因含超时），代理 `dropped=1`；复位后同口立即判 before |
| S8 入参校验 | 空 indices / 非法时间 | 422 / 400 结构化错误 |
| S9 状态收尾 | `/api/state` | `last_cutover` 存在、代理复位 boots=1；脚本最后跑一次干净盘点 |

页面交互另用 jsdom 加载**真实 `index.html`**、把 `fetch` 代理到本机 FastAPI
做了 19 项 DOM 冒烟（真实点击/勾选），日志
[`tests/results/jsdom-smoke-cutover.log`](tests/results/jsdom-smoke-cutover.log)：
25 行勾选框、下拉 25 项默认 13、勾选计数、正常核验三结论与统计卡（GET=1）、
时间范围单元格、表头全选 25/清空、异常过滤器仍 4 行、勾选再变自动填 1200ms、
真实点击跑完再变流程后徽标「无法核实」、统计 GET=2/无法核实=1、横幅与代理卡片
再变事件、勾选自动复位，**19/19 通过**；内嵌脚本经 `node --check` 语法校验。

> 核验过程中实测发现并修复了一个真实缺陷：初版割接引擎复用进程级共享 PySNMP
> `SnmpEngine`（同步 hlapi 基于 asyncore 分发器），在 FastAPI 多工作线程的
> 跨请求复用下，`D=1200 + 单口 + 补查再变` 路径会丢失首查读数、把补查的新值
> 当成基线（页面表现为该口误判「割接后」而非「无法核实」）。修复为**每轮核验
> 新建引擎、轮内复用**（与 `snmp_poller` 盘点会话同一模式），修复后该配方连续
> 复现均正确（首查旧 lc=27000 入基线、GET#2 检出 `27000→新值`），63/63 与
> 19/19 全部通过。

---

## 3. 无 Docker 环境的本地直跑（本仓库实测方式）

本交付环境没有安装/运行 Docker（无 `docker` CLI、无 daemon，且无 root 安装），因此实测是用与容器
**完全相同的代码和启动命令**、以本机 Python 3.11 直接跑两个进程完成的；Compose YAML
已通过解析校验，两个 Dockerfile 的启动命令与本地直跑一致（Web Dockerfile 的
`COPY` 已包含新增的 `cutover.py`）。

```bash
# 1) 安装依赖（本环境 Python 无 pip，先用 get-pip.py 引导：
#    curl -fsSL https://bootstrap.pypa.io/get-pip.py -o /tmp/get-pip.py
#    python3 /tmp/get-pip.py --user --break-system-packages
#    然后）
python3 -m pip install --user --break-system-packages -r app/requirements.txt

# 2) 启动样例代理(udp/127.0.0.1:1161, 控制面 http://127.0.0.1:19090)
#    + FastAPI(127.0.0.1:8000)
scripts/run_local.sh                 # 可用 SNMP_TIMEOUT=2.0 scripts/run_local.sh 覆盖默认 1.5

# 3) 两套端到端核验
python3 tests/verify_scenarios.py --base-url http://127.0.0.1:8000   # 28/28
python3 tests/verify_cutover.py    --base-url http://127.0.0.1:8000   # 63/63

# 4) 停止
scripts/stop_local.sh
```

本地模式与 Compose 的差异仅在端口/地址：Web 经 `127.0.0.1:1161` 访问 SNMP、
经 `http://127.0.0.1:19090` 访问控制面，`SNMP_TIMEOUT` 默认 1.5s（脚本可用环境变量覆盖；
Compose 为 2.0s）。割接脚本默认 `--first-delay 800`，在两种超时下都留有余量。

---

## 4. 目录结构

```
/workspace
├── docker-compose.yml              # 网页 + 样例交换机 一键编排（健康检查/数据卷/端口映射）
├── README.md                       # 本文件：盘点 + 割接核验功能、实测结果、遗留事项
├── app/                            # ===== FastAPI 网管页 =====
│   ├── Dockerfile                  # python:3.11-slim；COPY main.py snmp_poller.py cutover.py + static
│   ├── requirements.txt            # pysnmp 4.4.12 / pyasn1 0.5.1 / fastapi / uvicorn（实测同版本）
│   ├── main.py                     # 页面、/api/inventory/run、/api/cutover/run、状态/控制代理、快照持久化
│   ├── snmp_poller.py              # 盘点客户端：GETBULK 翻页、tooBig 缩尺续读、boots 闸门、ifIndex 对齐
│   ├── cutover.py                  # 【新】割接核验引擎：同包 GET、时间区间公式、补查合用、重启/再变/缺项/限长隔离
│   └── static/index.html           # 单页（原生 JS）：盘点表勾选、割接卡片、逐口结果表、代理状态
├── snmp-agent/                     # ===== 本地样例交换机（纯标准库） =====
│   ├── Dockerfile
│   └── sample_switch.py            # 手写 BER SNMPv2c GET/GETBULK 代理 + HTTP 控制面
│                                   #  （回包上限、重启换表、首查延迟、补查再变、缺项、丢包、割接时间线）
├── tests/
│   ├── verify_scenarios.py         # 盘点四场景 E2E（标准库，28 断言）
│   ├── verify_cutover.py           # 【新】割接核验 S0..S9 E2E（标准库，63 断言）
│   └── results/
│       ├── verify-scenarios.log           # 盘点套件最终运行日志（28/28）
│       ├── verify-cutover.log             # 【新】割接套件最终运行日志（63/63）
│       ├── jsdom-smoke.log                 # 盘点页 jsdom 冒烟归档（21 项）
│       └── jsdom-smoke-cutover.log         # 【新】割接页 jsdom 冒烟（19/19）
└── scripts/
    ├── run_local.sh                # 无 Docker 时本地起两进程并等待就绪（支持 SNMP_TIMEOUT 覆盖）
    └── stop_local.sh
```

---

## 5. 关键实现说明

### 5.1 一轮盘点的状态机（`app/snmp_poller.py`）

1. 建一个 `SnmpSession`（整轮复用一个 `SnmpEngine` 与 `UdpTransportTarget`，
   `timeout` 由 `SNMP_TIMEOUT` 配置、`retries=0`，每个请求只发一次、计数精确）；
2. `GET snmpEngineBoots.0` → `boots_start`（计入请求数）；
3. 翻 `ifName` 列、再翻 `ifOperStatus` 列（每列独立游标与 `max-repetitions`）；
4. 两列完成后再 `GET snmpEngineBoots.0` → `boots_end`；
5. `boots_end == boots_start` 才返回 `ok=True` 与对齐行；否则 `error_kind="restart"` 整轮作废。

**请求计数**：每发出一个 SNMP 请求（两次 boots GET + 每个 GETBULK，含 tooBig 后重发）
都累加；失败请求在发出前即计数。实测客户端计数与样例代理 `snmp_requests_total` 一致。

> PySNMP 4.4 的 `hlapi.bulkCmd` 是「漫游生成器」：一个响应里的多个 varbind 会被拆成
> 多次 yield，继续 next 还会自动翻页。代码用 `maxCalls=1` 限定每个生成器只处理一个
> 网络响应并排空全部绑定，因此一次 `session.bulk()` 严格对应一个 GETBULK 请求。

### 5.2 tooBig 缩尺与断点续读

初始 `max-repetitions=10`；收到 tooBig（error-status=1）则 `reps=max(1,reps//2)`
（10→5→2→1），**游标不变**用缩小请求从上次成功 OID 之后继续；`reps==1` 仍 tooBig →
`toobig_min`；终止条件为本页出现列前缀之外的 OID、空绑定或游标不推进（上限 2000 页）。

### 5.3 对齐与「未知」

以 OID 末段 `ifIndex` 为键取两列并集：基线 1..25，其中 24 只有 ifName、
25 只有 ifOperStatus，用于走通缺项标未知。

### 5.4 失败保留与过时标记（`app/main.py`）

`Store.last_good` 只在成功时替换并原子写 JSON 快照；任何失败都不动旧快照；
`GET /api/state` 返回 `fresh | stale | empty`；盘点与割接共用 `run_lock`
（非阻塞，并发 409）；每轮结束的 finally best-effort 清除代理侧一次性武装/丢包。
割接结果只存内存 `last_cutover`（与 `last_run` 分开，避免污染盘点渲染）。

### 5.5 样例交换机与故障注入（`snmp-agent/sample_switch.py`）

纯标准库 BER/SNMPv2c，每报文一个处理线程、共用 UDP socket 回包；维护有序 OID 视图。
除既有 cap/重启换表/黑hole 外，新增 TimeTicks 编码、割接时间线、首查延迟、
GET 计数重启、补查再变与缺项省略四类确定性注入；所有一次性武装在 `/control/disarm`
与 `/control/reset` 后清除。

### 5.6 割接引擎要点（`app/cutover.py`）

- **一轮核验一个 `CutoverSnmpClient`（新建 SnmpEngine，轮内各 GET 复用）**：
  同步 hlapi 基于 asyncore 分发器，跨 HTTP 请求/跨 FastAPI 工作线程复用同一引擎会
  出现响应错配（实测会丢失延迟首查读数）；轮内复用则把后续 GET 压到毫秒级。
  新引擎首轮数百毫秒冷启动被 `[t_send,t_recv]` 包络保守包含，只让区间更宽、
  不会产生错误的单侧结论；
- 时间数学严格按第 2.2 节公式，墙钟用 `time.time()`（与用户割接时刻、代理时钟同一
  机器/同一内核时钟；Compose 容器共享宿主时钟），单调钟仅用于耗时与等待预算；
- 每口维护独立 `PortCheck`（读数列表、基线 boots/lc、首查区间、合用区间、告警、
  检出明细），报文级失败按组捕获并降级，终态口不再参与后续报文；
- 计数 `get_count` 在每次发送前自增，超时/tooBig 包也计数；
- 最长等待只约束补查循环；首查与降级单口总是尽力完成（每个包受 `SNMP_TIMEOUT`
  与 retries=0 约束），因此 S4 用短预算 + 长首查延迟可确定性走到「到时无法判定」。

---

## 6. 实测结果（真实运行记录）

测试环境：Linux x86_64（沙箱）、Python 3.11.2、PySNMP 4.4.12、pyasn1 0.5.1、
FastAPI 0.165.1、Uvicorn 0.55.0、Node v22.23.4（jsdom 冒烟用）。所有测试均经过
**浏览器同构的 HTTP API → FastAPI → PySNMP → UDP 样例代理** 全链路；本地以
`scripts/run_local.sh` 起两个进程（Web 127.0.0.1:8000、SNMP 127.0.0.1:1161、
控制面 127.0.0.1:19090，`SNMP_TIMEOUT=1.5`），与 Compose 容器内命令一致。

### 6.1 盘点四场景回归：`tests/verify_scenarios.py`

最终代码上重跑：**PASS=28 FAIL=0**（日志 [`tests/results/verify-scenarios.log`](tests/results/verify-scenarios.log)）。
关键数据与基线一致：场景 A cap=200 成功、**23 个请求**、tooBig=3、
ifName 缩尺 `10→5→2`（15 GETBULK/2 tooBig）、ifOper `10→5`（6 GETBULK/1 tooBig）、
25 个 ifIndex 对齐、24/25 缺项未知；B 中途重启 `boots 1→2` 正确失败并保留旧快照；
C cap=58 走到 `toobig_min`（`10→5→2→1` 全 tooBig）；D 黑hole 约 2s 报 timeout、
代理 dropped=1。新增 ifLastChange/sysUpTime OID 未改变翻页请求数与缩尺路径。

### 6.2 页面 DOM 冒烟

- 盘点页 jsdom 冒烟（基线归档 [`tests/results/jsdom-smoke.log`](tests/results/jsdom-smoke.log)）：
  21 项断言通过（25 行、未知徽标、cap=200 后请求数/缩尺、重启横幅、过滤器等）；
- **割接页 jsdom 冒烟（新）**：[`tests/results/jsdom-smoke-cutover.log`](tests/results/jsdom-smoke-cutover.log)
  **PASS=19 FAIL=0**，真实加载最终 `index.html` 并点击/勾选，覆盖正常核验三结论、
  全选/过滤、以及「勾选再变 → 真实运行 → 无法核实 + 代理事件卡片」全链路；
  内嵌脚本 `node --check` 通过。

### 6.3 割接核验 E2E：`tests/verify_cutover.py`

最终代码上运行：**PASS=63 FAIL=0**（日志 [`tests/results/verify-cutover.log`](tests/results/verify-cutover.log)）。
关键实测数据（节选）：

| 场景 | 实测结果 |
|---|---|
| S1 正常核验 | 1 个 GET 同包 7 口、耗时约 0.42~0.58s（新引擎冷启动，区间宽约 380~540ms）；1/2/3 区间上界距 T −14.99/−24.99/−34.99s 判前，13/14/15 下界距 T +14.6~+18.6s 判后；各区间均包住代理设计变化时刻且回包 lc 与 `cutover.ports` 一致；25 口 no_record；代理 gets=1 |
| S2 补查缩窄 | D=800 单口 13：首查宽 **1223ms**、相对 T 区间 `[−0.815,+0.409]` 跨 T；第 2 包暖 RTT=5ms；合用交集宽 **5.4ms**，相对真实 ce 偏差约 +4ms；结论 after；GET=2=代理计数 |
| S3 单口再变 | 首查 4 口打包（宽约 1.16s）；GET#2 触发 13 再变 `27000→30144 cs`、oper `1→2`；端口 13 `unverifiable` 且保留原首查范围/基线 lc；1/2/3 保持 before（距 T 29.6/39.6/49.6s）；代理 `refap_fired` 与计数 gets=2 一致 |
| S3b 补查重启 | 目标口 `unverifiable(reboot 1→2)`；代理 boots=2/gen=1/16 行；其它口 before |
| S4 等待耗尽 | `max_wait=0.2` + D=800：wall 1.15s 返回；0 轮补查、`undetermined`、deadline=true，原因含 `[01:02:02.130, 01:02:03.249] 仍包含 T=01:02:02.845` 与「已达到最长等待时间 0.2s」 |
| S5 限长降级 | cap=120、6 口：get=**7**（tooBig 批次 1 + 单口 6）、toobig=1、fallback=1；6 口结论全对、每口 packet_count=2；代理 gets=7、toobig_sent=1 |
| S6 缺项 | missing=1、rounds=1、get=2；端口 2 告警 `GET seq=1 回包缺少 ifLastChange.2 项` 并在补查后 before；1/3 仅 1 包即定稿 |
| S7 超时 | 黑hole 下端口 7 query_failed（timeout 文案）、dropped=1；复位后同口 before（暖区间宽 2ms） |
| S8/S9 | 空 indices→422；坏时间→400 `无法解析割接时刻…`；`/api/state.last_cutover` 存在、代理复位 boots=1 |

开发过程中该套件与 jsdom 共运行多轮；曾用它捕获并修复共享引擎跨线程错配缺陷
（见 2.8 末说明），修复后最终一轮 63/63、jsdom 19/19、盘点回归 28/28。

### 6.4 交付前核对

- `python3 -m py_compile` 全部 Python 文件通过；`node --check` 内嵌脚本通过；
  `docker-compose.yml` YAML 解析通过，含 `snmp-agent`、`web` 两服务与 `web-data` 卷；
  `app/Dockerfile` 的 COPY 已包含 `cutover.py`；
- 服务日志无 `Traceback`；每轮结束的清理与测试收尾均复位代理并跑过干净盘点；
- 按约定未执行 git commit；全部交付改动保留在工作区。

---

## 7. 遗留事项与已知限制

1. **本沙箱无 Docker**（无 `docker`/`dockerd`，无 root/sudo 安装），因此没有在本机
   真正执行 `docker compose up --build`；Compose YAML、两个 Dockerfile 与启动命令
   已做解析/语法核对，容器内执行的命令与本地实测进程一致（Web 为
   `uvicorn main:app`，代理为 `python /app/sample_switch.py`）。**在有 Docker 的
   环境请先 `docker compose up --build` 做最终验收**，预期
   http://localhost:8080 与两套脚本（`--base-url http://localhost:8080`）全绿。
2. 样例交换机是**手写标准库 SNMPv2c 代理**而非 PySNMP agent，以便确定性注入
   tooBig/重启/丢包/首查延迟/再变/缺项；管理端严格使用 PySNMP。代理仅实现
   GET/GETBULK（GETNEXT 兜底）与本场景 OID，不含完整 MIB、SET、Trap、SNMPv3。
3. 固定 community `public`、无认证加密，仅用于本地样例与教学/验收。
4. 状态为单进程内存 + 单文件盘点快照；uvicorn 单 worker、进程内互斥锁，
   不适合多副本/多 worker（割接结果 `last_cutover` 仅内存，重启后清空；盘点快照持久化）。
5. 时间范围用客户端墙钟包络与 TimeTicks 差值推算，未做客户端/代理时钟偏移校准；
   同机/同宿主容器时钟一致，且区间为保守包络（含 RTT 与冷启动），单侧判定不会因
   包络偏宽而误判；TimeTicks 1cs 量化在极暖补查（RTT 1~2ms）下可能使交集亚刻度
   退化，引擎已用「退回最窄读数区间」兜底。真实设备上建议以更大的时间余量选割接时刻。
6. 页面 `datetime-local` 为秒精度；API 与核验脚本接受毫秒/epoch，自动化场景直接传
   epoch 或带毫秒 ISO；「填入样例时刻」按当前延迟与目标口变化时刻计算，秒级输入在
   大延迟（≥1200ms）下余量充足。
7. 割接时间线是夹具：复位后以当前时刻为锚点重建（前组 1..12 旧、后组 13..23 新、
   25 无记录）；首查延迟与再变/重启/缺项均为一次性、由本轮请求武装、结束即清理，
   不等同真实设备的时序，但覆盖了题目要求的全部判定分支。
8. jsdom 冒烟脚手架（安装的 jsdom 与驱动脚本）位于 `/tmp/gsb-jsdom`、
   `/tmp/gsb-scratch`，不属于交付物；仓库内归档的是其运行日志
   `tests/results/jsdom-smoke-cutover.log`，可按基线同款方式重建。
