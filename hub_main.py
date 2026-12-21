"""认证跳板 Hub 独立入口：挂载 /hub 路由和 OAuth 元数据地址，跑在 127.0.0.1:8002。

启动：uvicorn hub_main:app --host 127.0.0.1 --port 8002（见 deploy/pm-hub.service）
业务进程（main.py:8000）发版重启不影响本进程。
"""
import asyncio
import contextlib
import logging

from fastapi import FastAPI

import auth_hub
import hub_oauth

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(name)s %(levelname)s %(message)s")

try:
    auth_hub.load_hub_config()
    auth_hub.token_store()
except Exception as e:
    raise SystemExit(f"hub_config.json 校验失败: {e}")


async def _keepalive_loop():
    """定时后台续期：最近用过的人，刷新令牌到期前主动刷新，不因 7 天闲置断授权。"""
    while True:
        try:
            interval = auth_hub.keepalive_settings(auth_hub.load_hub_config())["interval_seconds"]
            await asyncio.sleep(interval)
            await auth_hub.keep_alive()
        except asyncio.CancelledError:
            raise
        except Exception:
            # 单轮失败（含配置临时写坏）只记日志，下一轮照常
            logging.getLogger("hub_main").warning("keepalive round failed", exc_info=True)


@contextlib.asynccontextmanager
async def lifespan(app: FastAPI):
    task = asyncio.create_task(_keepalive_loop())
    yield
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
app.include_router(auth_hub.router)
hub_oauth.install(app)


@app.middleware("http")
async def prevent_token_caching(request, call_next):
    response = await call_next(request)
    if request.url.path.startswith(("/hub/api/", "/hub/oauth/")):
        response.headers["Cache-Control"] = "no-store"
        response.headers["Pragma"] = "no-cache"
    return response
