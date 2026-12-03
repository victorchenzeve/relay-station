# 中转站 v0.2

我们自己的轻量 API 中转站。用户在这里注册拿到 `sk-` 密钥，用它调图片/视频模型。平台用自己的上游密钥转发，按张/按任务计费，并按密钥限流。fal.ai 只是参考：密钥管理学的是 `fal keys`，命令行学的是 fal 的 `genmedia`。**不经过 fal，也不需要 fal 账号。**

## 和 御(YU) 的关系：不改动御

规则：所有方案都不得修改你现有的御（zeve os）。所以：

- 中转站是独立的服务，御的安装目录、配置文件、环境变量全部保持原样。
- 用户调用中转站，靠的是本项目自带的命令行 `relay`，以及另一个线程正在做的本地 studio，不经过御。
- 我只读取过 `F:\御ZEVE\YU` 的源码作参考，没有写入或改动过任何文件。

接口仍然沿用火山方舟和阿里百炼的官方格式（路径、请求、返回都一致）。这只是为了让任何会说这两种格式的工具都能直接用，不代表要去改御的配置。生成的文件由 `relay` 或 studio 直接从上游 CDN 下载到本机，不经过中转站，也不上传到任何网页端。

## 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/v1/register` `{"email"}` | 注册，返回第一把密钥和赠送额度 |
| GET | `/v1/me` | 余额（分） |
| POST/GET/DELETE | `/v1/keys`、`/v1/keys/{id}` | 新建、列出、吊销密钥（仿 `fal keys create/list/revoke`） |
| GET | `/v1/models` | 上架模型、种类、价格 |
| GET | `/v1/jobs/{task_id}` | 查任务属于哪家、哪个模型、是否已结算 |
| POST | `/v1/admin/topup` 请求头 `x-admin-token` | 管理员充值 |
| POST | `/ark/api/v3/images/generations` | 方舟生图（同步），按实际出图张数计费 |
| POST/GET/DELETE | `/ark/api/v3/contents/generations/tasks[/{id}]` | 方舟视频任务：创建时预扣，失败、取消、过期自动退款 |
| POST | `/dashscope/api/v1/services/aigc/multimodal-generation/generation` | 百炼生图，支持 `X-DashScope-Async: enable` |
| GET | `/dashscope/api/v1/tasks/{id}` | 百炼异步任务 |

计费规则：每次调用都先原子扣费，扣完余额不会变成负数。上游报错、被拒（包括百炼返回 200 但结果为空的情况）、出图少于请求的张数、视频任务失败或取消，都会退回相应的钱。每个任务只结算一次，所有扣款和退款都记在 `ledger` 表里。

## 命令行 `relay`（仿 genmedia）

```bash
python relay_cli.py setup --api-key sk-... --base-url https://<中转站>
python relay_cli.py models
python relay_cli.py run doubao-seedream-5-0-260128 --prompt "雪山湖泊日落" --n 2 --size 2K
python relay_cli.py run doubao-seedance-2-0 --prompt "一只猫弹钢琴" --image 首帧.png   # 等待完成后下载 mp4
python relay_cli.py run qwen-image-3.0-pro --prompt "..." --async  # 先拿任务号
python relay_cli.py status <任务号>
python relay_cli.py balance
python relay_cli.py keys create --desc 笔记本 | keys list | keys revoke <key_id>
python relay_cli.py --json run ...   # 机器可读输出，含 downloaded_files
```

生成的文件**默认下载**到 `./outputs`（genmedia 默认不下载；我们的目标是保存到本地，所以默认下载），用 `--out` 可以改目录。

## 本地测试页（填真实密钥试一次）

Windows 双击 `start_test.bat`（macOS/Linux 运行 `./start_test.sh`），会自动装依赖、启动中转站并打开 http://127.0.0.1:8000/test 。在页面上：

1. 填火山方舟和/或阿里百炼的 API Key，点“保存到本机中转站”。
2. 选模型（会自动选中已填密钥那家的模型）、写提示词，点“开始生成”。结果显示在页面上，同时自动下载到本目录的 `outputs/` 文件夹。

说明：测试模式（`RELAY_LOCAL_TEST=1`）只接受本机访问。密钥只放在内存里，关掉窗口就清空，不写文件。测试账号会自动开好并带 100 元测试额度（只是本机数据库里的数字）。需要本机装有 Python 3.10 以上。

## 运行服务端

```bash
pip install -r requirements.txt
UPSTREAM_ARK_KEY=平台的方舟密钥 UPSTREAM_DASHSCOPE_KEY=平台的百炼密钥 ADMIN_TOKEN=自己设一个 \
  uvicorn app:app --port 8000
```

离线测试（不需要任何真实密钥）：

```bash
uvicorn mock_upstream:app --port 9100 &
UPSTREAM_ARK_KEY=t UPSTREAM_DASHSCOPE_KEY=t ADMIN_TOKEN=adm \
UPSTREAM_ARK_BASE=http://127.0.0.1:9100/ark UPSTREAM_DASHSCOPE_BASE=http://127.0.0.1:9100/ds \
  uvicorn app:app --port 8000 &
python smoke_test.py      # 26 项，覆盖服务端和命令行
```

## 假设（待确认）

1. 上游先接火山方舟和阿里百炼。其他供应商待定。
2. `models.json` 里的价格是占位值，单位是分。图片按张收费，视频按任务收费，还没有按时长或分辨率区分。
3. 注册只需要邮箱，不做邮箱验证，没有网页界面，也没有支付，目前靠管理员手动充值。
4. 限流按每个密钥每分钟 20 次计数，数据存在内存里，服务重启后清零。只适合单机部署。
5. 视频任务只有在有人查询状态时才会结算。如果用户提交后再也不查，这笔钱会一直处于预扣状态，以后需要加一个后台对账任务。
6. 没有做内容审核，只依赖上游自己的审核。
