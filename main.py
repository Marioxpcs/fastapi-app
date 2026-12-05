from contextlib import asynccontextmanager

from fastapi import FastAPI

from tenants import init_platform_db, router


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_platform_db()
    yield


app = FastAPI(lifespan=lifespan)
app.include_router(router)


@app.get("/")
def read_root():
    return {"status": "App is live"}
