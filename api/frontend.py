from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles


def mount_frontend(app: FastAPI, root: Path) -> None:
    index = root / 'index.html'
    if not index.is_file():
        raise RuntimeError('前端发布目录缺少 index.html。')

    async def frontend() -> FileResponse:
        return FileResponse(index, headers={'Cache-Control': 'no-cache'})

    for route in ('/', '/invite', '/operations/{section}', '/settings/{section}'):
        app.add_api_route(route, frontend, methods=['GET', 'HEAD'], include_in_schema=False)
    app.mount('/assets', StaticFiles(directory=root / 'assets'), name='frontend-assets')
