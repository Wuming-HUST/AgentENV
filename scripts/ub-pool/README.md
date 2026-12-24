# AgentENV 多快照 UB 共享池 v2

此分支供同一信任域的 Linux 节点做内网实验。默认关闭。沿用 OverlayBD + ublk，支持 v0.2.7 POSIX 仓库中已提交的快照。可以只选 rootfs、只选 memory 或同时选择两者。UBS-Mem 默认使用指定 provider 的 CACHE 共享段。普通文件模拟必须显式传 `--backend file`。

## 对照分支与实验边界

| 分支 | 对照目标 | 具体操作 |
|---|---|---|
| `main`，基线 `59e66647` | 原生快照恢复 | 不设置 UB 配置 |
| `feat/ub-snapshot-pool`，`101cbf35` | v1 单快照整段预置 | 按该分支 README 操作 |
| `feat/ub-multisnapshot-pool` | v2 多代同时使用、增量发布和回收 | 按本文操作 |

每个分支单独编译 server 和 uvm-ublk-daemon，使用独立的运行目录、控制目录、节点目录和测试配置。v1 与 v2 的索引、SDK 桥接库及 socket 协议不兼容。每个分支都用同一份只读测试数据或一致的隔离副本，禁止接入线上状态。切换前先按文末步骤排空旧实例。

**共享单位是已封存层的编码字节。** 例如父快照 A 引用根盘 R 和内存 M，子快照 B 引用 R、M 及增量 R1、M1，池内共四段，R/M 各两份引用。删除 A 后 B 继续使用原 R/M。压实、重新编码等操作导致摘要变化时按新对象处理。不同 ublk 仍可在主机上各自缓存同一逻辑页。Firecracker 继续使用本机 File 后端和私有映射。没有跨机物理页合并、脏页共享或跨代际宿主页缓存去重。

- [快照解析](../../src/snapshot/resolver.rs) 仅为本地受管的 `rootfs_layers[].Managed` 和 `memory_layers[]` 下发角色和 UUID。运行配置位于 `cache/runtime/<id>/ub-pool-v2/` 下。OS、Toolkit 和 Workspace 初始内容是否入池取决于实际清单。未按文件用途自动拆层。
- 外部层、独立 tools 盘、附加盘、卷、活动 upper、本机暂停增量、VM State 和配置文件沿用原路径。保存快照仍由 AgentENV 完成。只有已提交且未进入删除流程的快照才参与自动同步。
- [控制器](pool.py) 通过 [只读管理命令](../../src/bin/server.rs) 获取 POSIX 目录中已提交且未删除的快照 UUID。同步有轮询延迟，运行时授权与原件的生命周期继续由 AgentENV 管理。原件仍须可打开，正被删除的快照可能入池失败，控制器下轮核对。
- [分配与回收](pool_store.py) 在同一仓库按角色和 SHA-256 复用层。每个对象独立申请一个 4 MiB 向上取整的段，按 64 KiB 建校验表。发布前核对整层，写者解除映射后原子替换索引。每次分配生成新 token。成员变化时仍在使用的对象保持原 token。
- 每节点读进程经 [SDK 桥接](ubs_bridge.cpp) 将各段只读映射，约每 250 ms 检查目录变化，映射成功后更新节点索引。[OverlayBD](../../storage/overlaybd/src/backend/ub_pool.rs) 每次打开层时检查索引变化，校验 UUID、角色、路径、摘要和长度，在 tar/ZFile/LSMT 之前接入。旧句柄使用原 token，读进程逐请求检查成员。被撤下的成员在读进程刷新后回源。此前已缓存的数据仍可能被读取，退池不承担访问授权撤销职责。
- 单次池读总时限 250 ms，每个 ImageService 最多 32 个并行池读。过载时本次回源。短读、超时或校验失败时，丢弃整次结果并从原件重新读取校验，直到重新打开该层。已有普通句柄不会自动升级为池读。池和原件均损坏时读失败。未匹配层按原路径处理。

