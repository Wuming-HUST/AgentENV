# AgentENV 的 UB 共享池实验版

首版供单个信任域内的两台 Linux 测试节点使用。一次预置一个已提交的 Distributed 快照，可只选 rootfs、只选 memory，或同时选择两者。每次发布生成随机代号，只读者可以并存。仓库和 SQL 目录继续负责原件、授权与生命周期。

## 数据路径

1. 管理员从同一 POSIX 仓库选择一个有权共享的快照 UUID。[发布工具](pool.py) 读取 `catalog/records/<UUID>.json`，只选 `committed.rootfs_layers[].Managed` 和 `committed.memory_layers[]`。同一角色内同摘要的对象只存一次。按仓库的原始编码字节复制，逐层核对长度和 SHA-256，按 64 KiB 建立校验表。所有对象合用一个按 4 MiB 向上取整的共享段。
2. [SDK 适配层](ubs_bridge.cpp) 用指定 provider 创建 CACHE 共享段，整段以 `PROT_NONE` 映射。写者取得读写权限，填充后放弃所有权并解除映射，再原子发布索引。A、B 各自的本地读进程取得只读权限。请求通过 Unix socket 到本机读进程，跨节点数据由 UB 提供。
3. [快照解析器](../../src/snapshot/resolver.rs) 为本地受管层写入快照 ID 和角色。启用时使用单独的 `ub-pool-v1` 运行配置缓存，兼容开关切换前已存在的 `image.json`。附加盘、外部层、活动 upper 和本机暂停增量不参与。持久清单保持原样。
4. [OverlayBD](../../storage/overlaybd/src/image/image_file.rs) 打开原文件，在 tar、ZFile 和 LSMT 处理之前插入 [PoolLower](../../storage/overlaybd/src/backend/ub_pool.rs)。匹配快照、角色、仓库绝对路径、摘要、长度。没有匹配时直接走原流程。池索引由 ImageService 启动时加载一次。
5. 每个块请求携带发布代号、对象序号和块号。读完整校验块，核对摘要后返回所需范围。一次逻辑读取的池端总时限为 250 ms。超时、短读、连接失败或坏块均丢弃全部结果，向原件重新读取并逐块校验。该打开的层在重新打开前持续回源。单个 ImageService 有 32 个并行池读取名额，过载时仅本次回源。原件失败或内容不符则报错。原仓库本身的超时仍由原路径控制。
6. 每个节点继续通过本机 ublk 提供块设备。rootfs 写入私有 upper，内存设备交由 Firecracker 做私有映射。UB 侧只共享源对象，本机页缓存、解压缓冲和 CoW 页仍占内存。

## 无 UB 的本地验证

在仓库根目录使用普通用户和隔离测试目录。需要 Linux、Rust 构建依赖、Python 3.9+。测试会自行生成临时数据。

```bash
export AENV_TEST_STATE_DIR="$(mktemp -d)"
export AENV_TEST_DEPS_PATH="$AENV_TEST_STATE_DIR/deps"
export AENV_HOME_PATH="$AENV_TEST_STATE_DIR/home"
export AENV_RUNTIME_PATH="$AENV_TEST_STATE_DIR/run"
python3 -B scripts/ub-pool/test_pool.py -v
cargo test --locked -p overlaybd --features io-uring --lib ub_pool
cargo test --locked -p agentenv --lib ub_pool
```

设置 `UBS_INCLUDE` 指向含 `ubs_mem.h` 的目录可额外编译 [SDK 测试替身](tests/sdk_double.cpp)，验证 C++ 桥接调用、权限切换、两个读进程及回收。仅此测试链接该替身。

```bash
UBS_INCLUDE="$PWD/../ubs-mem/src/app_lib/include" python3 -B scripts/ub-pool/test_pool.py -v
```

有 ublk 驱动、设备权限和仓库要求的 capability 时，可在隔离 Linux 测试机上创建三个短期块设备。沿用上面的环境变量。该测试只改写自己生成的临时层。仓库的能力包装脚本会通过 sudo 分配权限，再切回测试用户。

```bash
make build-ublk PROFILE=debug
export AENV_UBLK_DAEMON_BINARY_PATH="${CARGO_TARGET_DIR:-$PWD/target}/debug/uvm-ublk-daemon"
export CARGO_TARGET_HOST="$(cargo -vV | sed -n 's/^host: //p' | tr '[:lower:]-' '[:upper:]_')"
env "CARGO_TARGET_${CARGO_TARGET_HOST}_RUNNER=$PWD/scripts/run-with-capabilities.sh" \
  cargo test --locked -p agentenv --lib -- --ignored --exact \
  snapshot::ub_pool_tests::ub_pool_kernel_devices --nocapture
```

[贯通测试](../../src/snapshot/ub_pool_tests.rs) 先预置两种真实 OverlayBD 层，再把测试仓库的原件换成同长度的全零字节，确保误回源无法通过。内核用例通过 [设备探针](tests/kernel_probe.py) 核对两个私有映射和两个独立可写根盘。普通用例还覆盖错误角色、错误快照 ID、读服务退出、正确回源和双源故障。

## 双节点 UB 验证

**先决条件**　A、B 安装匹配的 UBS-Mem SDK、驱动和服务，使用同一受信任的服务账号及 UID。先跑 SDK 官方 CACHE 示例。两台机器以相同的绝对路径挂载 POSIX 快照仓库。另备一个可信共享状态目录，文件系统需要支持跨机 `flock` 和原子 rename。每台机器另备私有的本地目录，不能放在共享挂载上。所有父目录都要防止其他账号替换文件。

