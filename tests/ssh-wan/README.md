# SSH WAN 隔离实验

单元测试不连接远端，也不读取 `.local` 或用户 inventory：

```bash
python3 -B tests/ssh-wan/test-model.py
python3 -B tests/ssh-wan/test-controller.py
python3 -B tests/ssh-wan/test-lifecycle.py
python3 -B tests/ssh-wan/test-lab-driver.py
python3 -B tests/ssh-wan/test-receiver-unit.py
python3 -B tests/test-ssh-wan-render.py
python3 -B tests/test-security-runtime.py
```

真实协议和内核防火墙测试仅在**无现存容器的独立 Linux Docker 验证 VM** 中执行，需要 root、Python 3.10+、Docker Compose、OpenSSH client、OpenSSL、iptables/ip6tables 和 iproute2。测试拒绝 Docker Desktop，不应在业务宿主机运行。

```bash
bash tests/ssh-wan/integration.sh --disposable-vm
# 主协议实验清理完成后，再验证真实 receiver 安装与卸载：
python3 tests/ssh-wan/test-receiver.py --disposable-vm
```

首次运行会构建固定 PostgreSQL 17／Patroni 镜像以及测试专用 OpenSSH 网关镜像，并拉取固定 etcd、HAProxy 镜像。可通过 `HA_DOWNLOAD_SOURCE` 选择项目已有下载源。已有项目镜像可用 `HA_TEST_IMAGE` 指定；测试专用网关镜像可用 `HA_WAN_GATEWAY_IMAGE` 指定，避免重复构建。它们必须与测试架构一致。

实验使用随机实例 ID、独立 Docker bridge、两个模拟家庭网关及一个模拟云 SSH 服务，运行三个 PG 和三个 mTLS etcd。网关只在自身容器网络命名空间中拥有 `NET_ADMIN`，不挂载 Docker socket。固定地址为 `172.29.{61,62,63,151,153,240}.0/24`；发现已有 Docker 子网或宿主路由冲突就退出。实验不会创建宿主 SSH 账号、修改宿主 SSH 配置、使用现有站点地址或修改已有网页隧道。

检查覆盖固定转发中的复制与仲裁、拒绝交互会话、错误主机密钥、家庭隧道 UID 和PG 容器运行账号对模拟管理服务的出站拒绝、Docker INPUT 绕行阻断、只读健康接口、无效防火墙事务、整站断线与恢复、同步副本消失后的停写，以及旧主明确停止后的故障切换。

DNS 检查使用一次性宿主 AF_PACKET 计数器，以本次模拟 LAN 的 UDP 流量作正控，确认真实 PG 的外部解析失败且没有经宿主代转；不保存包内容、不修改宿主解析器。

`test-receiver.py` 使用已缓存的测试网关镜像和固定 HAProxy Alpine 镜像，缺缓存即报错。它在独立内部网络和容器文件系统中真实运行生成的 SSH receiver 安装、检查、重复安装和删除，验证 `UsePAM=no` 下公钥认证、拒绝命令执行、错误密钥、密码哈希不重置及保留其他授权；还验证 BusyBox 建号和失败组回收。云角色只挂公钥，客户端私钥仅挂独立家庭客户端。它不会验证 OpenWrt procd 或修改宿主 SSH。

私有实验产物和结果保存在 `.local/integration/pgw-it-*/`。退出时只清理本次标签所属容器、网络、链、数据库副本和生成的秘密；保留镜像。清理前核对每个对象归属，并比较 Docker 对象和 IPv4／IPv6 防火墙规则基线；包计数变化不算规则变化。异常会保留诊断和非秘密配置，清理失败时报告具体对象。

基线比较归一化时间与计数；Docker 首次创建的空 IPv4 raw 表仅在所有链为 ACCEPT 且没有规则时单独记录并接受，未知链或规则仍拒绝。接收端测试在 `.local/integration/pgw-receiver-*/cleanup-ownership.json` 记录本次容器及匿名卷归属，删除容器时一并清理其匿名卷，保留镜像和已有命名卷。

这是全部 AMD64 的单 VM 容器实验。为了在独立命名空间中模拟云 SSH 接收端，实验将云反向监听从宿主桥接网关改为仅连接隔离 WAN 的 SSH 容器 `172.29.240.12`。该容器只增加到本实验云集群 `172.29.62.0/24` 经 WAN 网关的明确路由，不接入 PG bridge，不增加默认路由。L 目标仍为云集群自己的桥接网关 `172.29.62.1`，生成的节点防火墙保持原样；实际部署生成器没有这些拓扑修改。实验仅重写生成的私有产物以关闭 watchdog，使用 Debian 测试循环代替 OpenWrt procd。它不能替代原生 ARM64／AMD64 跨站验证、真实断网分区、物理 watchdog 和 OpenWrt 开机恢复验收。旧主若不能直接跟随新时间线，仅对本次已确认停止的实验副本执行受控重新克隆，并在结果中明确记录；不把它报告为自动 `pg_rewind`。