## 1. 两台节点准备

需要匹配的 UBS-Mem 驱动、服务、头文件和 SDK 库。桥接基于 UBS-Mem `8efca13`。先跑平台自带 CACHE 示例，确认一写多读、指定 provider 和查询权限。两个节点用相同的受信任服务 UID、同一绝对路径的 POSIX 仓库和一致的元数据目录。控制目录放在支持跨机 flock、原子 rename、独占创建、rmdir 和目录 fsync 的共享文件系统。节点目录只能放在本机。目录及所有父目录不能被其他用户替换，索引、socket、内存段、验证回执不要暴露给 Guest。使用无凭据、可重建的隔离模板。

在仓库根目录执行，按实际环境设置下列变量。每个终端保持相同设置。示例使用 debug 构建做功能验证，性能对照要统一构建选项。

```bash
make build-server
make build-ublk PROFILE=debug
BIN="${CARGO_TARGET_DIR:-$PWD/target}/debug"
SERVER="$BIN/server"
export AENV_UBLK_DAEMON_BINARY_PATH="$BIN/uvm-ublk-daemon"
export AENV_CONFIG_PATH=/opt/aenv-lab/node.toml
UBS_INCLUDE=/opt/ubs-mem/include
UBS_LIB=/opt/ubs-mem/lib64
BRIDGE="$BIN/libaenv_ubs_v2.so"
c++ -std=c++17 -Wall -Wextra -Werror -shared -fPIC -I"$UBS_INCLUDE" \
  scripts/ub-pool/ubs_bridge.cpp -L"$UBS_LIB" -lubsm_sdk -Wl,-z,defs -o "$BRIDGE"
POOL=scripts/ub-pool/pool.py
STATE=/mnt/shared/aenv-pool-v2
NODE=/run/aenv-lab/ub-pool-v2
REPO=/mnt/shared/snapshot-store/repository
PROVIDER=node-a
ALLOW=/opt/aenv-lab/approved-snapshots.txt
PARENT='<父快照 UUID>'
CHILD='<子快照 UUID>'
umask 077
```

使动态加载器可找到 libubsm_sdk.so。控制端 A 运行以下命令，核对输出中仓库路径和待测快照。确认没有从其他终端继承错误的数据库或配置环境变量。

```bash
"$SERVER" snapshot ub-catalog --config "$AENV_CONFIG_PATH"
```

## 2. A 节点发布，任选一种控制模式

每个池固定仓库、后端、provider、角色及控制模式。以下 8192 MiB 是示例上限，含未释放段和每层对齐开销。可将 `--role both` 换成 `rootfs` 或 `memory`，各组使用独立目录。单索引上限 32 MiB，按 64 KiB 校验表估算可容纳约 30 GiB 原始对象，实际受引用数和平台资源限制。池满不会驱逐有引用的对象。

### 自动同步

由管理员准备本机白名单文件，每行一个批准的裸 UUID，用原子替换方式更新。先列 A，再将 B 加入白名单。空白名单表示全部撤下。控制器每轮重新读取白名单和 POSIX 快照目录。只有在整个目录都属于同一隔离实验域时，才可将 `--allowlist "$ALLOW"` 替换成 `--all-distributed`，这样后续提交的快照也会自动入池。

```bash
python3 -B "$POOL" --state "$STATE" --bridge "$BRIDGE" sync \
  --server "$SERVER" --config "$AENV_CONFIG_PATH" --repository "$REPO" \
  --provider "$PROVIDER" --role both --budget-mib 8192 \
  --allowlist "$ALLOW" --interval 5
```

省略 `--interval` 只运行一次。目录查询失败时保留最近的索引。普通坏对象或超预算按快照拒绝，检查输出中的 `rejected`，单次模式有拒绝会非零退出，循环模式下轮重试。每轮先添加新引用，再撤下不再入选的 UUID，最后尝试回收。收紧预算只限制新分配。连续模式用 SIGTERM 等待本轮完成。

### 手动发布

