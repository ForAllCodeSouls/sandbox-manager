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

## 1.8.6：删掉 `docker` SDK 的实测交账

1.8.0–1.8.5 把每一处 `docker` 调用都换成了 `app/dockerapi.py`（标准库 `http.client` + `AF_UNIX`），
但那五版**收益都是 0**——SDK 还装在镜像里。1.8.6 把 `docker` 和它拖来的
`requests` / `urllib3` / `charset-normalizer` 一起从 `requirements.txt` / `requirements.lock` 删掉，数字如下。

| 指标 | 1.8.5（有 SDK） | 1.8.6（自研） | 变化 |
| --- | --- | --- | --- |
| SDK 那四坨的磁盘占用（含 `.dist-info`） | 3,576,214 B（3.41 MiB） | 0 | **−3.41 MiB** |
| `import app.main` 的 RSS | 40 MB | 35 MB | **−5 MB** |
| 启动加载模块数 | 495 | 495 | 不变（功能没少） |
| `import app.main` 耗时 | 0.77–1.06 s | 0.71–0.77 s | 同量级，落在机器噪音里 |

怎么量的（可复现，云主机 Python 3.12.11）：

```bash
# A/B 两套只差 4 个包的环境，代码同一份
python3 -m venv .venv-sdk
./.venv-sdk/bin/pip install -r requirements.lock      # 1.8.6 的 lock，没有 docker
./.venv-sdk/bin/pip install docker==7.2.0             # 把 1.8.5 的依赖装回去
du -sb .venv-sdk/lib/python3.12/site-packages/{docker,requests,urllib3,charset_normalizer}*
```

RSS 读 `/proc/self/status` 的 `VmRSS`，每种形态跑 5 次取中位数，四个数据点：

| 进程形态 | RSS |
| --- | --- |
| 空 Python | 3 MB |
| 只 `import docker, docker.errors, docker.types` | 17 MB |
| `import app.main`（1.8.6，代码里已经没有 docker） | 35 MB |
| 先 `import docker` 再 `import app.main`（就是 1.8.5 启动时的形状） | 40 MB |

**这 5 MB 是「启动时不再付」的钱。** 1.8.5 的 `sandbox.py` 顶层 `import docker`，所以每个进程一起来就把
SDK 和 `requests` 全拉进内存；1.8.6 顶层一个 `import docker` 都没有，那 14 MB 的 import 成本被整条拿掉，
被 app 自身依赖重叠掉一部分，剩 5 MB 净差。顺带一个行为差异：SDK 的 `DockerClient(base_url=…)` 构造时会
立刻打一次 `/version`，引擎没起来就抛异常；`dockerapi.DockerAPI` 是惰性的，构造永不失败，第一次真正调用才连。

**镜像大小这里没有数字**：云主机没有 docker daemon，Windows 没有 AF_UNIX，两边都量不出真实镜像。
按 1.6.7 的口径（装包层压缩率约 2 倍、层内还有 `.pyc`），3.41 MiB 的 wheel 大约等于镜像上 1.7 MB 上下，
但这只是换算不是实测——1.8.6 镜像推到 GHCR 后应直接读 manifest 的层大小补进这张表。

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
| fastapi + starlette + pydantic | ≈ 4.6 MB | 路由、依赖注入、OpenAPI |
| httpx + httpcore | ≈ 1.5 MB | 端口反代客户端 + OIDC discovery |
| websockets | 1.4 MB | `/p/{id}/{port}/` 的 ws 透传 |

这张表是 1.6.7 的快照。1.8.6 之后 `docker`（1.4 MB）与 `requests + urllib3 + charset-normalizer`
（3.6 MB）已经不在了，见上一节。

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
- **~~docker SDK~~（1.8.6 已完成）**：当时的估算是「≈5 MB 体积、6–10 MB RSS」，实测是
  **3.41 MiB 体积、5 MB 启动 RSS**——方向对了，但高估了。高估的原因也清楚：SDK 的 `requests`/`urllib3`
  与 app 已有的 `httpx` 依赖在内存里有重叠，只有磁盘占用是实打实相加的。这条留给以后做类似判断的人当校准。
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
