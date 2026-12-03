# 中转站 v0.3

我们自己的轻量 API 中转站，结构和主流中转站（one-api、new-api 一类）一致：

- 用户在网页控制台注册，拿到 `sk-` 密钥后调用接口。
- 平台用自己的上游密钥（渠道）转发请求。
- 调用时预扣费，上游失败、被拒、出图少于请求数或任务取消时自动退款，所有收支记流水。
- 每个用户按分钟限流。

上游目前接火山方舟（Seedream 生图、Seedance 生视频）和阿里百炼（Qwen-Image）。设计上只参考了 fal.ai 的命令行，不经过 fal。**本项目不修改你现有的御（zeve os），只读取过它的接口格式做参考。**

## 功能一览

| 模块 | 说明 | 代码 |
|---|---|---|
| 统一接口 | OpenAI 兼容：`POST /v1/images/generations`、`POST/GET/DELETE /v1/videos`、`GET /v1/videos/{id}/content`、`GET /v1/models` | `relay/main.py` |
| 原生透传 | `/ark/api/v3/...`、`/dashscope/api/v1/...`，请求和返回格式与官方一致 | `relay/main.py` |
| 渠道管理 | 同一上游或模型可以配多把密钥。优先级高的先用，同优先级按权重分流。遇到网络错误、429、5xx 或密钥失效时，冷却这个渠道并自动换下一个。异步任务一律回到建任务时的渠道查询 | `relay/channels.py` |
| 计价 | 图片按“张数 × 分辨率档（1K/2K/4K）系数”计费，视频按“秒数 × 分辨率单价”计费。价格在后台改，立即生效 | `relay/pricing.py` |
| 限流 | 默认存在内存里；设了 `REDIS_URL` 就存进 Redis，多个实例共享计数 | `relay/ratelimit.py` |
| 在线支付 | 统一接口（下单、回调验签、只入账一次），目前只有“模拟支付”。真实支付商待定 | `relay/payments.py` |
| 网页控制台 | `/console`。用户侧：注册登录、API 密钥、余额、收支明细、充值、接入说明。管理员侧：渠道（增删、启停、测试）、模型与价格、用户（充值、停用、设管理员）、统计 | `console.html` |
| 命令行 | `relay_cli.py`（仿 genmedia），生成后下载到本地 | `relay_cli.py` |
| 本地测试页 | `start_test.bat` → `/test`，只允许本机访问 | `test.html` |

系统里还没有管理员时，下一个注册的账号自动成为管理员（全新安装就是第一个用户）；也可以用环境变量 `ADMIN_EMAIL` 指定管理员邮箱。

## 调用示例

```bash
# 生图（OpenAI 格式）
curl https://<中转站>/v1/images/generations -H "Authorization: Bearer sk-..." -H "Content-Type: application/json" \
  -d '{"model":"doubao-seedream-5-0-260128","prompt":"雪山湖泊日落","n":1,"size":"2K"}'

# 视频（异步）：先建任务，再查状态，完成后取文件
curl https://<中转站>/v1/videos -H "Authorization: Bearer sk-..." -H "Content-Type: application/json" \
  -d '{"model":"doubao-seedance-2-0","prompt":"一只猫弹钢琴","seconds":5,"size":"720p"}'
curl https://<中转站>/v1/videos/<id> -H "Authorization: Bearer sk-..."
curl -L https://<中转站>/v1/videos/<id>/content -H "Authorization: Bearer sk-..." -o out.mp4
```

扩展字段：生图请求可以带 `image`（参考图的 URL 或 data URL），用来改图；视频请求可以带 `input_reference`，作为首帧图。

## 运行

```bash
pip install -r requirements.txt
ADMIN_TOKEN=自己设一个 uvicorn app:app --host 0.0.0.0 --port 8000
```

启动后打开 `/console` 注册第一个账号（它就是管理员），再到“渠道”页添加方舟或百炼的上游密钥。

也可以先用环境变量 `UPSTREAM_ARK_KEY` 或 `UPSTREAM_DASHSCOPE_KEY` 给出密钥：第一次启动时会自动各建一个渠道。

| 环境变量 | 作用 |
|---|---|
| `DB_PATH` | SQLite 文件位置，默认 `relay.db` |
| `ADMIN_TOKEN` | 管理接口的备用口令，放在请求头 `x-admin-token` 里 |
| `ADMIN_EMAIL` | 用这个邮箱注册的账号自动成为管理员 |
| `SIGNUP_CREDITS` | 注册赠送额度（分），默认 100 |
| `RATE_PER_MIN` | 每个用户每分钟最多几次生成，默认 20 |
| `REDIS_URL` | 设了就用 Redis 限流（需要 `pip install redis`） |
| `PAY_PROVIDERS` | 开通的支付方式，默认 `mock`。生产环境关掉 mock |
| `RELAY_USE_PROXY` | 设为 1 时上游请求走系统代理（默认直连） |

**多实例部署**：限流可以用 Redis 共享；数据库目前还是 SQLite，多实例时需要换成共享数据库（如 PostgreSQL），这一步还没做。

## 本地测试页

Windows 双击 `start_test.bat`（macOS/Linux 运行 `./start_test.sh`），会打开 http://127.0.0.1:8000/test 。在页面上填方舟或百炼的 API Key，就能直接生成，结果自动存到 `outputs/` 文件夹。

测试页填的密钥只存在本机的 `relay-test.db` 里，下次启动时自动删除。测试模式只允许本机访问。控制台在 http://127.0.0.1:8000/console 。

## 测试

```bash
uvicorn mock_upstream:app --port 9100 &
UPSTREAM_ARK_KEY=t UPSTREAM_DASHSCOPE_KEY=t ADMIN_TOKEN=adm \
UPSTREAM_ARK_BASE=http://127.0.0.1:9100/ark UPSTREAM_DASHSCOPE_BASE=http://127.0.0.1:9100/ds \
  uvicorn app:app --port 8000 &
python smoke_test.py            # 51 项：账户、计费、OpenAI 接口、渠道切换和负载均衡、支付、命令行
python test_ratelimit_redis.py  # Redis 限流（需要 fakeredis）
```

## 还没做 / 待定

1. **真实支付商**：支付宝、微信支付、Stripe 选哪家待定。接口已经留好，加一个 Provider 类就能接上。
2. **共享数据库**：多实例部署需要换 PostgreSQL。
3. **价格**：`models.json` 里是占位值。首次启动时导入数据库，之后在后台改。
4. **内容审核**：目前只依赖上游自己的审核。
5. **视频统一接口**：目前只支持方舟的 Seedance。
