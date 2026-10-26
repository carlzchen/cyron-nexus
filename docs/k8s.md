# Kubernetes（Docker Desktop）+ Kuboard 部署

> 这是**本机开发/演示**用的单节点部署，只覆盖 compose 的 `core` profile；`ops`（Langfuse）不在清单里。
> 清单用 kustomize 组织：`deploy/k8s/base/` + `deploy/k8s/overlays/docker-desktop/`。
> 生产部署（多副本、TLS、Ingress、备份、外部数据库）不在本任务范围内。

## 1. 清单映射

| compose service | Kubernetes 对象 | 镜像 / 说明 |
|---|---|---|
| postgres | StatefulSet + PVC + 2 个 Service | `pgvector/pgvector:pg16`，数据在 `data` PVC |
| redis | StatefulSet + PVC + 2 个 Service | `redis:7.4-alpine`，密码来自 Secret |
| rabbitmq | StatefulSet + PVC + 2 个 Service | `rabbitmq:3.13-management-alpine` |
| minio | StatefulSet + PVC + 2 个 Service | `pgsty/minio:latest`，控制台 9001 |
| neo4j | StatefulSet + PVC + 2 个 Service | `neo4j:5.26-community` |
| migrate | Job（一次性） | `nexus/agent:dev`，`python -m nexus_common.bootstrap`；唯一拿到 superuser/owner 凭据的工作负载 |
| gateway / ingest / registry / graph / rules / agent | Deployment + Service | `nexus/<svc>:dev`，HTTP 探针 `/readyz`、`/healthz` |
| ingest-worker / parse-worker / extract-worker / registry-worker / graph-worker / agent-run-worker / agent-control-worker | Deployment | `nexus/<svc>:dev`；启动前由 initContainer 等 `migrate` 完成 |
| web | Deployment + Service | `nexus/web:dev`（由 `deploy/k8s/web/Dockerfile` 构建） |

- 所有 `nexus/*` 镜像都是本机构建的，清单里 `imagePullPolicy: Never`：**先 build，再 apply**。
- `postgres`、`redis`、`rabbitmq`、`minio`、`neo4j` 同时有普通 Service（保持 compose 里的 DNS 名 `postgres`、`redis`……）和 `<name>-headless`（StatefulSet 的 `serviceName`）。
- 内存 `resources.limits.memory` 取自 compose 的 `mem_limit`，`requests` 为其一半；`migrate` 在 compose 里没有 `mem_limit`，给 512Mi。
- 非密钥配置由 `base/config/common.env` 生成 ConfigMap `nexus-common-env`（内容与 `deploy/compose/env/common.env` 一致）。
- 密钥由 overlay 的 `secretGenerator` 在 apply 时从 `.env` 生成 Secret `nexus-secrets`；清单里没有任何密码/令牌字面量。应用容器只引用各自需要的键，superuser/owner 凭据只注入 `migrate` Job。

## 2. 用户本人操作（一次性准备）

以下步骤需要你自己在 Docker Desktop / 终端里执行。

### 2.1 启用 Docker Desktop 的 Kubernetes

1. 打开 Docker Desktop → **Settings → Resources**，把 Memory 调到 **8 GB**（与 `docs/dev-setup.md` 的内存预算一致）。
2. **Settings → Kubernetes → Enable Kubernetes** → **Apply & Restart**。
3. 等左下角 Kubernetes 变成绿色，确认：
   ```bash
   kubectl config current-context      # 应为 docker-desktop
   kubectl get nodes                   # 应为 Ready
   ```

### 2.2 准备 `.env`

如果还没有 `.env`：

```bash
make env
```

然后按需填入 DeepSeek / 企查查 key。`.env` 已被根目录 `.gitignore` 忽略，**不要提交**。

### 2.3 构建本机镜像

`imagePullPolicy: Never` 依赖 Docker Desktop 的本地镜像缓存：

```bash
# core profile 的全部 nexus/*:dev 服务镜像（gateway、各 worker、agent……）
docker compose --env-file .env -f deploy/compose/docker-compose.yml --profile core build

# web 在 compose 里是 node + bind mount；Kubernetes 访问不到 Mac 文件系统，所以单独构建
docker build -f deploy/k8s/web/Dockerfile -t nexus/web:dev .
```

确认镜像存在：

```bash
docker images | grep '^nexus/'
```

### 2.4 把 `.env` 交给 secretGenerator

```bash
cp .env deploy/k8s/overlays/docker-desktop/.env
```

`deploy/k8s/overlays/docker-desktop/.env` 同样被 `.gitignore` 的 `.env` 规则忽略；**不要提交，也不要把它改成别的名字后提交**。
重新部署前如果改了根目录 `.env`，需要再次复制。

