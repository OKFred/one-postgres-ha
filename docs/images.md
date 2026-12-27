# 镜像发布与拉取部署

本项目使用至少三台独立 Docker Compose 节点，不需要 Docker Swarm。
`install.sh` 通过工具容器运行 Ansible，负责跨节点准备、启动顺序和验收。
单独 `docker compose up -d` 用于已经准备好的节点，不能替代宿主防火墙、watchdog 和 Keepalived 的首次配置。

## 本地镜像复用

安装、滚动更新和 `add-node` 使用同一套检查。每台节点独立判断，已有 inventory 无需修改。
`bash install.sh --plan` 做部署预检，实际镜像检查在执行安装时运行。

| 节点上的检查结果 | 源码模式 `source` | 预构建模式 `prebuilt` |
|---|---|---|
| 校验通过 | 跳过构建 | 跳过拉取 |
| 镜像缺失 | 从锁定源码构建 | 仅拉取配置的完整 digest |
| 镜像不匹配 | 构建一次并复检 | 停止 |
| Docker 异常、探针超时或复检失败 | 停止 | 停止 |

探针按 Compose 解析的引用查找镜像，检查平台，用不可变镜像 ID 启动禁网、只读、非 root 的临时容器，
验证 PG17 二进制和必要工具。探针不挂载数据库目录、凭据或 watchdog。探测期间引用变更会中止部署。

源码模式还核对 PG 小版本、Patroni 与 Python 依赖版本、启动配置和四个项目脚本的 SHA-256。
新镜像包含 Dockerfile 和两份依赖锁用于比对。已有的 17.12 镜像缺少这三份文件时，
仅允许与本次兼容的构建配方和锁文件，通过上述运行检查后复用。旧镜像无法据此追溯基础镜像的原始摘要，
请只复用可信节点上自行构建的镜像。要求按发布摘要部署时请选择 `prebuilt`。

命中缓存时 PG 镜像准备不访问 Registry 或 BuildKit。控制端工具、etcd、HAProxy 和宿主依赖缺失时仍可能联网。
`bash ops.sh tools` 是显式更新工具镜像的命令，常规重复安装无需执行。

## 发布两个自建镜像

发布机器需要 Bash、Git、Docker Buildx、tar、flock，以及能够构建 AMD64 和 ARM64 的 builder。
在 Linux 或 Windows WSL 中运行，先用 Docker 登录目标 Registry。交互输入密码或通过
`--password-stdin` 从独立凭据文件输入，不要把密码放在命令参数、源码或镜像构建参数中。

```bash
docker login YOUR_REGISTRY
bash scripts/publish-images.sh YOUR_REGISTRY/YOUR_NAMESPACE
bash scripts/publish-images.sh YOUR_REGISTRY/YOUR_NAMESPACE --push
```

需要指定已有 builder 时加 `--builder NAME`。脚本不创建云端仓库；目标命名空间和仓库必须已准备好。
两个仓库名分别为 `one-postgres-ha` 和 `one-postgres-ha-tools`。

默认只展示计划。`--push` 从 **Git 已提交 HEAD** 提取镜像源码，发布
`linux/amd64,linux/arm64` 镜像索引；未提交修改及 `.local/`、`.git` 不会进入构建上下文。
修改 Dockerfile 或依赖后，应先提交再发布。

标签格式为 `pg<PG版本>-patroni<Patroni版本>-<提交前12字符>` 和
`pg<PG版本>-<提交前12字符>`。已有目标标签直接停止，不覆盖 `latest` 或复用标签。
认证、网络或服务端查询错误也会停止，避免把查询失败误当成仓库为空。
两个镜像不是原子发布：第二个失败时，第一个可能已经上传，需要检查保留的报告。

构建关闭额外 provenance/SBOM 对象，镜像注明源码提交。索引 digest 与部署片段保存到
忽略的 `.local/publish/`，不包含登录密码。Registry 能否接收多架构索引，以及两种架构的拉取运行，
需要分别做真实验收；云端构建能力与接收本地构建镜像是不同功能。

## 将 etcd 和 HAProxy 复制到国内 Registry

在能访问上游的发布机执行。提前在国内 Registry 创建 `etcd`、`haproxy` 两个私有仓库；发布账号需要推送权限，部署节点只需拉取权限。将下例中的 `registry.example.com/team` 替换为实际地址。Skopeo 会按项目锁定的摘要复制完整多架构索引，ARM64 和 AMD64 共用同一份摘要。[Skopeo 复制选项](https://github.com/podman-container-tools/skopeo/blob/main/docs/skopeo-copy.1.md)

```bash
(
  set -euo pipefail
  source config/versions.env
  prefix=registry.example.com/team
  skopeo login "${prefix%%/*}"
  for origin in "$ETCD_IMAGE" "docker.io/library/$HAPROXY_IMAGE"; do
    digest=${origin##*@}
    repo_tag=${origin%@*}
    repo=${repo_tag%:*}
    dest="$prefix/${repo##*/}:sha256-${digest#sha256:}"
    skopeo copy --all --preserve-digests "docker://$repo@$digest" "docker://$dest"
    hash=$(skopeo inspect --raw "docker://$dest" | sha256sum)
    [[ "sha256:${hash%% *}" == "$digest" ]] || { echo "摘要校验失败：$dest" >&2; exit 1; }
    printf '%s@%s\n' "${dest%:*}" "$digest"
  done
)
```

命令会回读目标索引并核对原始字节的 SHA-256。升级时从新版本的仓库目录重新执行，再更新集群。

## 使用发布镜像安装

国内控制端先登录 Registry。全新交互配置时，如果本机缺少默认工具镜像，可以在构建前粘贴发布记录中的工具镜像完整引用，也可以用下面的环境变量预填。每个目标节点使用执行部署的 Docker 身份登录同一 Registry（使用 sudo 部署时执行 `sudo docker login`）。

```bash
docker login registry.example.com
export HA_TOOLS_IMAGE=registry.example.com/team/one-postgres-ha-tools@sha256:YOUR_TOOLS_INDEX_DIGEST
bash ops.sh configure
```

向导中填写发布的 PG 镜像引用。核心镜像来源可直接填国内仓库前缀、选上游，或输入 `auto` 后填写国内仓库前缀。
自动检测从每台选中的 etcd／HAProxy 节点查询两份固定摘要的镜像清单。国内仓库全部通过就采用，失败时先询问是否探测上游。探测不下载镜像层，实际部署仍取决于 Docker daemon 的网络、证书和拉取权限。

已有 inventory 时，更新私有 `.local/inventory.yml` 的这三项：

```yaml
all:
  vars:
    postgres_image_mode: prebuilt
    postgres_ha_image: registry.example.com/team/one-postgres-ha@sha256:YOUR_PG_INDEX_DIGEST
    core_image_namespace: registry.example.com/team
```

确认三台目标节点都能按上述复制命令输出的完整引用执行 `sudo docker pull`，随后在控制端执行：

```bash
bash install.sh --plan
bash install.sh
```

在三个设置均指向国内 Registry 的预构建部署中，控制端和节点按需拉取缺少的镜像。Keepalived 仍由目标主机的 APT 源提供，安装前检查对应版本可用。留空 `core_image_namespace` 时按项目锁定的上游地址拉取 etcd 和 HAProxy。

这些命令部署或更新集群，不清空已有数据库。确实要得到空集群时，按
[清理与重装](reinstall.md) 先预览并确认执行清理。
