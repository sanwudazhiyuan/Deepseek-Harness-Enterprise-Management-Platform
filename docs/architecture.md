# DSH 平台 — 架构图与功能设计（通俗版）

- **更新时间：** 2026-11-12
- **进度：** M0–M6 已建并通过测试。图里每块都标了状态。
- **配套交付：** `docs/architecture.docx`（Word 版，内嵌 PNG 图）；`docs/images/*.png`（4x 高分辨率渲染图）。
- **图例：** `已建` = 现在就能跑、有测试 · `规划` = 设计好了、还没接线。

## 这个平台是干嘛的？

让一个团队的人，打开浏览器就能用上 DeepSeek Harness（简称 `dsh`，一个 AI 助手工具），
并且做到：**每个项目能用哪些技能/插件/模型是规定好的、每月用了多少 token 有数、
大家排队公平不插队、谁干了什么都有记录。**

关键一点：**我们不修改 dsh 本身**。每个人在每个项目里，都单独用一个属于自己的 dsh 容器，
互相隔离。就像每人一间独立工作室，而不是很多人挤在一个房间里。

---

## 1. 总体架构

整个系统分三个"网络区"。只有最门口的 Traefik 对外开门（暴露端口），其它都藏在内部。
AI 模型的调用走内网，不经过公网。

```mermaid
flowchart TB
    browser["浏览器（用户）"]
    subgraph edge["门口区 edge"]
        traefik["Traefik 规划<br/>门卫：加密 · 指路 · 查证件"]
    end
    subgraph platform["后台区 platform"]
        api["platform-api :8000 已建<br/>大管家：登录 / 用户 / 组 / 项目<br/>授权 / 配额账本 / 审计<br/>同时托管网页"]
        ingest["platform-api :8001 规划<br/>接收实例上报的事件"]
        gw["llm-gateway 规划<br/>统一收银台：验钥匙 · 查额度<br/>排队调度 · 记用量"]
        worker["worker 规划<br/>后勤：归档 · 月度结转 · 清理"]
        pg[("PostgreSQL 数据库 已建")]
        redis[("Redis 缓存 已建")]
    end
    subgraph dshnet["工作室区 dsh-net"]
        inst["dsh 实例 :3080 已建运行时<br/>每人一间 · 非root · 只读 · 不开端口"]
        plugin["平台插件 规划<br/>装在实例里：上报 · 排队 · 管工具 · 显示面板"]
    end
    upstream["上游 AI 模型 规划<br/>（Anthropic / OpenAI）"]
    browser -->|HTTPS| traefik
    traefik -->|"网页 / 管理 / 接口"| api
    traefik -->|"/dsh/〈编号〉/"| inst
    traefik -.->|查证件 ForwardAuth| api
    api --> pg
    api --> redis
    api -->|"启动 / 停止容器"| inst
    inst --- plugin
    inst -->|模型调用| gw
    plugin -->|事件 / 策略| ingest
    plugin -->|排队心跳| gw
    gw --> upstream
    gw --> pg
    worker --> pg
    classDef built fill:#e6f4ea,stroke:#2e7d32,color:#1b5e20;
    classDef planned fill:#fff4e5,stroke:#e65100,color:#e65100;
    class api,pg,redis,inst built;
    class traefik,ingest,gw,worker,plugin,upstream planned;
```

**说明：**
- **platform-api 是"大管家"**：登录、谁能用什么、用了多少、留痕，全归它管，网页也是它发的。
  它是唯一能指挥 Docker（开关容器）的服务。
- **数据库存所有账，Redis 做缓存**（加快登录校验、限流）。
- **每个 dsh 实例是一间"独立工作室"**：锁得很死——不是管理员身份运行、系统文件只读、
  不对外的端口、拿不到 Docker 权限。一间工作室出事，不影响别人。
- **网关是"统一收银台"**：所有 AI 调用都从它过，统一验身份、扣额度、记账。
- 目前本地开发只起了数据库和 Redis；门卫、收银台、后勤这些是接下来要建的生产组件。

---

## 2. 登录，以及进入一个项目

