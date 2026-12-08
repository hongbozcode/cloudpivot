# Linux Docker Compose 发布与恢复

Compose 启动 Nginx、FastAPI、PostgreSQL 和 Redis，部署容器名均以 `-final` 结尾。Nginx 通过站点端口提供 React 构建产物，将同域 `/api` 转发给项目网络内的 FastAPI。PostgreSQL 保存账号、任务、聊天记录、运行事件和文件元数据。`workspace` 卷保存工作区文件、产物和预览缓存。Redis 缓存使用临时文件系统，可以单独重建。

## 构建与启动

需要 Linux Docker Engine、Docker Compose v2 和 Docker BuildKit。建议使用 Engine 28 或更高版本。旧引擎的回环端口发布仍可能被同一二层网络中的其他主机访问，需要主机入口过滤或隔离网络。在具备前端依赖下载条件的机器构建与后端配套的 React 提交，并记录两个仓库的提交号。`VITE_API_BASE_URL=/api` 将浏览器请求发送到同一站点。

```sh
cd ../cloudpivot-react
npm ci
VITE_API_BASE_URL=/api npm run build
cd ../cloudpivot
mkdir -p docker/deploy/web
cp -a ../cloudpivot-react/dist/. docker/deploy/web/

umask 077
cp docker/deploy/deploy.env.example docker/deploy/deploy.env
cp docker/deploy/platform.env.example docker/deploy/platform.env
openssl rand -hex 32
stat -c '%g' /var/run/docker.sock
```

将生成的数据库密码和 Socket 组 ID 填入 `deploy.env`。在 `platform.env` 填入平台模型 ID、服务地址和 API Key。限制两个文件的权限为 `0600`。升级已有部署时继续使用原 Compose 项目名和数据库密码，以便沿用原有数据卷。已有账号时可以跳过创建运营账号。在后端仓库根目录运行以下命令。

```sh
docker compose --env-file docker/deploy/deploy.env config --quiet
docker compose --env-file docker/deploy/deploy.env build document api nginx
docker compose --env-file docker/deploy/deploy.env up -d --wait
docker compose --env-file docker/deploy/deploy.env exec api python -m api.manage create-operator operator
curl --fail http://127.0.0.1:8080/api/health
```

站点默认发布到 `127.0.0.1:8080`。可通过 SSH 端口转发访问。受控测试环境使用 HTTP 时，在 `deploy.env` 设置 `CLOUDPIVOT_COOKIE_SECURE=false`，使浏览器能保存登录 Cookie。`CLOUDPIVOT_BIND_IP` 与 `CLOUDPIVOT_HTTP_PORT` 控制宿主机上的入口。接入外部 HTTPS 代理时，保留浏览器发送的 `Host` 并关闭外部代理的 SSE 缓冲。将 Compose Nginx 入口限制为只接收该 HTTPS 代理的流量，将 `nginx.conf` 中传给 API 的 `X-Forwarded-Proto` 固定为 `https`，并启用 Secure Cookie。

Nginx 根据 Docker DNS 重新解析 API 地址。设置页和邀请页刷新时使用 React 入口。附件和 Skill 包各支持最多 25 MiB，SSE 按事件向浏览器发送。

FastAPI 通过本机 Docker Socket 启动短命文档容器。读取 Socket 的进程具有 Docker 主机管理权限，应将发布镜像、平台凭据和对 Linux 主机的管理权限限制在可信的部署人员。文档子容器由现有运行器断网启动，通过标准输入接收声明文件，且自身无 Docker Socket 和应用工作区卷。PostgreSQL 和 Redis 在 Compose 项目网络内提供服务。

离线主机可在联网的同架构 Linux 上先构建 Nginx 站点、API 与文档镜像，拉取 PostgreSQL 和 Redis 镜像，再用 `docker save` 和 `docker load` 传输。分别在 `deploy.env` 记录 `CLOUDPIVOT_NGINX_IMAGE`、`CLOUDPIVOT_API_IMAGE`、`CLOUDPIVOT_DOCUMENT_IMAGE`、`CLOUDPIVOT_POSTGRES_IMAGE` 和 `CLOUDPIVOT_REDIS_IMAGE` 对应的离线镜像引用，然后以 `up -d --wait --no-build --pull never` 启动。备份时同时记录镜像 ID 和两个源码提交。

