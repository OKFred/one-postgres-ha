#!/usr/bin/env bash
# Interactive control surface; all operations retain their existing backend guards.
set -Eeuo pipefail
umask 077
ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
if (($#)); then
  if [[ $# == 1 && ($1 == --help || $1 == -h) ]]; then
    printf '%s\n' 'Usage: bash menu.sh [--help] -- 用法：bash menu.sh [--help]' \
      'PostgreSQL operations: configure, install, status, verify, nodes, backup, uninstall and download sources -- PostgreSQL 运维菜单：配置、安装、状态、验收、节点、备份、卸载和下载源。' \
      'Run on the controller; use .local/ from this project or existing HA_INVENTORY -- 在控制端运行；配置沿用本项目 .local/，也支持既有 HA_INVENTORY。' \
      'Press Enter with no selection to exit any menu; 0 returns from a submenu -- 主菜单和子菜单直接回车退出；子菜单输入 0 返回。' \
      'Installation and removal require the original confirmation tokens -- 安装和卸载仍需原入口确认；菜单不会自动填写确认令牌。'
    exit 0
  fi
  printf 'ERROR: Usage: bash menu.sh [--help] -- 错误：用法为 bash menu.sh [--help]\n' >&2
  exit 2
fi

ask() {
  # EOF at any prompt exits the menu, including nested menus and confirmations.
  IFS= read -r -p "$1" answer || exit 0
}
run() {
  local script=$1 code
  shift
  printf '\nRunning -- 执行：bash %q' "$script"
  if (($#)); then printf ' %q' "$@"; fi
  printf '\n'
  if (cd -- "$ROOT" && bash "$ROOT/$script" "$@"); then
    printf '\nOperation completed -- 操作完成。\n'
  else
    code=$?
    printf '\nOperation incomplete (exit code %d); check output above, retry or return -- 操作未完成（退出码 %d），请检查上方输出；可重试或返回。\n' "$code" "$code" >&2
  fi
}
confirm() {
  printf '\n%s\n' "$1"
  ask 'Type APPLY to continue; any other input cancels -- 输入 APPLY 执行，其他输入取消：'
  [[ $answer == APPLY ]] && return 0
  printf 'Cancelled -- 已取消。\n'
  return 1
}
node_name() {
  ask 'New replica name registered in the project inventory (empty cancels) -- 输入已登记在本项目 inventory 的新增副本名（留空取消）：'
  node=$answer
  [[ -n $node ]] || return 1
  if [[ ! $node =~ ^[a-z][a-z0-9_-]{0,62}$ ]]; then
    printf 'Invalid node name: start with a lowercase letter; use lowercase letters, digits, underscores or hyphens -- 节点名无效，请使用小写字母开头的字母、数字、下划线或连字符。\n' >&2
    return 1
  fi
}
alerts_menu() {
  while true; do
    printf '%s\n' '' 'Controller alerts -- 控制端告警' \
      '01. Initialize local logs -- 初始化本地日志配置' \
      '02. Configure and enable Feishu -- 配置并启用飞书机器人' \
      '03. Validate settings -- 检查告警配置' \
      '04. Preview without sending -- 只读采集预览（不发送）' \
      '05. Run once -- 执行一轮（按配置通知）' \
      '06. Active alerts -- 当前告警' \
      '07. Recent logs -- 最近日志' \
      '08. Send a test message -- 发送飞书测试消息' \
      '09. Enable timer -- 启用每分钟检查' \
      '10. Disable timer -- 停用定时检查' \
      '11. Timer status -- 定时器状态' \
      '00. Back -- 返回'
    ask 'Choose an option (Enter to exit) -- 请选择（直接回车退出）：'
    case "$answer" in
      '') exit 0 ;;
      1|01) run ops.sh alerts init ;;
      2|02) run ops.sh alerts configure ;;
      3|03) run ops.sh alerts check ;;
      4|04) run ops.sh alerts preview ;;
      5|05) confirm 'Run and notify if enabled -- 执行检查，若启用飞书则按规则通知。' && run ops.sh alerts run ;;
      6|06) run ops.sh alerts status ;;
      7|07) run ops.sh alerts log ;;
      8|08) confirm 'Send to the configured group -- 将向配置的飞书群发送测试消息。' && run ops.sh alerts test ;;
      9|09) confirm 'Install timer and check every minute -- 在控制端安装定时器，每分钟执行并按配置通知。' && run ops.sh alerts timer enable ;;
      10) confirm 'Remove the controller timer -- 移除控制端告警定时器。' && run ops.sh alerts timer disable ;;
      11) run ops.sh alerts timer status ;;
      0|00) return ;;
      *) printf 'Invalid option; choose again -- 输入有误，请重新选择。\n' ;;
    esac
  done
}
install_menu() {
  while true; do
    printf '%s\n' '' 'Install -- 安装' \
      '1. Preview (prepares local credentials) -- 安装预览（准备本地凭据）' \
      '2. Install (requires INSTALL confirmation) -- 执行安装（保留 INSTALL 确认）' \
      '0. Back -- 返回'
    ask 'Choose an option (Enter to exit) -- 请选择（直接回车退出）：'
    case "$answer" in
      '') exit 0 ;;
      1|01) run install.sh --plan ;;
      2|02) run install.sh ;;
      0|00) return ;;
      *) printf 'Invalid option; choose again -- 输入有误，请重新选择。\n' ;;
    esac
  done
}
check_menu() {
  while true; do
    printf '%s\n' '' 'Checks and verification -- 检查与验收' \
      '1. Environment preflight -- 环境预检' \
      '2. Verify cluster -- 集群验收' \
      '0. Back -- 返回'
    ask 'Choose an option (Enter to exit) -- 请选择（直接回车退出）：'
    case "$answer" in
      '') exit 0 ;;
      1|01) run ops.sh preflight ;;
      2|02) run ops.sh verify ;;
      0|00) return ;;
      *) printf 'Invalid option; choose again -- 输入有误，请重新选择。\n' ;;
    esac
  done
}
node_menu() {
  while true; do
    printf '%s\n' '' 'Nodes and HA -- 节点与 HA' \
      '1. Cluster status -- 查看集群状态' \
      '2. Preview adding a PG replica -- 新增 PG 副本预览' \
      '3. Add a PG replica -- 执行新增 PG 副本' \
      '4. Controlled switchover (selects an eligible synchronous replica) -- 受控切主（自动选择合格同步副本）' \
      '5. Preview retiring a PG replica -- 预览退役 PG 副本' \
      '6. Retire a PG replica -- 执行退役 PG 副本' \
      '0. Back -- 返回'
    ask 'Choose an option (Enter to exit) -- 请选择（直接回车退出）：'
    case "$answer" in
      '') exit 0 ;;
      1|01) run ops.sh status ;;
      2|02)
        node_name || continue
        run ops.sh add-node "$node" --plan ;;
      3|03)
        node_name || continue
        confirm 'Clone the registered replica and update proxies; preview first. The etcd membership stays unchanged -- 将克隆已登记的新副本并更新代理；请先查看新增预览。不会增加 etcd 成员。' || continue
        run ops.sh add-node "$node" ;;
      4|04)
        confirm 'Switch the PostgreSQL primary, affecting existing connections; the workflow selects an eligible synchronous replica -- 将切换 PostgreSQL 主库并影响已有连接；目标由既有流程选择合格同步副本。' || continue
        run ops.sh switchover ;;
      5|05)
        node_name || continue
        run ops.sh remove-node "$node" --plan ;;
      6|06)
        node_name || continue
        confirm 'Retire the PostgreSQL-only replica after verifying a different synchronous standby. Data is retained -- 确认其他同步副本可用后，退役这个普通 PG 副本并保留其数据。' || continue
        run ops.sh remove-node "$node" --apply ;;
      0|00) return ;;
      *) printf 'Invalid option; choose again -- 输入有误，请重新选择。\n' ;;
    esac
  done
}
backup_menu() {
  while true; do
    printf '%s\n' '' 'Backup and restore -- 备份与恢复' \
      'Configure an independent backup target first; scope includes all non-template databases and roles -- 需先在本项目配置独立备份目标，处理范围为所有非模板数据库及角色。' \
      '1. Back up the full instance -- 全实例备份' \
      '2. Test restoring the latest backup in isolation (keeps the live cluster intact) -- 最近备份的隔离恢复演练（不覆盖在线集群）' \
      '0. Back -- 返回'
    ask 'Choose an option (Enter to exit) -- 请选择（直接回车退出）：'
    case "$answer" in
      '') exit 0 ;;
      1|01)
        confirm 'Read the live databases and write to the independent backup target, using disk and network resources and applying the existing retention policy -- 将读取在线数据库并写入独立备份目标，产生磁盘与网络负载，并执行既有备份保留策略。' || continue
        run ops.sh backup ;;
      2|02)
        confirm 'Test an isolated restore on the independent backup server; a usable backup and extra space are required -- 将在独立备份服务器执行隔离恢复演练，需要可用备份和额外空间。' || continue
        run ops.sh restore-test ;;
      0|00) return ;;
      *) printf 'Invalid option; choose again -- 输入有误，请重新选择。\n' ;;
    esac
  done
}
uninstall_menu() {
  while true; do
    printf '%s\n' '' 'Uninstall -- 卸载' \
      '1. Preview removal, keep data -- 预览卸载，保留数据' \
      '2. Remove, keep data -- 执行卸载，保留数据' \
      '3. Preview purging all data in this cluster -- 预览彻底清理本集群数据' \
      '4. Purge all data in this cluster (irreversible) -- 执行彻底清理本集群数据（不可恢复）' \
      '0. Back -- 返回'
    ask 'Choose an option (Enter to exit) -- 请选择（直接回车退出）：'
    case "$answer" in
      '') exit 0 ;;
      1|01) run uninstall.sh --plan --keep-data ;;
      2|02) run uninstall.sh --apply --keep-data ;;
      3|03) run uninstall.sh --plan --purge-data ;;
      4|04) run uninstall.sh --apply --purge-data ;;
      0|00) return ;;
      *) printf 'Invalid option; choose again -- 输入有误，请重新选择。\n' ;;
    esac
  done
}