登录已经做好了。"打开浏览器进到某个实例"这条路（靠门卫查证）还在规划，
但它依赖的"替浏览器办好通行证"这一步已经做好了。

```mermaid
sequenceDiagram
    participant B as 浏览器
    participant T as Traefik 规划
    participant A as platform-api
    participant C as dsh 容器
    Note over B,A: 登录（已建 M1a）
    B->>A: 提交用户名 / 密码
    A->>A: 校验密码 · 防暴力破解 · 记审计
    A-->>B: 发会话 cookie（HttpOnly）+ CSRF 令牌
    Note over B,C: 进入项目（规划 M2b）
    B->>T: 访问 /dsh/〈编号〉/...
    T->>A: 查证件：这个会话能看这个实例吗？
    A->>A: 会话有效？是本人的实例？在运行？
    A-->>T: 可以（200）
    T->>T: 服务端塞入该实例的 dsh 通行证
    T->>C: 转交请求（平台 cookie 不带进去）
    C-->>B: 显示 dsh 界面（浏览器拿不到 dsh 通行证）
```

**说明：**
- 登录一次就行。会话存在服务端，浏览器手里的 cookie 只是一把"取件凭证"，本身不含密码。
- 凡是会改数据的请求，都要再带一个 CSRF 令牌，防止别的网站冒充你操作。
- 进实例时，门卫先问大管家"这人能进这间工作室吗"，同意后，**在服务端**把工作室的通行证
  塞进去。打个比方：你刷工牌进大楼，大楼内部帮你刷开具体房间的门——你手里始终只有工牌，
  房间钥匙从不交到你手上，也不会被带进房间。

---

## 3. 一个实例是怎么被准备并启动的

下面的"零件"都做好了（M2a）；把它们按顺序串起来、在用户点"进入"时自动跑完的"总调度"，
以及门卫指路、闲置自动回收，还在规划（M2b/M2c）。

```mermaid
flowchart TB
    open["用户点『进入』 规划"] --> lock["加锁防并发 规划"]
    lock --> resolve["算出该项目授权 已建"]
    resolve --> ws["准备工作区 已建<br/>克隆模板 + 崩溃恢复"]
    ws --> render["生成并原子写入 overlay 已建<br/>不含密钥 · 权限 0600"]
    render --> cred["发凭据 已建<br/>令牌 / 签名钥匙 / 模型钥匙"]
    cred --> start["启动容器并等就绪 已建<br/>非root · 只读 · 无端口"]
    start --> mint["办好 dsh 通行证 已建"]
    mint --> route["写门卫指路 → 运行中 规划"]
    classDef built fill:#e6f4ea,stroke:#2e7d32,color:#1b5e20;
    classDef planned fill:#fff4e5,stroke:#e65100,color:#e65100;
    class resolve,ws,render,cred,start,mint built;
    class open,lock,route planned;
```

**说明：**
- 点"进入"不会让你干等：已经在跑就直接给网址；没在跑就先回一个"准备中"，后台慢慢准备，
  网页不停轮询进度（准备工作区 → 启动 → 校验）。
- **配置文件必须先写好，再启动容器**。因为容器只挂载这一个文件，启动后再改文件它看不到，
  得重启才生效。
- 系统把整份授权算成一个"指纹"（config_hash）。授权一变，指纹对不上，就标记"过期"，
  后台重启换新配置。
- 准备工作区时，如果上次"重置"中途崩溃了，这次会自动把备份恢复回来——**崩溃不会弄丢你的文件**。

---

## 4. 谁能用什么：授权与配置生成（全部已建）

用户只能通过"组"看到项目；项目决定具体哪些技能/插件/模型能进容器。