此模式供已确认权限和提交状态的管理员使用，直接读取指定 UUID 的 POSIX 记录。首次只发布 A。在两端读进程启动后再发布 B，观察在线更新。也可一次传多个 `--snapshot`，同一批次原子发布。重复发布相同快照不会重新分配。

```bash
python3 -B "$POOL" --state "$STATE" --bridge "$BRIDGE" publish \
  --provider "$PROVIDER" --repository "$REPO" --snapshot "$PARENT" \
  --role both --budget-mib 8192
```

## 3. A、B 节点各运行一个读进程

两端各自执行，等待输出 `ready` 以及一致的 `generation`，保留进程。新加子快照无需重启 daemon。在隔离测试配置中设置 `[ublk.overlaybd]` 下的 `ub_pool_dir` 为本机 NODE 绝对路径，也可以在启动 AgentENV 的终端使用下方环境变量。

```bash
export AENV_UBLK_OVERLAYBD_UB_POOL_DIR="$NODE"
python3 -B "$POOL" --state "$STATE" --bridge "$BRIDGE" serve --node "$NODE"
```

手动模式在 A 的另一个终端追加 B。自动模式由白名单或专用目录驱动。

```bash
python3 -B "$POOL" --state "$STATE" --bridge "$BRIDGE" publish \
  --provider "$PROVIDER" --repository "$REPO" --snapshot "$CHILD" \
  --role both --budget-mib 8192
```

## 4. 双机验收

目录稳定后，在两端执行。读进程目录落后时等待新 generation 再核对。若同步正在持有排他锁，status 和 audit 会提示忙，稍后重试。

```bash
python3 -B "$POOL" --state "$STATE" status
python3 -B "$POOL" --state "$STATE" --bridge "$BRIDGE" audit
python3 -B "$POOL" --state "$STATE" verify --node "$NODE" --snapshot "$PARENT"
python3 -B "$POOL" --state "$STATE" verify --node "$NODE" --snapshot "$CHILD"
```

| 检查 | 通过条件 |
|---|---|
| 对象复用 | 同摘要同角色的公共层保持同一 token，refs 从 1 变 2。新分配只含新增摘要。若层被压实，按实际清单解释。 |
| UB 分配 | 两端 backend 为 ub，generation 一致。audit 调用 SDK 查询每段名称、大小、内存 ID 数量及有序摘要，核对平台实际导出位置和 UB 链路读计数。查询未提供 ID 时 audit 失败。 |
| 字节正确 | verify 强制逐块经节点 socket 读取，核对每块及整层摘要，无回源。核对每个快照的 verified_bytes 包含预期角色。该操作会预热缓存。 |
| 真实恢复 | 两端从 A、B 各启动实例，核对父层公共文件和常驻进程内存标记、B 的增量。观察 daemon 的 `overlaybd_ub_pool_bytes_total`，核对 `role=rootfs/memory` 与 `source=pool/origin` 的增量。未匹配和已有缓存命中可能没有计数。 |
| 写隔离与故障 | 各实例改写同一路径和内存标记，各完成两轮 pause/resume。停一个读进程，触及仍打开且未缓存的数据，核对 `overlaybd_ub_pool_fallback_total`、返回内容。原件可用时工具应继续正常执行。 |
| 生命周期 | 先撤 A，B 必须仍能读公共层和增量。再撤 B，等两端更新且 GC 完成，检查未释放量和 SDK 记录。 |

`referenced_bytes` 按快照引用累计，`unique_bytes` 按角色和摘要去重，差值 `reused_bytes` 是共享对象的逻辑重复量。`allocated_bytes` 计入每段对齐和 `pending_free_bytes`。这些数值不能代表全机内存节省。性能实验另设冷启动窗口，分别测量原生、只开根盘、只开内存、同时启用。记录提供端实际分配、消费端 ublk 驻留、匿名 CoW、解压缓冲、UB 流量、首次工具结果与恢复尾延迟。当前每 64 KiB 块单建连接，读进程串行，尚未引入 URMA、热页迁移、EROFS 或 VMM 直接映射。

