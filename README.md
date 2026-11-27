# DSH Platform（企业 DSH 管理平台）

面向企业的 [DeepSeek Harness](https://github.com/deepseek-ai)（dsh）管理平台：
**私有化部署、统一身份与权限、带配额与计量的模型网关、按用户隔离的实例、以及可审计的会话轨迹。**

> An enterprise management platform for DeepSeek Harness: private deployment,
> centralized identity, a metered model gateway, isolated per-user instances,
> and auditable conversation trails. MIT licensed.

---

## 为什么需要它

dsh 本身是单个用户手里的编码 Agent。企业要让几十上百人共用，需要回答几个 dsh 不管的问题：
谁可以用、能用到多少、模型密钥放在哪、每个人的工作区如何隔离、出了问题能不能追溯。
DSH Platform 就是这层管控面：它把 dsh 变成"项目 + 用户 + 配额 + 审计"的受管服务，
并且整套东西可以完全部署在内网、不依赖任何外部服务。

## 核心能力

### 统一身份与管控面
- 管理员 / 普通用户两级角色；登录限流、会话、CSRF 双提交、破坏性操作的二次密码确认
- 管理台：总览（用量可视化）、用户、组、项目、技能 / 插件 / 模型、会话审计
- 所有管理动作写入审计表（数据库级追加不可改）

### 项目、配额与用量
- 以"项目"为授权与计费单元；按组授权、按项目分配模型与技能
- 月度 token 配额（按项目时区结算），超额拒绝
- 用量按 项目 / 模型 / 用户 / 时间 多维聚合，仪表盘支持筛选与 CSV 导出

### 实例供给与隔离
- 每个"用户 × 项目"一个 dsh 容器；平台负责创建、路由、就绪探测、回收
- 容器契约：非 root（uid 1000）、只读根文件系统、`cap_drop ALL`、
  `no-new-privileges`、`/tmp` 为 `noexec,nosuid` 的 tmpfs、不暴露宿主端口、
  不挂载 Docker socket
- 实例只通过内部网络访问模型网关；公网只能经 Traefik 的鉴权路由进入

### 模型网关
- 统一上游路由（OpenAI Chat / Anthropic Messages），密钥只在服务端加密保存
- 并发控制、排队与超时、配额判定、请求级计量（输入 / 输出 / 缓存 token）
- `request_id` 一律服务端生成，不信任客户端传入值；幂等落库

### 技能、插件与 Python 包
- 技能包（`SKILL.md` + `requirements.txt`）上传、依赖自动解析与就绪状态
- 插件支持本地 tgz 上传与 npm 源获取，带真实启动探针的兼容性校验
- 项目级 Python 依赖从离线 wheelhouse 安装，运行时不需要外网

### 私有化部署
- 全部组件以镜像交付（`docker save` / `docker load`），模型网关、数据库、缓存、
  边缘代理都在同一套 Compose 里
- 离线 wheelhouse 与插件/技能包均可离线导入，适合隔离网环境

## 信息管控

这是平台相对"直接发 dsh"的核心差异：

| 管控点 | 做法 |
|---|---|
| 会话留痕 | 每个会话的事件流落库，管理员可按项目 / 用户 / 时间检索 |
| 查看受控 | 管理员查看会话内容必须填写原因，查看行为本身写入审计 |
| 敏感信息 | 错误详情先脱敏再落库；模型密钥、平台密钥、实例凭据不进入 overlay、日志与审计 |
| 审计可信 | 审计表追加写、数据库层禁止更新与删除 |
| 用量可控 | 月度 token 配额、每模型并发上限、排队超时；超额直接拒绝 |
| 网络边界 | 实例无宿主端口、无 Docker socket；模型网关只对实例内网开放 |
| 权限收敛 | 项目级授权（组 / 模型 / 技能 / 插件），实例只拿到本项目应得的能力 |

## 架构

```
Browser ──► Traefik (edge) ──► platform-api ──► PostgreSQL / Redis
                │                   │
                │                   ├─► llm-gateway（内网）：路由 / 并发 / 计量
                │                   └─► Docker：每个用户×项目一个 dsh 容器
                └──► /dsh/<public_id>/ ──► 实例容器（鉴权由 Traefik ForwardAuth 完成）
```

细节见 [docs/architecture.md](docs/architecture.md)。

## 快速开始（开发环境）

前置：Docker（含 Compose v2）、Node.js 22+ 与 pnpm、Python 3.12（本地跑测试用）。

```bash
# 1. 准备配置
cp .env.example .env
#    必填：POSTGRES_PASSWORD、PLATFORM_MASTER_KEY、PLATFORM_SERVICE_TOKEN、
#          DSHP_ADMIN_PASSWORD
#    PLATFORM_MASTER_KEY 可用：python -c "import base64,os;print(base64.b64encode(os.urandom(32)).decode())"
#    PLATFORM_SERVICE_TOKEN 可用：python -c "import secrets;print(secrets.token_urlsafe(32))"

# 2. 构建 dsh 运行时镜像（需要能访问 npm 源；可用 NPM_REGISTRY 指定镜像站）
./scripts/build_runtime.sh

# 3. 启动整套服务
docker compose up -d

# 4. 浏览器打开 http://localhost:8080 ，用 DSHP_ADMIN_USERNAME / DSHP_ADMIN_PASSWORD 登录
```

## 目录结构

| 目录 | 内容 |
|---|---|
| `platform_api/` | 控制面 API（FastAPI）：认证、项目、实例、目录、审计、用量 |
| `platform_core/` | 配置、模型、数据库、加密等共享内核 |
| `gateway/` | 模型网关：鉴权、调度、上游转发、流式解析、计量 |
| `worker/` | 后台任务（归档等） |
| `plugin/` | 注入 dsh 的平台插件（Cordis 插件） |
| `web/` | 管理台与门户（React + antd + echarts） |
| `docker/` | 各组件镜像与 Traefik 配置 |
| `scripts/` | 构建、离线 wheelhouse、冒烟与校验脚本 |
| `tests/` | 单元、API 与 PostgreSQL 集成测试 |

## 文档

- [架构说明](docs/architecture.md)
- [平台 API 使用教程](docs/api-tutorial.md)（外部接入方看这一篇）
- [API 使用指南](docs/api-usage-guide.md)（管理端会话、Key、错误码、已验证能力）

## 测试

```bash
./.venv/Scripts/python.exe -m pytest -m "not integration"   # Windows
python -m pytest -m "not integration"                       # Linux
pnpm --dir web test                                         # 前端组件测试
```

## 安全

请不要在 issue 中粘贴密钥、Cookie 或完整的实例日志。发现安全问题请通过仓库的
**Security → Report a vulnerability** 私下报告。部署前请务必阅读
[`.env.example`](.env.example) 中的密钥说明并全部替换为随机值。

## 许可证

[MIT](LICENSE)

---

## English overview

DSH Platform is the control plane that turns DeepSeek Harness into a shared
enterprise service. It provides centralized identity and project-based
entitlements, a metered model gateway with per-project token quotas and
concurrency limits, isolated per-user instances (non-root, read-only root FS,
dropped capabilities, no host ports), and an auditable conversation trail where
even reading a transcript requires a recorded justification. Everything runs
on-premises: images and the Python wheelhouse can be shipped offline, and no
external service is required at runtime. MIT licensed.