```mermaid
flowchart TB
    user["用户 已建"] --> ug["用户-组 关系 已建"]
    ug --> group["组 已建"]
    group --> pg["项目-组 授权 已建<br/>权重 1–10（用于排队）"]
    pg --> project["项目 已建<br/>配额 · 时区 · 策略"]
    project --> skills["授予的技能 已建"]
    project --> plugins["授予的插件 已建<br/>可带配置覆盖"]
    project --> models["授予的模型 已建<br/>可排序"]
    project --> policy["审批 / 工具策略 已建"]
    skills --> ent["汇总成一份授权 已建<br/>多组时取权重最高"]
    plugins --> ent
    models --> ent
    policy --> ent
    ent --> overlay["生成 overlay 配置 已建<br/>按 row-map 定位 · 保密行 · 拒密钥"]
    overlay --> hash["算配置指纹 已建<br/>用于判断要不要重启"]
    classDef built fill:#e6f4ea,stroke:#2e7d32,color:#1b5e20;
    class user,ug,group,pg,project,skills,plugins,models,policy,ent,overlay,hash built;
```

**说明：**
- 打个比方：**项目像"套餐"，组像"会员等级"**。你属于哪个组，就能看到哪些套餐；
  套餐里规定了含哪些菜（技能/插件/模型），你无法自己加菜。
- 一个人同时在多个组里？取权重最高的那条授权，记在实例上，排队和记账都用它。
- 生成的配置是一份 YAML 补丁，用构建时生成的"对照表"（row-map）来定位每一行，
  不写死 id（dsh 升级改了 id 也不怕）。**密钥绝不写进配置**，而是通过容器环境变量传入；
  插件也不能顶替系统必需的行。

---

## 5. 模型网关：验身份、扣额度、排队（账本已建，其余规划）

"每月额度账本"已经做好；真正去**执行**扣额度、记用量、排队的网关还在规划（M3a/M3b）。

```mermaid
flowchart TB
    dsh["dsh 实例"] -->|"用虚拟钥匙（已建发放）"| auth["验钥匙 规划<br/>换算出 用户 / 项目 / 组"]
    auth --> allow["查模型白名单 规划<br/>项目授予了哪些模型"]
    allow --> pre["额度预检 规划<br/>账本已建"]
    pre --> sched["公平排队调度 规划<br/>全局名额（默认20）· 每人最多3个 · 组权重"]
    sched --> lease["占一个名额 lease 规划<br/>排队中 → 运行中"]
    lease --> re["额度复检 规划"]
    re --> fwd["转发上游模型 规划<br/>流式 · 保活"]
    fwd --> meter["解析用了多少 token 规划"]
    meter --> rec["记一条用量 规划"]
    meter --> period["累加项目月度账本 已建<br/>原子操作"]
    classDef built fill:#e6f4ea,stroke:#2e7d32,color:#1b5e20;
    classDef planned fill:#fff4e5,stroke:#e65100,color:#e65100;
    class period built;
    class auth,allow,pre,sched,lease,re,fwd,meter,rec planned;
```

**说明：**
- 每次 AI 调用都带一把"虚拟钥匙"，真正的上游钥匙只放在收银台（网关）里，实例拿不到。
- **额度像"每月流量包"**：按项目算，项目里所有组共享。用超了，正在跑的那次让它跑完，
  下一次就拒绝，并告诉你什么时候重置。
- **排队像"叫号"**：同时管三道闸——全局总名额（默认 20）、每人最多 3 个并发回合、可选的每个模型上限。
  组权重高的队伍更容易叫到号（VIP 优先），但不会让别的队永远饿死。
- 调度放行的是"一个回合"（一次完整的 agent 工作），不是单次模型请求。
  一个回合如果压根没调模型，就不占名额。

---

## 6. 事件上报、归档、审计（审计已建，其余规划）

审计的"账本"已建好，而且数据库层面就禁止改删。实例里的插件、上报通道、会话归档、
管理员看会话的时间线，还在规划（M3c/M4）。

```mermaid
flowchart TB
    subgraph inst["dsh 实例内"]
        ev["监听会话事件 规划"] --> norm["整理 + 脱敏 规划<br/>回合 / 步骤 / 消息 / 工具"]
        norm --> batch["打包 + 签名 规划"]
    end
    batch -->|"令牌 + HMAC 签名"| ingest["上报接口 :8001 规划"]
    ingest --> conv["会话表 规划"]
    ingest --> cev["会话事件表 规划<br/>按序号去重"]
    worker["后勤 worker 规划"] -->|每天拷贝| archive["冷归档 原始 JSONL 规划"]
    admin["管理员 规划"] -->|"查看 + 填理由"| view["记录这次查看 规划<br/>先记账，再给内容"]
    view --> cev
    api["platform-api 已建"] -->|每个特权操作| audit["审计账本 已建<br/>数据库级只进不出 · 脱敏"]
    classDef built fill:#e6f4ea,stroke:#2e7d32,color:#1b5e20;
    classDef planned fill:#fff4e5,stroke:#e65100,color:#e65100;
    class api,audit built;
    class ev,norm,batch,ingest,conv,cev,worker,archive,admin,view planned;
```