### 2.5（可选）安装 Kuboard v3

官方 `kuboard v3` 的 Docker 运行方式（macOS 路径用 `$HOME`）：

```bash
docker run -d \
  --restart=unless-stopped \
  --name=kuboard \
  -p 10080:80/tcp \
  -p 10081:10081/tcp \
  -e KUBOARD_ENDPOINT="http://127.0.0.1:10080" \
  -e KUBOARD_AGENT_SERVER_TCP_PORT="10081" \
  -v "$HOME/kuboard-data:/data" \
  eipwork/kuboard:v3
```

浏览器打开 <http://localhost:10080>，初始账号 `admin` / 密码 `Kuboard123`（首次登录请改密码）。
Kuboard 只读展示 / 简单运维用，命令行 `kubectl` 仍然是准绳。

## 3. 部署

```bash
# 只渲染、不提交给集群（检查 Secret 名字、镜像、探针）
kubectl kustomize deploy/k8s/overlays/docker-desktop | less

# 应用（会创建 namespace nexus、ConfigMap、Secret、StatefulSet、Job、Deployment、Service）
kubectl apply -k deploy/k8s/overlays/docker-desktop

# 观察启动；migrate 先跑，应用容器会等它完成
kubectl -n nexus get pods -w
kubectl -n nexus wait --for=condition=complete job/migrate --timeout=15m
```

全部就绪：

```bash
kubectl -n nexus get deploy,statefulset,job,pod
kubectl -n nexus get pvc
```

访问（compose 里的 127.0.0.1 端口改成 port-forward）：

```bash
# gateway：http://localhost:8000/api/v1/...
kubectl -n nexus port-forward svc/gateway 8000:8000

# web：http://localhost:5173
kubectl -n nexus port-forward svc/web 5173:5173

# 可选：MinIO 控制台 9001、Neo4j Browser 7474
kubectl -n nexus port-forward svc/minio 9001:9001
kubectl -n nexus port-forward svc/neo4j 7474:7474
```

上面的 `port-forward` 每个各开一个终端，断开后重跑即可。验证：

```bash
curl -fsS http://localhost:8000/healthz
curl -fsS http://localhost:8000/readyz
curl -fsS http://localhost:8000/api/v1/healthz
```

## 4. 在 Kuboard 里导入集群

1. 登录 Kuboard → 选择 **集群** → **导入集群**（或“添加集群”）。
2. 取本机 kubeconfig：
   ```bash
   kubectl config view --minify --raw
   ```
   把输出的 YAML 粘贴进去（或上传 `~/.kube/config`）。
3. Docker Desktop 的 API server 地址通常是 `https://127.0.0.1:<端口>`。Kuboard 容器里的 `127.0.0.1` 不是你的 Mac，需要把 `server:` 改成：
   - `https://kubernetes.docker.internal:6443`（Docker Desktop 常见地址），或
   - `https://host.docker.internal:<kubeconfig 里的端口>`。
   证书字段（`certificate-authority-data`、client 证书/密钥）保持原样。
4. 保存后 Kuboard 会在集群里部署 agent；等 agent Pod 变成 Running，就能看到 `nexus` namespace。
5. 如果一直“连接失败”，先在宿主机确认 `kubectl get nodes` 正常，再看 Kuboard 容器日志：
   ```bash
   docker logs --tail=100 kuboard
   ```

## 5. 更新与回滚

### 5.1 只更新代码（镜像）

```bash
# 重新构建某个服务
docker compose --env-file .env -f deploy/compose/docker-compose.yml --profile core build gateway

# 让 Deployment 重新拉本地镜像（imagePullPolicy: Never 会直接用新 image ID）
kubectl -n nexus rollout restart deployment/gateway
kubectl -n nexus rollout status deployment/gateway --timeout=5m
```

### 5.2 更新清单

修改 `deploy/k8s/` 后：

```bash
kubectl apply -k deploy/k8s/overlays/docker-desktop
```

### 5.3 回滚一次发布

```bash
kubectl -n nexus rollout history deployment/gateway
kubectl -n nexus rollout undo deployment/gateway
kubectl -n nexus rollout status deployment/gateway --timeout=5m
```

StatefulSet 的滚动回滚用 `kubectl -n nexus rollout undo statefulset/<name>`；数据库 schema 的回滚不在本清单范围内（见 `db/migrations/*.down.sql`）。

### 5.4 回滚清单到旧版本

```bash
git log --oneline -- deploy/k8s
git checkout <好的 commit> -- deploy/k8s
kubectl apply -k deploy/k8s/overlays/docker-desktop
# 验证后把工作区恢复到当前分支：
git checkout HEAD -- deploy/k8s
```

