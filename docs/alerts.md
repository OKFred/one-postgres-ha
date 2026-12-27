# 飞书机器人与本地日志

控制端每轮通过现有 SSH、Ansible 和工具容器只读采集 PG 17 集群。节点无需安装常驻代理。无需部署 one-monitor，也无需改动现有应用的连接方式。此功能只告警，不改额度、断连接、停写、限速或切主。

## 先在本地预览

在已配置的 Linux 控制端进入项目目录，用 root 运行。菜单入口为 `bash menu.sh` → `10`。一个项目目录对应一个集群，采集只接受默认的 `.local/inventory.yml`，复用已验证的 `.local/known_hosts` 和已保存的 SSH 配置。

```bash
bash ops.sh alerts init
bash ops.sh alerts check
bash ops.sh alerts preview
```

`init` 从[脱敏示例](../config/alerts.example.json)创建私有配置，重复执行保留已有设置。`check` 只校验本地文件。`preview` 读取节点并展示采样、现有告警和待确认的变化，不更新日志和状态，不发飞书。反复预览不会累积确认次数。

## 登记业务库

默认只监控集群。用编辑器修改 `.local/alerts/config.json`，例如给示例库 `demo` 登记 50 GiB 和 15 个连接。保留文件权限 `0600`。

```json
{
  "label": "PG-HA",
  "feishu": false,
  "confirm_samples": 2,
  "disk_free_gib": 20,
  "replica_lag_mib": 64,
  "traffic_mib_s": 50,
  "lock_waiters": 1,
  "databases": {
    "demo": {"storage_gib": 50, "connections": 15}
  }
}
```

库名按实际大小写填写，最长 63 位，支持英文字母、数字和下划线，首位不能是数字。删除一个库的预算会在下轮撤销其告警并记录 `budget_removed`，不会修改数据库或发送恢复消息。暂时不监控业务库就保持 `"databases": {}`。

| 检查项 | 默认行为 |
|---|---|
| 主库与复制 | 可见主库数异常、节点采集失败、缺少流式同步备库、同一集群备库回放落后至少 64 MiB 时告警。观察到主库变化时单独通知 |
| 数据盘 | 任何一台数据盘剩余低于 20 GiB 立即告警 |
| 业务库容量 | 主库上按 `pg_database_size` 计算，达到 80%、90%、100% 分级通知。50 GiB 的例子对应 40、45、50 GiB，达到 100% 立即告警。WAL 和其他库也会占盘，应同时看剩余空间 |
| 业务库连接 | 客户端连接达到预算的 80%、100% 分级通知，排除本次采集连接。统计正在等数据库锁的会话，默认至少 1 个触发。无法看见登记的数据库时单独告警 |
| 入口流量 | 每台 HAProxy 的 `postgres_write` 前端分别统计收发，两次样本之间任一方向平均达到 50 MiB/s 时告警。首次采样、代理重启、计数回退、间隔超过 5 分钟均重新建立基线 |

流量是各节点入口的总量，不能归到单个数据库。此处的连接数是实际 PG 会话，锁等待不等于 PgBouncer 等待。数值是起始建议，按实际基线调整。采集在目标节点调用现有 `pg-admin` 进行本机认证，查询会话使用 [pg_monitor](https://www.postgresql.org/docs/17/predefined-roles.html)，开启只读和超时。只在主库计算名单内的库容量。

## 本地运行和飞书通知

```bash
bash ops.sh alerts check
bash ops.sh alerts run
bash ops.sh alerts status
bash ops.sh alerts log
```

`run` 记录一轮样本和变化，按当前开关发送通知。`status` 查看上次采样时间、上次可见主库、未恢复告警和待重试数量。`log` 输出最近 30 条记录。时间统一使用 UTC。命令未能完整采样、发送失败或另有采集任务运行时返回非零。业务达到阈值看事件和状态，不能只看进程退出码。

需要群通知时，按[飞书自定义机器人指南](https://open.feishu.cn/document/client-docs/bot-v3/add-custom-bot?lang=zh-CN)在目标群创建机器人，建议启用签名校验。若启用关键词，允许 `PG-HA`。确认群成员适合接收集群标签、节点名、登记的库名和告警数值。

```bash
bash ops.sh alerts configure
bash ops.sh alerts check
bash ops.sh alerts test
```

1. 在终端隐藏输入飞书官方 V2 Webhook，接着输入签名密钥。仅在机器人未开启签名时留空。不要把凭据作为命令参数。控制端时钟需准确。
2. `configure` 会把凭据单独保存到 `.local/alerts/feishu.json`，并将 `config.json` 的 `feishu` 改为 `true`。若已有定时任务，下一轮即生效。更换群或密钥前可以先停用定时器。
3. `test` 会实际发送一条测试消息，不采集集群。收到后再考虑启用定时任务。若只需要本地日志，把 `feishu` 改为 `false`。

普通告警和恢复默认连续两次确认。同一等级不重复通知。可见多个主库会立即告警，缺少节点证据时不据此宣告多主问题已恢复。采集失败单独记录，已有业务告警不因丢失采样而解除。

每轮先写本地记录，再合并成一条飞书消息。启用通知后的首轮也会报告仍在持续的告警。网络失败、限流和业务拒绝均保留本地记录，后续轮次按同一事件的最新状态重试，含首次最多 3 次，耗尽后记录 `retry_exhausted`。超长摘要会截断，详情看本地日志。网络超时后重试可能重复送达。

## 定时检查

```bash
bash ops.sh alerts timer enable
bash ops.sh alerts timer status
journalctl -u one-postgres-ha-alerts.service -n 30 --no-pager
bash ops.sh alerts timer disable
```

只在控制端安装 systemd 单元，首次约 60 秒后执行，之后每分钟检查。目录须由 root 管理，路径限英文、数字和 `/._-`。脚本会拒绝不安全的权限、软链接、被修改的单元和其他目录已占用的同名定时器。请确保 SSH 私钥路径已保存，定时任务不继承当前终端临时导出的变量。停用时仅移除本项目定时单元，已开始的本轮可继续完成。

配置、凭据、`state.json` 和 `events.jsonl` 均在控制端的 `.local/alerts/`，目录权限 `0700`，文件 `0600`，已排除在 Git 和 Docker 构建上下文之外。当前日志达到约 2 MiB 后轮转，另留最近两份。日志只保留选定指标和事件，不记录 SQL 文本、密码、Webhook 或飞书响应正文。

控制端断电、Docker 无法启动或本地磁盘写满时，采集与通知都可能中断。可从独立位置检查最后采样时间。清理集群、迁移或删除控制端目录前先停用定时器。
