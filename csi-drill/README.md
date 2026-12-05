# CSI 演练：单 PVC 扩容 + 跨可用区供卷（FastAPI 模拟）

同一个进程里提供两套可独立操作的演练，共用一块 PVC 的试写接口：

1. `/pvc/*` —— **单 PVC 在线扩容**（云盘层 vs 文件系统层）。
2. `/az/*` —— **跨可用区供卷**（选区、节点调度、手动建盘/删盘、绑定）。

Swagger：<http://localhost:8000/docs>。

---

# 一、跨可用区供卷演练（`/az`）

一块 PVC 要落到两个可用区之一。**每个可用区只有一个样例节点**
（默认 `az-a`/`az-b`，节点名 `node-az-a`/`node-az-b`，可用
`CSI_AZS` 改）。值班员手动决定：

- 每个样例节点是否**可调度**；
- 建盘、删盘**何时完成**（手动确认，没有时间模拟）；
- 何时允许 Pod **绑定**。

## 模拟的业务规则

1. **只在有可调度节点时选区建盘。** 指定区的节点不可调度 → `409`；
   `auto` 自动跳过不可调度区；两个区都不可调度 → `409`。
2. **建盘完成前停调度，这次建盘就不能绑定，恢复也没用。** 建盘在途时把
   该区节点切到不可调度，会给这次建盘打上**冻结**标记（订单
   `frozen_at_create=true`）。之后即使恢复节点，确认建盘仍为
   `bindable=false`，磁盘转入清理。确认建盘的那一刻节点仍不可调度，也按
   冻结处理。
3. **另一区可调度时可换区**（`mode` 字段）：
   - `wait`：**旧单先收尾再换区**。旧单立即退役并进入清理；新单**排队**，
     在旧盘**删盘确认**后自动开始建盘。排队期间该区若失去可调度节点，新单
     取消。
   - `prebuild`：**先在另一区建盘**。旧单退役，旧盘（若已建出）立即软删，
     在其删盘确认前仍计入旧区占用；同一时刻两区可以各有一张盘在建。
   - `auto`：只有当前没有未收尾的盘时才可用（最严格的顺序）。
4. **只有当前有效的建盘成功后才能绑定。** 绑定只认“当前订单 + 建盘已确认 +
   `bindable=true`”。被新单取代、或建盘期间节点被停调度的旧盘一律不可绑定。
   绑定后再次申请/绑定返回 `409`。
5. **旧盘从建出到删盘确认都计入本区实占。** 每区返回
   `creating`（建盘中）、`created`（已建出）、`cleaning`（软删待确认）与
   `occupancy`（三者之和）。`creating`/`created`/`cleaning` 都算实占；
   **删盘确认（delete op → `deleted`）后才释放**。从未建出的单（排队取消、
   直接取消）不占。
6. **试写**：`POST /pvc/trial-write` 在**绑定前一律拒绝**（`409`，与写入范围
   无关）；**绑定后沿用单 PVC 扩容演练的规则**——整段
   `[offset, offset+length)` 落在**文件系统容量**内才收下，否则整段拒绝。

## 在 /docs 里的人工演练流程

### A. 正常绑定 + 试写门禁

1. `POST /az/volume-requests`，body `{"mode":"auto"}` → 返回 `201`，
   `pod_zone_selection.selected_zone` 给出选中的区，对应 `disk_ops` 里出现
   `kind=create, state=creating` 的建盘单。
2. `POST /pvc/trial-write`，`{"offset":0,"length":4096}` → `409`
   “not bound yet”。
3. `POST /az/disk-ops/{create_op_id}/complete` → 建盘确认，订单
   `status=created, bindable=true`。
4. `POST /az/bind`，body `{}` → `200`，`bound=true`。此后试写在 10 GiB 内
   收下、跨 10 GiB 边界的整段拒绝（原扩容演练规则）。

### B. 建盘在途停调度

1. `POST /az/volume-requests`，body `{"zone":"az-a","mode":"auto"}`。
2. 建盘仍在 `creating` 时 `PATCH /az/zones/az-a/node`，
   body `{"schedulable":false}` → 订单 `frozen_at_create=true`。
3. `PATCH` 改回 `{"schedulable":true}` 恢复节点。
4. `POST /az/disk-ops/{op}/complete` → 订单变 `cleaning`（或
   `created_unbindable`），`bindable=false`，`GET /az` 显示 az-a
   `cleaning=1, occupancy=1`；`POST /az/bind` → `409`。
5. `POST /az/disk-ops/{delete_op_id}/complete` → 删盘确认，az-a
   `occupancy` 归零。

### C. 换区：`wait`（等旧单收尾再换区）

1. 先在 az-a 建盘并确认（订单 `created`）。
2. `POST /az/volume-requests`，body `{"zone":"az-b","mode":"wait"}` →
   az-a 旧单立即 `cleaning`（仍占 az-a 1 张），az-b 新单
   `status=queued`、**尚无 create op**。
3. `POST /az/disk-ops/{az-a delete_op}/complete` → az-b 排队单自动
   开始建盘（`creating`，az-a 占用归零）。
