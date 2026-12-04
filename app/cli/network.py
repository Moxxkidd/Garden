"""Use the managed Garden runtime for network observations and history."""

import json
from pathlib import Path
from typing import Annotated
from urllib.parse import urlencode

import typer
from pydantic import ValidationError

from app.cli.local_api import LocalApiError, LocalScanApi
from app.cli.paths import GardenPaths
from app.cli.utils import handle_cli_error
from app.cli.web_runtime import WebRuntimeError, WebRuntimeManager
from app.core.errors import InputValidationError
from app.core.settings import get_settings
from app.schemas.network import LOCAL_NAME
from app.services.network_os import local_system_record

app = typer.Typer(help="主机清单、TCP/UDP 端点观察与 HTTP/SSH 服务证据。", no_args_is_help=True)


def _request(method, path, payload=None, *, raw=False):
    try:
        runtime = WebRuntimeManager(
            paths=GardenPaths.from_environment(), default_port=get_settings().api_port
        ).ensure()
        api = LocalScanApi(runtime.base_url, session_token=runtime.session_token)
        url = f"/api/network/{path}"
        if raw:
            typer.echo(api.request_bytes(method, url), nl=False)
        else:
            result = api._request_json(method, url, payload)
            typer.echo(json.dumps(result, ensure_ascii=False))
    except (LocalApiError, WebRuntimeError) as error:
        handle_cli_error(error)