## Langfuse 追踪

在 `platform.env` 中填写 `LANGFUSE_BASE_URL`、`LANGFUSE_PUBLIC_KEY` 和 `LANGFUSE_SECRET_KEY`。地址使用 API 容器能访问的 Langfuse HTTP 入口，密钥从对应的 Langfuse 项目生成。自托管服务使用 Langfuse 4.59.0 或更新版本。更新 API 镜像并重建 API 容器后，发起一次包含工具调用的测试对话，在 Langfuse 的 Traces 页面查看模型和工具调用。

## 单次运行时限

在 `deploy.env` 设置 `CLOUDPIVOT_RUN_TIMEOUT_SECONDS`，默认 `1800` 秒。修改后使用 `docker compose --env-file docker/deploy/deploy.env up -d --wait api` 重建 API。空值、零、负数、小数或非数字会使 API 启动失败，`docker compose --env-file docker/deploy/deploy.env logs api` 会指出配置项需要正整数秒数。工具审批等待计入单次运行时限。超时后，用户可在原任务重试并复用原附件。文档工具时限和 SSE 空闲检测独立计时。

## 重建验收

先用浏览器保存有聊天记录、上传文件与正式产物的任务。记录任务与运行 ID，并记录主文档及截图的 SHA-256。执行以下两次独立重建，每次重建后从原 Nginx 入口访问 `/api/health`，再重新读取同一任务、历史、文件、预览和产物，比较下载哈希。Compose 项目名保持一致，以挂载原数据卷。

```sh
docker compose --env-file docker/deploy/deploy.env up -d --wait --no-deps --force-recreate api
docker compose --env-file docker/deploy/deploy.env up -d --wait --no-deps --force-recreate redis
```

## 备份和恢复

停掉 API，确保数据库中的文件元数据与工作区文件来自同一时间点。将数据库转储、工作区和发布记录一起存到受控的备份位置。保留数据卷时使用 `docker compose down`，`down -v` 会永久删除数据卷。

```sh
umask 077
export COMPOSE_ENV_FILES=docker/deploy/deploy.env
docker compose stop api
docker compose exec -T postgres pg_dump -U cloudpivot -Fc cloudpivot > cloudpivot.pg.dump
docker compose run --rm -T --no-deps --entrypoint tar api -C /agent_files -cf - . > cloudpivot-workspace.tar
docker compose up -d --wait api
```

在新的项目名和空数据卷上恢复。复制一份部署配置，设置空闲端口并恢复对应版本的镜像。下例在启动 API 之前恢复两个数据源。

```sh
export COMPOSE_ENV_FILES=docker/deploy/restore.env
export COMPOSE_PROJECT_NAME=cloudpivot-restore
docker compose up -d --wait postgres redis
docker compose exec -T postgres pg_restore --exit-on-error -U cloudpivot -d cloudpivot < cloudpivot.pg.dump
docker compose run --rm -T --no-deps --entrypoint tar api -C /agent_files -xf - < cloudpivot-workspace.tar
docker compose up -d --wait --no-build
```

验证恢复后的登录、历史、工作区和产物哈希，再切换流量。保存的会话和运行事件由 PostgreSQL 提供，部署期间中断的运行会进入可查询的终态。

## 性能结论

任务 05 的固定流程对照中，按运行复用将每次四个容器减少为一个，端到端中位数缩短约 3.3%，低于 10% 的切换目标。首发采用按复杂调用隔离。自然提示运行出现过超时，固定流程对照与自然提示可靠性分开记录。[性能报告](../../docs/performance/document-container-strategies.md)

[Linux Compose 发布验收记录](acceptance.md)