使用无真实凭据的可重建模板，先通过 AgentENV 确认快照为 Distributed 且可正常恢复，测试完成前保留快照和仓库原件。预置命令只读对象文件，不查询 SQL、不持有 GC 租约、不判断租户权限。只有已经授权的管理员可以选择快照和操作状态目录。禁止把该目录、socket、共享段名或模板内存暴露给客户机和不受信任的用户。

### 1. 构建并准备变量

两台机器都从同一版源码构建 server 和 daemon。以下示例假定 SDK 头文件安装在 `$UBS_INCLUDE`，目标机加载器能找到 `libubsm_sdk.so`。将变量换成实验环境值，在所有相关终端使用同一组配置。默认仓库根是 `[backend.posix_fs].snapshot_store` 下的 `repository`。

```bash
make build-server
make build-ublk PROFILE=debug
UBS_INCLUDE=/opt/ubs-mem/include
UBS_LIB=/opt/ubs-mem/lib64
BRIDGE="$PWD/target/libaenv_ubs.so"
c++ -std=c++17 -Wall -Wextra -Werror -shared -fPIC -I"$UBS_INCLUDE" \
  scripts/ub-pool/ubs_bridge.cpp -L"$UBS_LIB" -lubsm_sdk -Wl,-z,defs -o "$BRIDGE"
POOL=scripts/ub-pool/pool.py
STATE=/mnt/shared/aenv-pool-lab
NODE=/run/aenv/ub-pool
REPO=/mnt/shared/snapshot-store/repository
PROVIDER=node-a
SNAPSHOT='<已确认的 Distributed 快照 UUID>'
```

桥接代码依据 UBS-Mem `8efca13` 头文件，使用 `ubsmem_shmem_allocate_with_provider`。实际 provider 主机名、导出粒度、远端映射权限和故障语义均需根据目标平台确认。池默认使用 UB，缺少 SDK 或 provider 会报错。只有显式 `--backend file` 才使用普通共享文件做流程模拟。

### 2. A 发布一次，A、B 各启动一个读服务

以下 4096 MiB 是实验上限示例。预算不足整次拒绝，可改为 `--role memory` 或 `--role rootfs` 单独验证。先在 A 执行发布。

```bash
python3 "$POOL" --state "$STATE" --bridge "$BRIDGE" publish \
  --provider "$PROVIDER" --repository "$REPO" --snapshot "$SNAPSHOT" \
  --role both --budget-mib 4096
```

在 A 和 B 分别执行以下命令，保留前台进程。待两端都输出相同的 `ready ub <generation>` 后继续。

```bash
python3 "$POOL" --state "$STATE" --bridge "$BRIDGE" serve --node "$NODE"
```

### 3. 先核对字节，再恢复 Sandbox

在两端各开一个终端执行。该命令遍历本机 socket 的每个块并重新计算整个对象摘要，无法回源。比较节点名、快照 ID、代号、backend、申请时指定的 provider 和两类有效字节。再用平台侧的导出记录和 UB 链路计数确认实际放置和跨机访问。全量校验会预热数据，性能试验要另设冷启动窗口。

```bash
python3 "$POOL" --state "$STATE" verify --node "$NODE"
```

在两端的隔离测试配置中设置以下字段。也可以设置 `AENV_UBLK_OVERLAYBD_UB_POOL_DIR`，值与本机 `NODE` 一致。配置必须指向本地节点私有目录，权限为 0700，索引为 0600。使用新编译的两个程序以及现有的节点启动流程，确认 `AENV_CONFIG_PATH` 和 `AENV_UBLK_DAEMON_BINARY_PATH` 指向测试配置和新守护进程。

```toml
[ublk.overlaybd]
ub_pool_dir = "/run/aenv/ub-pool"
```

- A、B 都从同一快照创建实例，读取模板文件和运行中进程的内存标记。检查 ublk daemon 指标 `overlaybd_ub_pool_bytes_total`，分别核对 `role=rootfs|memory` 与 `source=pool|origin` 的增量。`overlaybd_ub_pool_fallback_total` 记录匹配层的回源次数。未匹配、索引缺失、既有缓存命中均可能没有池计数，不能把启动成功当成命中。
- 分别改写同一路径和内存标记，执行两轮本机暂停恢复，确认互不污染。再以 A 的新 Distributed 快照在 B 创建实例，核对新旧内容。首版索引只匹配一个快照，新 UUID 在另行预置前走原路径。
- 在原件可用时停止 B 的读服务，触发未命中本机缓存的读取，核对返回值和回源计数。读服务故障只应影响池访问。若发现错误内容、权限越界或串写，立即停止测试，按下节回退。

### 4. 回退和回收

先停止新请求并排空测试实例，移除配置及环境变量，重启两个节点的测试进程和 daemon，使旧 ImageService 退出。对所有读服务发 SIGTERM，确认各自正常退出。只在所有节点的映射都已释放后，由发布端使用原发布回执中的代号执行回收。

```bash
GENERATION='<发布时记录的 32 位十六进制代号>'
python3 "$POOL" --state "$STATE" --bridge "$BRIDGE" destroy --drained-generation "$GENERATION"
```

状态目录锁阻止正常读者存活期间回收。网络分区、进程异常退出或映射撤销失败时，锁状态无法单独证明安全。隔离旧段并在平台侧确认没有残留映射，再考虑释放。发布进程异常中断时依据其打印的段名核查未发布分配。仓库 GC 不负责清理共享段，删除模板前要先完成本轮回收。

## 范围

当前版本按 64 KiB 取数，每块新建本地连接，单个读服务串行处理。预留额度、时限与并行数均是实验参数。未实现多租户自动授权、后台选层、动态换代、物理页去重、URMA 和热页迁移。确认两端功能后，再按原生、仅根盘、仅内存和两者同时启用的四组对照量化这些开销。