@app.command()
def preview(
    address: str,
    port: int,
    environment: str = LOCAL_NAME,
    location: str = LOCAL_NAME,
    protocol: str = "tcp",
    dns_name: str | None = None,
    service: Annotated[str | None, typer.Option(help="选择 HTTP 或 SSH 服务观察。")] = None,
):
    """预览已获授权的端点。服务观察用 --service http 或 --service ssh。"""
    _request(
        "POST",
        "previews",
        dict(
            address=address,
            port=port,
            protocol=protocol,
            dns_name=dns_name,
            purpose="service" if service else "endpoint",
            expected_service=service,
            environment=environment,
            location=location,
        ),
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


@app.command()
def compare(
    before_run_id: int,
    after_run_id: int,
    page: int = 1,
    page_size: int = 20,
):
    """比较两个明确运行 ID 的已保存观察。"""
    _request(
        "GET",
        "comparisons?"
        + urlencode(
            dict(
                before_run_id=before_run_id,
                after_run_id=after_run_id,
                page=page,
                page_size=page_size,
            )
        ),
    )


@app.command("export")
def export_report(
    run_id: int,
    after_run_id: int | None = None,
    format: Annotated[str, typer.Option(help="选择 json、csv 或 html。")] = "json",
    exact_addresses: Annotated[bool, typer.Option(help="生成含精确地址的内部清单。")] = False,
):
    """输出完整的 network-report-v1，默认使用分享代称。"""
    params = dict(run_id=run_id, format=format, exact_addresses=str(exact_addresses).lower())
    if after_run_id is not None:
        params["after_run_id"] = after_run_id
    _request("GET", "reports?" + urlencode(params), raw=True)


@app.command("system-record")
def system_record(environment: str, address: str, object_id: str, layer: str, source: str):
    """在当前机器导出 system-record-v1 JSON。明确指定 host 或 container。"""
    try:
        record = local_system_record(environment, address, object_id, layer, source)
    except ValidationError as error:
        handle_cli_error(InputValidationError(error.errors()[0]["msg"]))
    except InputValidationError as error:
        handle_cli_error(error)
    else:
        typer.echo(record.model_dump_json())


@app.command("import-system-record")
def import_record(
    run_id: int,
    position: int,
    file: Path,
    same_object: Annotated[
        bool, typer.Option(help="确认记录与本端点服务属于同一对象和层次。")
    ] = False,
):
    """将资产方 JSON 导入指定运行和端点（position 从 0 开始）。"""
    try:
        record = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        handle_cli_error(InputValidationError(f"无法读取系统记录 JSON：{error}"))
        return
    _request(
        "POST",
        f"runs/{run_id}/endpoints/{position}/system-records",
        dict(record=record, same_object=same_object),
    )


@app.command()
def cancel(run_id: int):
    """取消该运行，保留已完成的端点证据。"""
    _request("POST", f"runs/{run_id}/cancel")


@app.command("show-preview")
def show_preview(preview_id: str):
    """查看冻结的端点选择和工作量。"""
    _request("GET", f"previews/{preview_id}")


@app.command("csv-preview")
def csv_preview(file: Path, name: str, environment: str = LOCAL_NAME, location: str = LOCAL_NAME):
    """预览资产方的 UTF-8 CSV。"""
    try:
        text = file.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        handle_cli_error(InputValidationError(f"无法读取 UTF-8 CSV：{error}"))
        return
    _request(
        "POST",
        "sources/previews",
        dict(kind="csv", csv=text, name=name, environment=environment, location=location),
    )


@app.command("host-preview")
def host_preview(
    address: str, environment: str = LOCAL_NAME, location: str = LOCAL_NAME, name: str = "显式输入"
):
    """预览 IP 或主机名带来的候选地址。"""
    _request(
        "POST",
        "sources/previews",
        dict(
            kind="explicit", address=address, name=name, environment=environment, location=location
        ),
    )


@app.command("neighbors-preview")
def neighbors_preview(
    environment: str = LOCAL_NAME, location: str = LOCAL_NAME, name: str = "Linux IPv4 邻居"
):
    """预览受管实例的 Linux IPv4 邻居表。"""
    _request(
        "POST",
        "sources/previews",
        dict(kind="neighbors", name=name, environment=environment, location=location),
    )


@app.command("source-confirm")
def source_confirm(preview_id: str):
    """将预览的来源加入主机清单。"""
    _request("POST", "sources", dict(preview_id=preview_id))


@app.command()
def sources(environment: str = LOCAL_NAME):
    """列出环境中已确认的来源。"""
    _request("GET", "sources?" + urlencode({"environment": environment}))


@app.command()
def hosts(
    environment: str = LOCAL_NAME,
    cidr: str | None = None,
    source_id: list[str] | None = None,
    run_id: int | None = None,
):
    """查看候选地址与来源，可选一次运行的响应。"""
    query = {"environment": environment, "source_ids": source_id or []}
    if cidr is not None:
        query["cidr"] = cidr
    if run_id is not None:
        query["run_id"] = run_id
    _request("GET", "hosts?" + urlencode(query, doseq=True))


@app.command("scope-preview")
def scope_preview(
    environment: str = LOCAL_NAME,
    location: str = LOCAL_NAME,
    cidr: str | None = None,
    source_id: list[str] | None = None,
    endpoint: Annotated[
        list[str] | None, typer.Option(help="按 IP=端口 填写，可重复指定。")
    ] = None,
    udp_endpoint: Annotated[
        list[str] | None, typer.Option(help="UDP 端点 IP=端口，可重复指定。")
    ] = None,
    dns_name: Annotated[
        str | None, typer.Option(help="所选受管 UDP 端点的自有 DNS 健康记录。")
    ] = None,
    service: Annotated[str | None, typer.Option(help="对选中的 TCP 端点观察 HTTP 或 SSH。")] = None,
):
    """从已确认来源预览选中的端点。"""
    try:
        endpoints = []
        tcp_options = dict(
            purpose="service" if service else "endpoint",
            expected_service=service,
        )
        for protocol, values, options in (
            ("tcp", endpoint, tcp_options),
            ("udp", udp_endpoint, {"dns_name": dns_name}),
        ):
            for value in values or []:
                address, port = value.rsplit("=", 1)
                endpoints.append(
                    dict(address=address, port=int(port), protocol=protocol, **options)
                )
    except ValueError:
        handle_cli_error(InputValidationError("端点须使用 IP=端口。"))
        return
    _request(
        "POST",
        "previews",
        dict(
            environment=environment,
            location=location,
            cidr=cidr,
            source_ids=source_id or [],
            endpoints=endpoints,
        ),
    )
