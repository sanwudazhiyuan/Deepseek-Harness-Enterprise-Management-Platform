# 平台 API 使用教程

面向需要从外部接入平台的同事（脚本、服务、自动化）。跟着第 2 节走一遍就能拿到
一个可对话的 dsh 实例，并看到这次对话产生的用量。

---

## 1. 先弄清一把 Key 能做什么

管理员在 **管理台 → 项目 → API Key** 里生成的项目 Key（`pkp_` 开头，明文只显示
一次）。它的定位是"项目服务账号"，能力边界如下：

| 能做 | 怎么做 |
|---|---|
| 启动 / 查询 / 停止本项目的实例 | `/api/integration/open`、`/instance`、`/stop` |
| 以机器身份访问本项目实例里的 dsh 界面 | 对 `/dsh/<public_id>/...` 的**每个**请求都带 `Authorization: Bearer <KEY>` |
| 触发模型调用 | 在实例里发消息即可，模型调用由实例内的 dsh 发起，平台自动鉴权并记账 |
| 查看用量 | 管理台 **总览** 页面，按项目 / 模型筛选 |

| 不能做 | 说明 |
|---|---|
| 用 Key 直接调 OpenAI 形状的模型接口 | 公网入口没有 `/gw` 路由：`GET /gw/...` 会返回平台首页 HTML，`POST /gw/...` 会被 CSRF 中间件拒绝（`403 csrf_failed`）。模型网关只在实例内网可达 |
| 只凭 Key 用普通浏览器打开实例 | 浏览器地址栏无法给导航请求加请求头，会得到 `401`。人使用请走门户登录；机器使用见 2.3 |

一句话：**Key 决定"能不能进这个实例"，模型调用由实例自己做。**

## 2. 五分钟跑通

下面所有命令的 `BASE` 都是平台入口，例如 `http://10.0.0.10:8350`；示例输出里的
id 换成你自己的。

```bash
BASE=http://10.0.0.10:8350
KEY=pkp_xxxxxxxx_yyyyyyyyyyyyyyyy
```

### 2.1 启动实例

```bash
curl -X POST "$BASE/api/integration/open" -H "Authorization: Bearer $KEY"
```

```json
{"public_id":"01a1f952-0f42-7878-9ffd-830fde1850e1","state":"stopped","status_url":"/api/integration/instance"}
```

- 启动是异步的：返回 `202`，`state` 是**调用前**的状态，不要拿它判断成败。
- 重复调用是幂等的：已经在运行的实例会被直接复用。

### 2.2 等实例就绪

```bash
curl "$BASE/api/integration/instance" -H "Authorization: Bearer $KEY"
```

```json
{
  "public_id": "01a1f952-0f42-7878-9ffd-830fde1850e1",
  "project": {"id": "...", "key": "112233", "name": "Test"},
  "quota": {"period_start": "2026-11-01", "token_limit": 100000000,
            "token_used": 731601, "reset_at": "2026-11-30T16:00:00+00:00", "exhausted": false},
  "instance": {"state": "running", "started_at": "2026-11-27T03:07:15Z", "error": null},
  "links": {"open": "/dsh/01a1f952-0f42-7878-9ffd-830fde1850e1/"}
}
```

建议每 2 秒轮询一次，最多等 120 秒。`state` 的取值：

| state | 含义 | 你该做什么 |
|---|---|---|
| `provisioning` / `starting` | 正在创建或启动 | 继续轮询 |
| `running` | 可用 | 进入下一步 |
| `stale` | 配置已变更，容器仍是旧配置 | 可继续用，或再调一次 `open` 重启 |
| `stopped` | 已停止 | 调 `open` |
| `error` | 启动失败 | 把 `instance.error` 反馈给管理员，看实例日志 |

### 2.3 打开实例

```bash
curl -H "Authorization: Bearer $KEY" \
  "$BASE/dsh/01a1f952-0f42-7878-9ffd-830fde1850e1/"
```

返回 `200` 和 dsh 的 HTML（`<title>DeepSeek Harness</title>`）。

要点：**该路径下的每个请求都要带这个头**，包括 JS、CSS 和后续接口；平台鉴权通过后
会替你把实例自己的登录 cookie 注入进去，所以同一个头能从页面一直用到对话接口。

### 2.4 在实例里对话

**人**：登录门户 → 我的项目 → 打开，进入 dsh 后直接对话。

**脚本**：用任何能给请求加头的 HTTP 客户端或浏览器自动化。下面这段 Playwright
能复现"带 Key 打开实例并说一句话"：

```js
import { chromium } from '@playwright/test'

const key = process.env.PLATFORM_KEY
const browser = await chromium.launch()
const context = await browser.newContext({
  extraHTTPHeaders: { Authorization: `Bearer ${key}` },
})
const page = await context.newPage()
await page.goto(`${process.env.PLATFORM_BASE}/dsh/${process.env.PUBLIC_ID}/`)
await page.locator('[contenteditable="true"]').last().fill('用一句话回答：1+1 等于几？')
await page.keyboard.press('Enter')
await page.waitForTimeout(15000)   // 实际接入请等待具体的完成信号
await browser.close()
```

对话发出后，模型调用由实例完成，回复里会显示本次消耗的 token。**每次调用都会写入
用量**，管理员在"总览"里能按项目和模型看到调用次数、Tokens 和失败数。

### 2.5 停止实例

```bash
curl -X POST "$BASE/api/integration/stop" -H "Authorization: Bearer $KEY"
# -> 202
```

实例是项目级的、按用户隔离的容器；不用时停掉可以释放资源。

## 3. 接口速查

| 方法 | 路径 | 作用 | 成功 |
|---|---|---|---|
| POST | `/api/integration/open` | 启动或复用实例 | 202 |
| GET | `/api/integration/instance` | 项目、配额、实例状态 | 200 |
| POST | `/api/integration/stop` | 停止实例 | 202 |
| GET | `/dsh/<public_id>/...` | 实例内容（需请求头） | 200 |

错误信封统一为：

```json
{"error": {"code": "invalid_api_key", "message": "...", "request_id": "..."}}
```

## 4. 排查清单

| 现象 | 常见原因 | 处理 |
|---|---|---|
| `401` | 没带 `Authorization` 头、Key 写错、Key 已吊销、项目服务账号被移除 | 检查头与 Key；联系管理员确认 Key 状态 |
| `403` | Key 所属项目与实例所属项目不一致；项目已归档；账号无项目访问权 | 用本项目的 Key，确认项目状态 |
| `404` | `public_id` 不存在，或实例不在可服务状态 | 先 `open` 再取一次 `/instance` |
| `503` | 实例正在停止或启动失败 | 稍后重试；持续出现请看 `instance.error` |
| `403 csrf_failed` | 你在调用平台的写接口（例如 `POST /gw/...`） | 那些接口不对接外部 Key，按第 1 节的能力边界处理 |
| 浏览器打开实例 `401` | 浏览器无法给导航请求加头 | 人走门户登录；机器按 2.3 带头发请求 |

## 5. 安全注意事项

- Key 等于项目的服务账号，只放在服务端或密钥管理里，不要写进前端代码或仓库。
- 用 `Authorization` 头传 Key，不要拼进 URL（会进访问日志和浏览器历史）。
- 每个集成单独一把 Key，`label` 写清用途；怀疑泄露立即在管理台吊销并重新生成。
- Key 的明文只在生成时显示一次，之后只能看到前缀。

## 6. 管理员侧接口

浏览器会话、CSRF、破坏性操作的二次确认、管理接口清单，见
[API 使用指南](api-usage-guide.md)。