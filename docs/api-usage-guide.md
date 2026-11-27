# API 使用指南（基于运行中的 `dshp` 栈实测，2026-11-26）

所有示例的基础地址都是 `http://localhost:8080`（栈的 Traefik 入口）。
`8000/8001` 是容器内部端口，刻意不对外发布。

**写作原则：下面每一条都在当时运行中的栈上实际观察过；没有验证的会标
`未验证` 或 `不可用`，而不是写成"能用"。**

> 版本说明：项目 Key 的请求字段（`label`）与第 5 节的模型调用结论在
> 2026-11-27 补测过，其余结论以 2026-11-26 的验证为准。

## 1. 管理端（浏览器会话）

```bash
# 1. 登录：响应会同时下发会话 cookie 和 CSRF cookie。
curl -c jar -X POST http://localhost:8080/api/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"username":"admin","password":"..."}'

# 2. 所有非安全方法（POST/PUT/PATCH/DELETE）都必须回传 CSRF token。
CSRF=$(grep dshp_csrf jar | awk '{print $7}')

curl -b jar -X POST http://localhost:8080/api/admin/projects \
  -H "X-CSRF-Token: $CSRF" -H 'Content-Type: application/json' \
  -d '{"key":"demo","name":"Demo"}'
```

破坏性操作（`/api/admin/users` 下的任何写操作）还要求先做一次近期的密码确认：

```bash
curl -b jar -X POST http://localhost:8080/api/auth/reauth \
  -H "X-CSRF-Token: $CSRF" -H 'Content-Type: application/json' \
  -d '{"password":"..."}'
```

常用的管理接口：`/api/admin/projects`、
`/api/admin/projects/{id}/grants`（原子写入，一个事务）、
`/api/admin/projects/{id}/api-keys`、`/api/admin/{skills,plugins,models,wheels}`。

## 2. 项目 API Key（机器凭证）

```bash
curl -b jar -X POST http://localhost:8080/api/admin/projects/$PID/api-keys \
  -H "X-CSRF-Token: $CSRF" -H 'Content-Type: application/json' \
  -d '{"label":"ci"}'
# 201 -> {"key": "pkp_...", "item": {...}}   明文只返回这一次，库里只存哈希
```

已验证：签发返回 `201` 和 `pkp_` 前缀的明文 key，`label` 原样保存；
`POST .../api-keys/{key_id}/revoke` 返回 `200`。

## 3. 机器接口（`/api/integration/*`）—— 仅 Bearer

这些路由从不读会话 cookie；key 同时标识项目和它的服务账号。
按设计豁免 CSRF。

```bash
KEY=pkp_...
curl -X POST http://localhost:8080/api/integration/open -H "Authorization: Bearer $KEY"
# -> 202 {"public_id":"...","state":"stopped","status_url":"/api/integration/instance"}

curl http://localhost:8080/api/integration/instance -H "Authorization: Bearer $KEY"
# -> 200，返回项目、配额、实例状态（已验证能到达 "running"）

curl -X POST http://localhost:8080/api/integration/stop -H "Authorization: Bearer $KEY"
# -> 202
```

记法：`open` 负责创建或复用项目实例；`instance` 查状态和配额；`stop` 拆容器。

## 4. 访问实例 —— 通过

调用方用 `/dsh/<public-id>/` 加同一个 Bearer key 访问；Traefik 的
ForwardAuth 授权后会注入实例的 dsh cookie。在运行中的栈上实测：

| 请求 | 结果 |
|---|---|
| `GET /dsh/<id>/` 带合法 key | **200**，返回 dsh 页面 |
| 同上，换成未知 key | **401** |
| 同上，不带 Authorization | **401** |

授权依据是**项目归属**（`instance.project_id` 等于 key 所属项目），
而不是实例归属：实例通常从管理端开通，`user_id` 是管理员。
早前要求两者相等，导致所有外部调用方拿到 403，和"key 无效"无法区分；
已在 `platform_api/api/internal_public.py` 修复并补了回归测试。

## 5. 模型调用

- 公网入口**没有** `/gw` 路由：`GET /gw/...` 会落到平台 SPA 返回首页 HTML，
  `POST /gw/...` 会被 CSRF 中间件拒绝（`403 csrf_failed`）。模型网关只绑定
  实例内网地址 `172.29.0.20:8000`（`http://llm-gateway:8000/gw/...`），
  对外不可达。
- 运行栈中的模型路由是 `qwen3.8-27b`（openai-chat），上游
  `<上游地址>`。
- 外部 key 的模型调用路径是**经由实例**：`open` 启动实例 → 对
  `/dsh/<public_id>/...` 的每个请求带 `Authorization: Bearer pkp_...` →
  在实例里发消息；平台 ForwardAuth 注入实例的 dsh cookie，模型调用由实例
  自己发起并落库。2026-11-27 实测：在一个已授权模型的项目实例上问一句
  "1+1 等于几"，回复正常返回，随后 `usage_records` 新增两条 `ok` 记录
  （10 374/78 与 199/331 tokens，quota 10 452 / 530）。
- 普通浏览器只凭 Key 打不开实例（导航请求带不了头，`401`）；人走门户会话，
  机器按上面的方式带头发请求。完整接入步骤见
  [平台 API 使用教程](api-tutorial.md)。

## 6. 错误信封

所有失败都是 `{"error":{"code","message","request_id"}}`；
当服务端能说清是什么挡住了操作时会附带 `detail`（例如
`409 user_in_use` / `model_in_use` / `wheel_in_use` 的按表计数，
或 `409 group_in_use` / `skill_in_use` / `plugin_in_use` 里挡路的项目）。

外部调用方需要处理的错误码：`invalid_api_key`、`reauth_required`、
`csrf_failed`、`quota_exceeded`、`project_archived`、`*_in_use`。

## 7. 已验证清单

| 能力 | 状态 |
|---|---|
| 管理端登录 + CSRF | 通过 |
| 破坏性操作的二次密码确认 | 通过 |
| 授权项原子保存（grants） | 通过（API 测试 + 实机） |
| 项目 Key 签发 | 通过 |
| `/api/integration/open` / `instance` / `stop` | 通过 |
| `/dsh/<id>/` 带 Bearer key | 通过（200；错误 key 401） |
| 经由实例的模型调用（内网） | 通过（有用量记录为证） |
| 由外部 key 端到端驱动模型调用 | 通过（Key 打开实例 → 对话 → 两条用量记录落库）；浏览器不能只凭 Key 打开，需带请求头或走门户 |