## 5. 撤下、回收和回退

手动模式先撤引用，自动模式从白名单移除或等待快照进入删除流程。两者均可单独执行 gc。每个映射在共享目录中保留一个 `pins-<token>/<随机 ID>` 文件，成功解除映射后才清除。最后一个引用撤下后，只有空目录被原子移除时才可释放。若尚未排空，稍后再运行 gc。GC 会改变 generation，销毁前重新查看 status。

```bash
python3 -B "$POOL" --state "$STATE" --bridge "$BRIDGE" retire --snapshot "$PARENT"
python3 -B "$POOL" --state "$STATE" --bridge "$BRIDGE" gc
```

完全回退时停止同步控制器，排空测试实例，移除配置和环境变量，重启测试 server 与 daemon。对所有读进程发送 SIGTERM 并等其退出。确认平台无残留映射后，在 A 执行以下命令。destroy 不删除 POSIX 仓库原件。

```bash
python3 -B "$POOL" --state "$STATE" status
GENERATION='<上一步的 generation>'
python3 -B "$POOL" --state "$STATE" --bridge "$BRIDGE" destroy --drained-generation "$GENERATION"
```

发生进程崩溃、网络分区或 SDK 撤销失败时，不要按超时强制删除 pin。先停控制器和读者，确认所有节点映射均已撤销，经平台核实后再清理失效 pin。分配或释放中断会留下 `pending.json`，阻止后续修改。用 status 查看操作号和对象名，保留现场。在 provider 上核实未发布段或未完成释放段，处理孤儿分配。命令 `python3 -B "$POOL" --state "$STATE" --bridge "$BRIDGE" reconcile --operation '<operation>'` 只确认已提交的发布或核对未引用段确实不存在，不主动释放，不移除已有 pin。无法确认时隔离现场，保留原件，关闭池。

## 本地回归

在仓库根目录、普通 Linux 用户下执行。构建完成后，UB_POOL_TEST_SERVER 会启用基于真实 POSIX 目录的同步测试。UBS_INCLUDE 可选，提供后会基于真实头文件编译 SDK 测试替身。

```bash
export AENV_TEST_STATE_DIR="$(mktemp -d)"
export AENV_TEST_DEPS_PATH="$AENV_TEST_STATE_DIR/deps"
export AENV_HOME_PATH="$AENV_TEST_STATE_DIR/home"
export AENV_RUNTIME_PATH="$AENV_TEST_STATE_DIR/run"
make build-server
make build-ublk PROFILE=debug
UB_POOL_TEST_SERVER="${CARGO_TARGET_DIR:-$PWD/target}/debug/server" \
  UBS_INCLUDE="$PWD/../ubs-mem/src/app_lib/include" python3 -B scripts/ub-pool/test_pool.py -v
cargo test --locked -p overlaybd --features io-uring --lib ub_pool
cargo test --locked -p agentenv --lib --bin server -- ub_pool ub_catalog
```

具备 ublk 和权限的隔离 Linux 环境另执行以下命令。测试将临时原件替换为等长零字节，确保错误回源无法通过。[内核探针](tests/kernel_probe.py) 覆盖两代内存设备和三个可写根盘，仅验证块设备与私有映射，完整 Guest 恢复留给内网测试。

```bash
export AENV_UBLK_DAEMON_BINARY_PATH="${CARGO_TARGET_DIR:-$PWD/target}/debug/uvm-ublk-daemon"
export CARGO_TARGET_HOST="$(cargo -vV | sed -n 's/^host: //p' | tr '[:lower:]-' '[:upper:]_')"
env "CARGO_TARGET_${CARGO_TARGET_HOST}_RUNNER=$PWD/scripts/run-with-capabilities.sh" \
  cargo test --locked -p agentenv --lib -- --ignored --exact \
  snapshot::ub_pool_tests::ub_pool_kernel_devices --nocapture
```