while true; do
  printf '%s\n' '' 'one-postgres-ha operations menu -- one-postgres-ha 运维菜单' \
    '01. Configure -- 配置向导' \
    '02. Install -- 安装' \
    '03. Status -- 状态' \
    '04. Checks and verification -- 检查与验收' \
    '05. Nodes and HA -- 节点与 HA' \
    '06. Backup and restore -- 备份与恢复' \
    '07. Uninstall -- 卸载' \
    '08. Command help -- 命令帮助' \
    '09. Download sources -- 下载源与测速' \
    '10. Feishu alerts and local logs -- 飞书告警与本地日志' \
    '00. Exit -- 退出'
  ask 'Choose an option (Enter to exit) -- 请选择（直接回车退出）：'
  case "$answer" in
    '') exit 0 ;;
    1|01) run ops.sh configure ;;
    2|02) install_menu ;;
    3|03) run ops.sh status ;;
    4|04) check_menu ;;
    5|05) node_menu ;;
    6|06) backup_menu ;;
    7|07) uninstall_menu ;;
    8|08) run ops.sh help ;;
    9|09) run ops.sh sources ;;
    10) alerts_menu ;;
    0|00) exit 0 ;;
    *) printf 'Invalid option; choose again -- 输入有误，请重新选择。\n' ;;
  esac
done