**说明：**
- 插件像个"记录员"，盯着 dsh 里发生的事，先抹掉敏感信息，再打包、签名上报。
  签名保证**没法伪造**"这是谁的项目产生的"。
- 事件存进会话表；后勤每天把原始记录拷一份做"冷归档"（长期留存）。
- 管理员要看某个人的会话，**必须填理由**，而且系统先记下"谁因为什么看了"，才把内容给他。
- **审计像"只进不出的流水账"**：每个重要操作都记一笔，数据库本身拒绝修改或删除这些记录，
  连有权限的人想悄悄改也不行。

---

## 7. 建设进度

```mermaid
flowchart TB
    m0["M0 边缘验证 已建"] --> m1a["M1a 身份登录 已建"]
    m1a --> m1b["M1b 项目 / 配额 / 门户 已建"]
    m1b --> m2a["M2a 供给 / 配置 / 容器 已建"]
    m2a --> m2b["M2b 路由 / 生命周期 规划"]
    m2b --> m2c["M2c 总调度 / 部署 规划"]
    m2c --> m3a["M3a 网关 / 计量 规划"]
    m3a --> m3b["M3b 调度 / 名额 规划"]
    m3b --> m3c["M3c 实例插件 规划"]
    m3c --> m4a["M4a 上报 / 归档 规划"]
    m4a --> m4b["M4b 后勤 / 界面验收 规划"]
    classDef built fill:#e6f4ea,stroke:#2e7d32,color:#1b5e20;
    classDef planned fill:#fff4e5,stroke:#e65100,color:#e65100;
    class m0,m1a,m1b,m2a built;
    class m2b,m2c,m3a,m3b,m3c,m4a,m4b planned;
```

---

## 8. 数据模型一览

共 26 张表，主键用 UUID，时间存 UTC。按用途分组（都在 `platform_core/models`）：

| 分类 | 表 | 状态 |
|---|---|---|
| 身份 | `users` 用户、`groups` 组、`user_groups` 成员关系、`sessions` 会话、`login_events` 登录记录 | 已建 |
| 目录 | `skills` 技能、`plugins` 插件、`model_routes` 模型路由 | 已建 |
| 项目 | `projects` 项目、`project_groups` 授权组、`project_skills` 技能、`project_plugins` 插件、`project_models` 模型 | 已建 |
| 运行时 | `instances` 实例、`instance_api_keys` 实例令牌、`virtual_keys` 模型钥匙、`leases` 名额、`instance_events` 实例事件 | 表已建（生命周期规划） |
| 计量 | `usage_records` 用量、`project_quota_periods` 月度账本 | 账本已建（网关规划） |
| 审计与会话 | `audit_events` 审计、`conversations` 会话、`conversation_events` 事件、`conversation_views` 查看记录 | 审计已建（会话规划） |
| 运维 | `settings` 设置、`jobs` 任务 | 表已建（后勤规划） |

**几条由数据库强制保证的铁律：**
- 每个实例同一时刻只能有一把有效的令牌/模型钥匙（局部唯一索引）。
- 每个"用户×项目×会话"同一时刻只能有一个排队中或运行中的名额。
- 审计表只进不出（触发器拒绝 UPDATE/DELETE/TRUNCATE）。
- 每条用量的 `request_id` 全局唯一，不会重复记账。

---

## 一句话总览

**大管家（已建）**管"谁能用什么、用了多少、留下痕迹"；
**独立工作室（部分已建）**给每人一个锁死的 dsh 容器；
**收银台 + 叫号机 + 记录员（规划）**负责"模型流量统一计费、并发公平排队、实例内上报与管控"。