4. 确认 az-b 建盘 → `bindable`，`POST /az/bind` → 绑定到 az-b。

### D. 换区：`prebuild`（先在另一区建盘）

1. az-a 建盘在途（或已建出）。
2. `POST /az/volume-requests`，body `{"zone":"az-b","mode":"prebuild"}`
   → az-b 立即 `creating`；同一时刻 `GET /az` 显示 az-a、az-b 各有
   `occupancy=1`（两区都实占）。
3. 确认旧 az-a 建盘 → 它已非当前单，落为不可绑定并软删，az-a 仍
   `cleaning=1`。
4. 确认 az-b 建盘 → 只有最新当前单 `bindable=true`，绑定 az-b。
   旧 az-a 的删盘确认前一直占 az-a。

## API 一览（跨可用区）

| 方法/路径 | 说明 |
| --- | --- |
| `POST /az/volume-requests` | 申请供卷；body `{zone, mode}`，`mode ∈ auto/wait/prebuild`；选区违规或顺序不符返回 409 |
| `PATCH /az/zones/{zone}/node` | 切换样例节点是否可调度；建盘在途时切走会冻结该建盘 |
| `POST /az/disk-ops/{op_id}/complete` | 手动确认建盘/删盘完成；非在途操作返回 409 |
| `POST /az/bind` | 绑定当前有效、已确认、`bindable` 的建盘；可选 `node` 校验 |
| `GET /az` | **Pod 选区**（`pod_zone_selection`）、订单、磁盘操作、绑定结果、每区 `creating/created/cleaning/occupancy`、事件历史 |
| `GET /az/config` | 可用区列表 |
| `POST /admin/reset` | 同时重置扩容演练与供卷演练 |

订单状态：`queued → creating → created`（可绑定），异常分支
`created_unbindable`/`cleaning`/`cleaned`/`cancelled`。磁盘操作状态：
`creating → created`、`deleting → deleted`。

---

# 二、单 PVC 在线扩容演练（`/pvc`）

模拟一块 PVC 的**在线扩容**，区分两层容量：

| 层 | 字段 | 含义 |
| --- | --- | --- |
| 云盘（块设备） | `disk_capacity_*` | 云厂商盘扩容后立即生效，但容器看不见 |
| 文件系统 | `fs_capacity_*` | 容器（Pod）实际可写容量；需要第二步 resize |

值班员可以反复调高目标容量，注入每一层的扩容**延迟**与**失败**，观察回执、
两层容量、阻塞步骤与文件系统实际扩容次数，并用带偏移的试写验证 Pod 到底
什么时候能用上新增空间。

## 模拟的业务规则

1. **容量只升不降**：云盘、文件系统、目标容量均单调递增；任何下调请求
   （包括拿旧回执/旧幂等键重放）返回 `409`。
2. **旧回执不能下调当前目标或已生效容量**；更高的新目标会把仍在
   `pending` 的旧回执置为 `superseded`。
3. **两层顺序**：先云盘后文件系统。文件系统永远不能超过底层云盘；若在
   文件系统扩容进行中又调高目标，本次 fs resize 会**封顶在当前云盘大小**，
   等云盘再扩一轮后补齐（见自测里的 12→14 时序）。
4. **文件系统扩容失败时**：云盘已增加的容量保留，`fs_bytes` 不变，
   Pod 仍按原文件系统容量写入；状态停在 `fs_resize_failed`，等待显式重试。
5. **同一目标重试只补未完成的环节**：云盘已到目标就跳过云盘步骤，只跑
   文件系统；`/pvc/expand` 重复提交同目标直接返回原回执，不产生重复工作。
6. **试写按整段判定**：`[offset, offset+length)` 完全落在文件系统容量内
   才收下（`accepted=true`），否则整段拒绝。云盘再大、文件系统没扩，
   越界写一律拒绝。
7. **试写门禁**：在跨可用区演练中**未绑定**时，试写一律 `409`；绑定后
   上面的容量规则才生效（见 `/az` 一节）。

## 在 /docs 里的人工演练流程

1. `POST /pvc/expand`，body `{"target_gib": 12}` → 拿到回执，状态 `pending`。
2. 立刻反复 `GET /pvc`：先看到 `current_step=disk_resizing`；约 3 秒后变成
   **云盘 12 GiB、文件系统仍 10 GiB、`current_step=fs_resizing`**。
3. 在这个窗口再次 `POST /pvc/expand`，body `{"target_gib": 14}` → 新回执；
   旧回执变 `superseded`。观察 fs 先封顶到 12，云盘补到 14 后 fs 再到 14。
4. 用 `POST /pvc/trial-write` 验证写入边界（需先通过 `/az/bind` 绑定）：
   - `{"offset": 10737418240, "length": 4096}`（10 GiB 边界）在 fs 扩完前
     一直 `accepted=false`，两层都到 14 后才 `accepted=true`。
