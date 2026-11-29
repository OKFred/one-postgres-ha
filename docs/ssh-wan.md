# 三站点 SSH-WAN 隔离实验

本入口服务于“家庭 ARM＋云端 AMD64＋异地 ARM”的**空集群实验**。LAN 安装、VIP、inventory 和现有网页 sshtunnel 不变。它不承担业务迁移，也不把容器测试结果当作物理跨站 HA 验收。

## 信任边界

云节点持有完整数据库、复制凭据及其自己的 etcd／Patroni 身份，能够影响数据库内容、集群配置和可用性。家庭系统管理、其他 LAN 服务不在授权范围内。隔离不能保护云端已有的数据库副本。

主要边界在可信站点：

1. 家庭网关以专用 UID、逐通道密钥运行固定 `-L`／`-R`。目标是数字 IPv4 和固定端口；不读取用户 SSH config，不使用 agent、连接复用、交互会话或动态代理参数。
2. 网关 nftables 只允许该 UID 访问指定 SSH 入口、固定集群目标及本机 DNS。根权限的端点刷新进程独立更新 DDNS 地址，失败保留原规则，不更改已验证的主机密钥。
3. 每台 PG／etcd 使用独立 Docker bridge，关闭 ICC、丢弃 capabilities、只读根文件系统，不挂 Docker socket。宿主同时过滤 `DOCKER-USER` 和 `INPUT`，阻断容器访问其他 LAN、管理端口和 Docker 宿主服务；IPv6 也拒绝。所有容器的 [Docker 内嵌 DNS](https://docs.docker.com/engine/network/#dns-services) 上游显式设为容器自身的 `127.0.0.1`，避免借宿主解析器绕过出站限制，集群域名由 `extra_hosts` 提供，外部解析失败仍须通过隔离实测确认。
4. 三个实验 PG 节点均拒绝普通 TCP SQL 登录，仅放行指定来源的物理复制，运维从可信节点的本地 Unix socket 使用 peer 认证。镜像需要的管理员文件逐节点独立生成，云包没有家庭运维私钥或家庭管理员文件。复制角色只允许物理复制。
5. 对外 Patroni 经过只读健康代理：只允许 `GET`／`HEAD` 的 `/primary`、`/replica`、`/readiness`、`/liveness`、`/patroni`、`/read-only`，剥离认证头，管理操作在可信本地执行。API 直接端口不发布。

云端 SSH 专用账号的 `PermitOpen`／`PermitListen` 是附加限制。即使云端 root 修改它们，家庭 SSH 客户端仍只能连接本地固定反向目标，且有家庭侧防火墙；不能用云端配置代替家庭边界。服务端不能区分相同目标的 `-L` 与 SOCKS 数据通道，因此验收检查的是禁止目标无法到达，不声称能阻止所有客户端创建本地 SOCKS 监听器。

## 拓扑和预备条件

三个数据节点按本地家庭、云端、异地家庭的顺序配置，不能重排已安装实例。每台运行一个 PG／Patroni、一个 etcd 和一个只读健康代理。两地分别主动连接云端，本地还独立主动连接异地；数据与控制各用一条 SSH TCP 会话。

- 可信控制端：Python 3.10+、OpenSSL、OpenSSH client、Bash；没有新的常驻控制服务。
- PG 宿主：Linux systemd、Docker Compose、Bash、Python 3、iptables/ip6tables（含 DOCKER-USER）、iproute2、flock、fuser，以及经单独验证可独占的 `/dev/watchdog`。云节点和异地 SSH 接收端均须准备 OpenSSH server、OpenSSL 和支持 `-e` 的 chpasswd。不会自动安装软件或禁用 watchdog。
- 每台 PG 宿主先从本项目固定源码构建本机架构的镜像：`docker build -t one-postgres-ha:pg17.11-patroni4.1.5 images/postgres`；也可在私有配置 `images.postgres` 指定已验证的多架构索引 digest。单角色包不携带构建工具或控制端源码，不会临时切换到其他镜像。
- 家庭网关：OpenWrt procd、**OpenSSH client**、nftables、nslookup、ubus 和专用可用 UID；异地接收端还需要 OpenSSH server、OpenSSL 和支持 `-e` 的 chpasswd。Dropbear 不自动替换，原有网页隧道不修改。软件准备和公网 SSH 入口须由可信运维人员单独完成。
- `ssh.remote` 必须终止在实际承载远端固定监听的网关，不能填写任意跳板机。SSH 端点既要有明确 IPv4 白名单，也要有独立核对的 known_hosts；不自动信任 ssh-keyscan。
- 三个 Docker 网段必须是不重叠的 RFC1918 `/24`，不与 LAN、路由或其他 Docker 网络重叠。云端集群服务仅绑定 loopback 和自身 bridge 网关，不绑定公网地址。

每个逻辑节点的固定端口由顺序生成：PG `54331–54333`、健康 `58081–58083`、etcd client `23791–23793`、etcd peer `23891–23893`。PG 内部仍是 `5433`。家庭节点只允许来自网关和所属 bridge 的必要流量。未提供业务访问入口或跨网 VIP；空集群验收后另行设计应用入口和可信账号。

如果站点的透明代理会改写 SSH 目的地，须在该代理为专用 UID／SSH 目标配置直连。本项目不会修改 PassWall 或现有网页隧道，也不会把通用代理端口加入白名单；目的地被改写时应连接失败，不能通过放宽白名单绕过。

## 配置、预览和生成

在可信控制端的仓库根目录运行：

```bash
bash ops.sh ssh-wan init
# 编辑 .local/ssh-wan/config.json；示例默认禁用，地址均为文档地址。
# 设置实际节点、独立网段、两个 SSH 端点及已核对的 known_hosts 文件。
# 阅读信任边界后显式设置 experimental=true、trust_cloud_database=true。
bash ops.sh ssh-wan validate
bash ops.sh ssh-wan plan
bash ops.sh ssh-wan render
```

只有 `render` 生成私有密码、CA、节点证书和逐通道 SSH 密钥；以上操作都不远程写入。`.local/` 同时被 Git 与 Docker 构建上下文忽略，实际计划输出也只能存放其中。

首次生成后，重复渲染核对完整文件清单、身份、证书、SSH 公钥和主机密钥，不重置凭据。未知残留、未完成生成、布局变化或密钥变化会拒绝，需保留原产物调查。不要用相同 instance_id 在另一控制端重新生成一套密钥替换已有实例。

## 按角色导出

完整 bundle 含有 CA 签发私钥，**永远不要把它复制到云端**。只导出所需单个角色：

```bash
bash ops.sh ssh-wan export --kind node --name local \
  --output .local/ssh-wan/exports/node-local
bash ops.sh ssh-wan export --kind node --name cloud \
  --output .local/ssh-wan/exports/node-cloud
bash ops.sh ssh-wan export --kind node --name remote \
  --output .local/ssh-wan/exports/node-remote
bash ops.sh ssh-wan export --kind gateway --name local \
  --output .local/ssh-wan/exports/gateway-local
bash ops.sh ssh-wan export --kind gateway --name remote \
  --output .local/ssh-wan/exports/gateway-remote
```

名称对应配置的节点名。每个 node 包只有本节点私有运行凭据；云包只含 SSH 发起方的公钥。家庭 gateway 包仅含自身发起连接的私钥，不含 PG 密码。CA 签发私钥只在可信控制端 `bundle/controller/secrets/ca.key`。

## 安装、状态和卸载

操作明确指定本机的单角色包，不隐式 SSH 到任何服务器。先在独立验证环境执行，以下不能代替现场验收。

1. 把三个 node 导出包分别安全复制到对应节点的暂存目录，先 `bash install.sh --plan`，核对 instance_id、目标路径和固定目标。
2. 节点 root 执行 `bash install.sh --apply --confirm INSTALL-<instance_id>`。安装器验证架构、watchdog、路径、网络和旧身份，再建立本实例规则和 systemd 启动门。先形成三成员 etcd，再等待 PG 建库与复制；首次同步就绪前严格同步提交可能等待。
3. 家庭网关包放到预览给出的 `/opt/one-postgres-ha-wan/<instance_id>/gateway-<name>`，所有文件先属 root、不可组写。OpenWrt 可直接运行 `sh gateway-install.sh --plan`，核对后 `sh gateway-install.sh --apply`；不要求 Python 常驻，也不自动安装软件。专用 procd 服务先建立规则，再启动逐通道 SSH；已有网页隧道实例保留。
4. 节点 `bash status.sh` 检查实际规则和容器；它明确不把容器运行等同于同步提交成功。网关 `sh gateway-install.sh --check` 检查自己的边界。

节点启动门在 Compose 之前加载并检查防火墙，容器用 `on-failure:5`，不会在 Docker daemon 重启时绕过启动门自动拉起。不会修改全局 docker.service 依赖。恢复后仍须确认复制、同步提交和应用重连。

每个导出包都有卸载预览；节点默认保留数据、凭据和身份：

```bash
bash uninstall.sh --plan
bash uninstall.sh --apply --confirm UNINSTALL-<instance_id>
# 仅销毁本实验实例的数据与导出副本；先预览，不能回退。
bash uninstall.sh --plan --purge-data
bash uninstall.sh --apply --purge-data --confirm PURGE-<instance_id>
```

网关直接 `sh gateway-install.sh --plan` 查看归属，再 `sh gateway-install.sh --remove`，只撤销本实例的进程、procd 服务、防火墙表及专用账号／授权，保留私有包供检查。完整撤销须先移除两个家庭 gateway，再分别卸载三个 node；单个包只操作本机角色。根目录 LAN 卸载命令不接管本实验。未知目录、身份漂移、外来网络附着、嵌套挂载会拒绝清理；不删除 Docker 镜像，不刷新全局规则，不操作其他集群。节点安装／卸载使用本实例互斥锁，锁文件仅位于易失的 `/run/lock`。

## 验收

```bash
python3 -B tests/ssh-wan/test-model.py
python3 -B tests/ssh-wan/test-controller.py
python3 -B tests/ssh-wan/test-lifecycle.py
python3 -B tests/ssh-wan/test-lab-driver.py
python3 -B tests/ssh-wan/test-receiver-unit.py
python3 -B tests/test-ssh-wan-render.py
python3 -B tests/test-security-runtime.py
# 只在无业务容器的独立 Linux Docker VM，以 root 运行：
bash tests/ssh-wan/integration.sh --disposable-vm
# 主协议实验清理完成后，验证 SSH 接收端安装与撤销：
python3 tests/ssh-wan/test-receiver.py --disposable-vm
```

集成实验不读取现场 inventory，拒绝 Docker Desktop，使用模拟 LAN 的路由器、NAS、Cockpit 和 SSH 端口验证拒绝；同时以 PG 运行账号在数据库容器内检查相同目标和宿主网关。覆盖固定转发、etcd mTLS、复制、只读 API、断线恢复、严格同步停写及已停止旧主后的切换。测试仅清理自己的标签、网络和链，并比较清理前后基线；说明见 [隔离测试](../tests/ssh-wan/README.md)。

容器实验显式关闭实验副本的 watchdog，以 Debian 测试进程替代 OpenWrt procd，并对云反向监听做命名空间适配。**它不验证物理 watchdog、真实 OpenWrt 启动／防火墙重载、DDNS 公网链路或原生混合架构 WAN 故障。**这些必须分别验收；同步等待、复制延迟、WAL／磁盘增长和共享供电故障仍需监控。当前禁用 pg_rewind，旧主分叉后保留数据，须受控重新克隆，不能承诺自动恢复。

设计依据：[OpenSSH 转发限制](https://man.openbsd.org/sshd_config#PermitOpen)、[Docker 的 DOCKER-USER 与 DNAT](https://docs.docker.com/engine/network/firewall-iptables/)、[Patroni 安全模型](https://patroni.readthedocs.io/en/latest/security.html)。