### 5.5 重跑一次性 migrate

Job 完成后再次 `apply` 不会自动重跑（这是 Kubernetes Job 的语义）：

```bash
kubectl -n nexus delete job migrate
kubectl apply -k deploy/k8s/overlays/docker-desktop
kubectl -n nexus wait --for=condition=complete job/migrate --timeout=15m
```

### 5.6 卸载

只删除工作负载、保留 PVC 里的数据：

```bash
kubectl -n nexus delete deployment,statefulset,job,service --all
# PVC（postgres/neo4j/minio/rabbitmq/redis/hf-cache）仍然存在，下次 apply 会复用
```

完全卸载（**会删数据**）：

```bash
kubectl delete -k deploy/k8s/overlays/docker-desktop
```

因为 kustomization 里包含 Namespace，`kubectl delete -k` 会连同 `nexus` namespace 一起删除，namespace 里的 PVC/PV 数据也随之删除（取决于存储类的 reclaimPolicy）。确认不再需要 Postgres/Neo4j/MinIO 里的数据后再执行。

## 6. 故障排查

| 现象 | 原因 / 处理 |
|---|---|
| Pod `ErrImageNeverPull` / `ImagePullBackOff` | 镜像没构建或 tag 不对。跑 2.3 的 build，`docker images` 确认 `nexus/<svc>:dev` 存在；Docker Desktop 的 Kubernetes 和 `docker` 共用本地镜像。 |
| `migrate` 一直 Pending | `wait-for-infra` 在等 postgres/neo4j/minio；看 `kubectl -n nexus logs job/migrate -c wait-for-infra`。 |
| `migrate` CrashLoopBackOff | `kubectl -n nexus logs job/migrate`；最常见是 `.env` 没复制或缺少 `PG_SUPERUSER_PASSWORD` / `NEXUS_OWNER_DB_PASSWORD`。修好后删 Job 再 apply（5.5）。 |
| 应用 Pod 卡在 `Init:0/1` | 正常在等 `migrate` 完成；`kubectl -n nexus logs <pod> -c wait-for-migrate`。 |
| Pod `Pending`，事件里 memory 不足 | Docker Desktop 内存不够。把 Settings → Resources 调到 8 GB，或临时把某些 worker 的 `replicas` 设为 0。 |
| 应用能启动但调不到宿主机 model_server/MinerU | 清单通过 `host.docker.internal` 访问宿主机服务；确认 `docs/dev-setup.md` 里的本机服务在跑。Docker Desktop 的 Kubernetes 一般能解析该名字，失败时在 Pod 内用 `getent hosts host.docker.internal` 检查。 |
| web 页面空白 / 502 | 先确认 `gateway` Pod Ready；web 的 `NEXUS_GATEWAY_URL` 是 `http://gateway:8000`，需要通过 port-forward 从浏览器访问。 |
| Secret 改了不生效 | `secretGenerator` 在 apply 时读取 `deploy/k8s/overlays/docker-desktop/.env`；重新复制根 `.env` 后再 `kubectl apply -k`，并 `rollout restart` 相关 Deployment。 |

## 7. 安全说明

- **不要把任何密码写进 `deploy/k8s/`**。密钥只存在于根目录 `.env` 和 apply 时生成的 Secret `nexus-secrets` 里；`secretGenerator` 的输入固定是 overlay 下被 git 忽略的 `.env`。
- `nexus-common-env` ConfigMap 只放非敏感地址/开关。
- 应用容器只引用 `NEXUS_APP_DB_PASSWORD` 等应用级密钥；`PG_SUPERUSER_PASSWORD`、`NEXUS_OWNER_DB_PASSWORD` 只出现在 `migrate` Job 中，符合“只有一次性 bootstrap 拿 superuser/owner 连接串”的约定。
- 这套清单是单副本、无 TLS、无网络策略的开发环境，不要直接当生产部署使用。

## 8. 与 compose 的差异

| compose | Kubernetes | 原因 |
|---|---|---|
| `depends_on: service_completed_successfully` | `initContainers.wait-for-migrate` 轮询 `public.orgs` | K8s 没有 compose 式依赖；轮询数据库标记比“只等端口”可靠 |
| `env_file: ../../.env` | Secret + 显式 `secretKeyRef` | 不把 `.env` 打进镜像/清单 |
| web 的 bind mount | `nexus/web:dev` 镜像 | Pod 访问不到 Mac 的仓库目录 |
| `ports: 127.0.0.1:8000` | `kubectl port-forward svc/gateway` | 单节点开发环境不需要 Ingress |
| `mem_limit` | `resources.requests/limits.memory` | 调度与 OOM 行为由 kubelet 管理 |