5. `PATCH /config/failures`，body `{"fail_next_fs_expansions":1}`，再
   `POST /pvc/expand` 到 16 GiB：云盘到 16、fs 停在 14 并报
   `fs_resize_failed`；`POST /pvc/retry` 后只补 fs 一步即完成。

## API 一览（扩容）

| 方法/路径 | 说明 |
| --- | --- |
| `POST /pvc/expand` | 调高目标容量，返回回执；新回执 201，重放/同目标 200；下调 409 |
| `POST /pvc/retry` | 从失败步骤续跑；无阻塞时为无害 no-op |
| `GET /pvc` | 目标、两层容量（GiB+bytes）、当前/阻塞步骤、错误、两层扩容次数、全部回执、阶段历史、试写记录 |
| `POST /pvc/trial-write` | 绑定前 409；绑定后整段在 fs 容量内才收下 |
| `GET /config` / `PATCH /config/failures` | 查看时延/注入计数器；武装下 N 次云盘或文件系统失败 |
| `POST /admin/reset` | 恢复到初始 10 GiB 干净状态（并重置供卷演练） |
| `GET /health`、`GET /docs` | 健康检查与 Swagger |

---

# 启动（Docker Compose）

```bash
cd csi-drill
docker compose up --build
# API:   http://localhost:8000
# 文档:  http://localhost:8000/docs   （Swagger，可直接 Try it out）
```

环境变量（`docker-compose.yml`）：`CSI_INITIAL_GIB`、
`CSI_DISK_RESIZE_DELAY`、`CSI_FS_RESIZE_DELAY`、`CSI_WORKER_POLL_INTERVAL`、
`CSI_MAX_WRITE_BYTES`、`CSI_AZS`（默认 `az-a,az-b`）。跨可用区演练的建盘/
删盘**不使用时间模拟**，完全由手动确认驱动。

无 Docker 时本地直接跑：

```bash
pip install -r requirements.txt
CSI_DISK_RESIZE_DELAY=1 CSI_FS_RESIZE_DELAY=1 \
  uvicorn app.main:app --host 127.0.0.1 --port 8000
```

# 自动化自测

```bash
python scripts/selftest_az.py         # 跨可用区供卷，默认 http://127.0.0.1:8000
python scripts/selftest.py            # 单 PVC 扩容（会先自动绑定一张卷）
```

`selftest_az.py` 覆盖：正常选区/建盘/绑定、绑定前试写拒绝与绑定后沿用原规则、
**建盘在途停调度（恢复后仍不可绑定）**、旧盘清理前计入实占、`wait` 排队
换区、`prebuild` 并行建盘、只有最新当前建盘可绑定、按可调度性选区。
`selftest.py` 覆盖原扩容的边界试写、两层时序、回执 superseded、失败与重试。

# 实现要点

- `app/az_store.py`：一把 `asyncio.Lock` 保护供卷状态。订单
  （`_Order`，`create_state` 状态机）与磁盘操作（`_DiskOp`，建/删）分离，
  订单只通过 `create_op_id`/`delete_op_id` 引用操作。
- **实占**按订单的 `create_state` 汇总：`creating/created/cleaning` 计入，
  `cleaned/cancelled/none/queued` 不计。`GET /az` 另给每区的三类明细。
- **冻结**是订单级布尔标记，在 `PATCH node → false` 时对在途建盘置位；
  确认建盘时只要“非当前单 / 已冻结 / 节点当前仍不可调度”任一成立即不可绑定。
- **wait** 是排队语义：新单先 `queued` 且不建盘；旧盘删盘确认时
  `_maybe_start_queued()` 在无更早未收尾盘的前提下启动它（并复查节点可调度性）。
- **prebuild** 直接退役旧单（已建出的立即软删、在途的留到确认后转清理），
  同时为新单下发建盘。
- 单 PVC 扩容的实现要点见 `app/store.py`：单 worker 驱动
  `idle → disk_resizing → fs_resizing → completed`，耗时用锁外
  `asyncio.sleep` 模拟，可被更高目标折叠。

# 待补项（已知边界）

- 状态全部在内存，重启即丢；未做持久化/多副本，定位为单机演练工具。
- 没有鉴权，`/admin/reset` 与故障注入不应暴露到非信任网络。
- **本环境无 Docker 守护进程**，Compose 文件与 Dockerfile 未经实机构建验证；
  代码已用同版本依赖在本地 uvicorn 实测（两套 selftest 均通过）。待补
  `docker compose build` + 容器内自测。
- 供卷演练是**确定性手动状态机**：建盘/删盘完成由人确认，没有真实云端的
  超时、重试、部分失败；绑定也只是状态标记，未模拟 kubelet 实际挂载。
- 真实 CSI 的 ControllerCreate/ControllerDelete/ControllerPublish 调用、
  NodeStage/NodePublish、拓扑感知调度器（`nodeAffinity` 打分）未建模；
  这里用“一个区一个样例节点 + 可调度开关”近似。
- 事件靠轮询 `GET /az`，没有 WebSocket；自测为脚本式断言，可迁到
  pytest + httpx 并纳入 CI。
