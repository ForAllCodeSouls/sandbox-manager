# 体积与内存

这个服务常驻在一台跑着 docker 的小机器上，旁边还挤着别的容器，所以「镜像多大、常驻多少内存」是
硬指标，不是优化项。下面每个数字都是实测，脚本是 `scripts/footprint.py`（标准库，自研，无第三方）。

## 一句话结论（1.6.7）

| 指标 | 改之前（1.6.6） | 改之后（1.6.7） | 变化 |
| --- | --- | --- | --- |
| site-packages 磁盘占用（未压缩） | 66.9 MB | 34.2 MB | **−32.7 MB（−49%）** |
| 装包那一层（镜像里，压缩后） | 38.5 MB | 30.4 MB | **−8.1 MB（−21%）** |
| 镜像压缩后总量（amd64） | 82.1 MB | 71.9 MB | **−10.2 MB（−12%）** |
| 启动峰值 RSS | 38.9 MB | 33.4 MB | **−5.5 MB（−14%）** |
| `import app.main` | 534–624 ms（多次测量） | 238 ms | 约 −55%（同一台机、同一份代码） |
| 启动时加载的模块数 | 599 | 599 | 不变（功能没少） |

镜像那两行是 GHCR 上 `latest`（合并后的 1.6.7）manifest 的实测值，用 registry 的 manifest 接口直接读
层大小，不是估算；`docker images` 看到的解压后大小会比 71.9 MB 大（压缩率约 2 倍）。

## 改了什么

1. **`uvicorn[standard]` → `uvicorn`**，并从两个 lock 文件里删掉它拖来的 5 个包：
   `uvloop`（15.8 MB）、`pyyaml`（3.3 MB）、`httptools`（1.9 MB）、`watchfiles`（1.3 MB）、
   `python-dotenv`（0.1 MB）。
   - `uvloop` 只是更快的事件循环。最小 ASGI 应用实测：有它 19 MB RSS / 5 线程，没它 16 MB / 1 线程。
     这个服务 99% 的时间在等 docker，多出来的 4 个线程白占。
   - `httptools` 只是更快的 http 解析器，h11 够用。
   - `watchfiles` / `python-dotenv` 给的是 `--reload` 和 `.env`，开发便利，运行时不需要。
   - `pyyaml` 只有测试用（`tests/` 读 compose 文件），已挪进 `requirements-dev.txt`。
2. **镜像里删掉 pip / setuptools / wheel**（13 MB）：更新靠换镜像，运行时不装包。
   `Dockerfile.manager` 安装完立刻 `rm -rf`，并写明为什么安全（entrypoint、healthcheck、
   `/api/update` 都不调 pip）。
3. **`cryptography` 改成按需导入**：`store.py` 的 Fernet、`sandbox.py` 的 ed25519、`oidc.py` 的
   RS256 验签。它是镜像里最重的单个 wheel（12.8 MB），但只有三种情况用得到——配了
   `SANDBOX_SECRET_KEY`、沙箱开了 ssh、配了 OIDC。没配的部署不再为它付 import。
4. **`MALLOC_ARENA_MAX=2`**：glibc 默认按线程给 arena，小服务不需要。只影响 RSS 曲线，不影响请求。

## 实测明细（同一台云主机，Python 3.12.11，同一份代码）

```bash
python scripts/footprint.py --top 5
```

| 依赖状态 | wheels | import | 启动峰值 RSS |
| --- | --- | --- | --- |
| `uvicorn[standard]` + pip | 66.9 MB | 624 ms | 38.9 MB |
| 去掉 uvicorn extras（pip 还在） | 44.8 MB | 238 ms | 33.4 MB |
| 再去掉 pip/setuptools/wheel（= 镜像里的样子） | 34.2 MB | 238 ms | 33.4 MB |

三套环境里模块数都是 599，说明砍掉的是「不用的包」，不是「用到但被漏掉的功能」。

改之后最重的几个包：

| 包 | 体积 | 为什么留着 |
| --- | --- | --- |
| cryptography | 12.8 MB | TLS 自签证书、ssh 密钥、`SANDBOX_SECRET_KEY` 加密落库、OIDC 验签；已按需导入 |
| pydantic_core | 5.2 MB | FastAPI 的请求/响应模型，除非换框架否则删不掉 |
| docker | 1.4 MB | 全部容器操作的客户端 |
| fastapi + starlette + pydantic | ≈ 4.6 MB | 路由、依赖注入、OpenAPI |
| requests + urllib3 + charset-normalizer | ≈ 3.6 MB | docker SDK 的传输层 |
| httpx + httpcore | ≈ 1.5 MB | 端口反代客户端 + OIDC discovery |
| websockets | 1.4 MB | `/p/{id}/{port}/` 的 ws 透传 |

## 常驻内存怎么估

33.4 MB 是「导入完 `app.main`、还没接客」的峰值。真正常驻还要加事件循环与连接池：

- 最小 ASGI 应用实测：h11 + asyncio ≈ 16 MB，uvloop ≈ 19 MB；
- 所以空载常驻大约 **33–40 MB**，随并发连接略增，**不随沙箱数量涨**
  （列表/统计按需查询，没有常驻缓存住所有沙箱对象）。

自己看：`docker stats --no-stream <容器>`，或 `GET /metrics`。

## 为什么不再往下砍

- **FastAPI / pydantic（≈ 10 MB 体积 + 15 MB RSS）**：换掉就是换框架。360 条 e2e、全部端点签名、
  OpenAPI 都绑在它上面，10 MB 换来几周改造和一堆行为差异。记在 `docs/ROADMAP.md` P2，
  只有到「必须跑在 128 MB 的机器上」时再做。
- **docker SDK（+ requests 共 ≈ 5 MB）**：可以自研一个走 unix socket 的最小客户端，只实现
  `/containers`、`/exec`、`/images`、`/networks`、`/volumes` 几组接口，能省 5 MB 体积和 6–10 MB RSS，
  但要重写 `app/sandbox.py` 所有调用点，风险远大于收益。记 P2。
- **cryptography 的 12.8 MB**：不装就得用 openssl 命令行生成证书、纯 Python 实现 ed25519（危险）。
  它在磁盘上重，但已经不在启动路径上。
- **基础镜像**：`python:3.12-slim` 压缩后约 43 MB，换 alpine 能再省十几 MB，但 `cryptography` /
  `pydantic_core` 要重编 musl 轮子，构建时间和稳定性都不划算。

## 回归守则

加依赖之前先跑一次，把数字贴进 PR：

```bash
python scripts/footprint.py            # 人看
python scripts/footprint.py --json     # 机器看，方便粘进 PR
python scripts/footprint.py --top 20   # 更长的清单
```

判断标准很简单：**能不能用已有依赖做到**。做不到才加，并且要在 PR 里写清楚加了多少 MB、多少 RSS——
这个文件的下一次更新应该是某个 PR 顺手改的数字，而不是一次专门的优化。
