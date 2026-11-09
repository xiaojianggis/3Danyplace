"""Production subpath entry point; run backend.app:app for the local tool."""
from contextlib import asynccontextmanager
from fastapi import FastAPI
from fastapi.responses import RedirectResponse
from .app import app as tool, _startup


@asynccontextmanager
async def lifespan(app):
    # Mounted-app startup events are not run by Starlette.
    _startup()
    yield


app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)


@app.get('/healthz')
def health():
    return {'status': 'ok', 'tool': '3Danything'}


@app.get('/3Danything')
def canonical():
    return RedirectResponse('/3Danything/', status_code=308)


app.mount('/3Danything', tool)
