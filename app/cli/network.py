"""Use the managed Garden runtime for network observations and history."""

import json

import typer

from app.cli.local_api import LocalApiError, LocalScanApi
from app.cli.paths import GardenPaths
from app.cli.utils import handle_cli_error
from app.cli.web_runtime import WebRuntimeError, WebRuntimeManager
from app.core.settings import get_settings
from app.schemas.network import LOCAL_NAME

app = typer.Typer(help="预览、确认并读取单个 TCP 端点的网络观察。", no_args_is_help=True)


def _request(method, path, payload=None):
    try:
        runtime = WebRuntimeManager(
            paths=GardenPaths.from_environment(), default_port=get_settings().api_port
        ).ensure()
        api = LocalScanApi(runtime.base_url, session_token=runtime.session_token)
        result = api._request_json(method, f"/api/network/{path}", payload)
        typer.echo(json.dumps(result, ensure_ascii=False))
    except (LocalApiError, WebRuntimeError) as error:
        handle_cli_error(error)


@app.command()
def preview(address: str, port: int, environment: str = LOCAL_NAME, location: str = LOCAL_NAME):
    """预览一个已获授权的字面 IP 和 TCP 端口。"""
    _request(
        "POST",
        "previews",
        dict(address=address, port=port, environment=environment, location=location),
    )


@app.command()
def start(preview_id: str):
    """确认预览并返回运行 ID。"""
    _request("POST", "runs", dict(preview_id=preview_id))


@app.command()
def runs():
    """列出网络运行。"""
    _request("GET", "runs")


@app.command()
def show(run_id: int):
    """查看指定运行及其观察。"""
    _request("GET", f"runs/{run_id}")
