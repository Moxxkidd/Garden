"""Web and HTTP adapters for network sources, previews and endpoint observations."""

from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlencode

from fastapi import APIRouter, File, Form, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from pydantic import TypeAdapter, ValidationError

from app.api.routes.identities import check_origin
from app.core.errors import ConflictError, GardenError, InputValidationError, ResourceNotFoundError
from app.db.bootstrap import session_scope
from app.models.network import NetworkRun
from app.schemas.network import (
    LOCAL_NAME,
    Label,
    NetworkHostQuery,
    NetworkHostsView,
    NetworkPreviewRequest,
    NetworkPreviewView,
    NetworkRunView,
    NetworkScopeRequest,
    NetworkSourceInput,
    NetworkSourceView,
    NetworkStartRequest,
    NetworkStartView,
    PreviewID,
    SystemRecord,
    SystemRecordImport,
)
from app.services.network_history import comparison_page
from app.services.network_os import import_system_record
from app.services.network_report import MEDIA_TYPES, ReportFormat, render_report
from app.services.network_sources import neighbors_supported
from app.services.network_web_links import entry_choices, run_links, set_link

router = APIRouter(tags=["network"])
templates = Jinja2Templates(directory=str(Path(__file__).resolve().parents[2] / "templates"))
source_input = TypeAdapter(NetworkSourceInput)
RunID = Annotated[int, Query(gt=0)]
Page = Annotated[int, Query(ge=1)]
PageSize = Annotated[int, Query(ge=1, le=100)]
WebLinkPath = "/api/network/runs/{run_id}/endpoints/{position}/web-links/{entry_id}"


@router.get("/api/network/comparisons")
def comparisons_api(
    before_run_id: RunID, after_run_id: RunID, page: Page = 1, page_size: PageSize = 20
):
    return comparison_page(before_run_id, after_run_id, page, page_size)


@router.get("/api/network/reports")
@router.get("/network/report-file", include_in_schema=False)
def report_api(
    run_id: RunID,
    after_run_id: Annotated[int | None, Query(gt=0)] = None,
    format: ReportFormat = "json",
    exact_addresses: bool = False,
):
    content, snapshot_id = render_report(run_id, after_run_id, format, exact_addresses)
    filename = f"network-report-{snapshot_id[:12]}.{format}"
    return Response(
        content,
        media_type=MEDIA_TYPES[format],
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
            "X-Network-Snapshot": snapshot_id,
        },
    )


@router.get("/network/comparisons", response_class=HTMLResponse, include_in_schema=False)
def comparisons_page(
    request: Request,
    before_run_id: RunID,
    after_run_id: RunID,
    page: Page = 1,
    page_size: PageSize = 20,
):
    result = comparison_page(before_run_id, after_run_id, page, page_size)
    return templates.TemplateResponse(
        request=request,
        name="network_comparison.html",
        context={
            "page_title": "网络运行比较",
            "result": result,
            "query": urlencode(
                dict(before_run_id=before_run_id, after_run_id=after_run_id, page_size=page_size)
            ),
        },
    )


@router.get("/api/network/runs/{run_id}/web-links")
def web_links_api(run_id: int):
    with session_scope() as session:
        if session.get(NetworkRun, run_id) is None:
            raise ResourceNotFoundError("所选网络运行不存在。")
        return run_links(session, run_id)


@router.put(WebLinkPath)
def link_web_entry(request: Request, run_id: int, position: int, entry_id: int):
    check_origin(request)
    return set_link(run_id, position, entry_id, linked=True)


@router.delete(WebLinkPath)
def unlink_web_entry(request: Request, run_id: int, position: int, entry_id: int):
    check_origin(request)
    return set_link(run_id, position, entry_id, linked=False)


@router.post("/api/network/previews", status_code=201)
def preview_api(
    request: Request, payload: NetworkPreviewRequest | NetworkScopeRequest
) -> NetworkPreviewView:
    return request.app.state.network_scan.preview(payload)


@router.get("/api/network/previews/{preview_id}")
def show_preview_api(request: Request, preview_id: PreviewID) -> NetworkPreviewView:
    return request.app.state.network_scan.show_preview(preview_id)


@router.post("/api/network/runs", status_code=202)
def start_api(request: Request, payload: NetworkStartRequest) -> NetworkStartView:
    return request.app.state.network_scan.start(payload.preview_id)


@router.get("/api/network/runs")
def runs_api(request: Request) -> list[NetworkRunView]:
    return request.app.state.network_scan.runs()


@router.get("/api/network/runs/{run_id}")
def show_api(request: Request, run_id: int) -> NetworkRunView:
    return request.app.state.network_scan.show(run_id)


@router.post("/api/network/runs/{run_id}/endpoints/{position}/system-records")
def system_record_api(
    request: Request, run_id: int, position: int, payload: SystemRecordImport
) -> NetworkRunView:
    check_origin(request)
    import_system_record(run_id, position, payload)
    return request.app.state.network_scan.show(run_id)


@router.post("/api/network/runs/{run_id}/cancel", response_model=NetworkRunView)
def cancel_api(request: Request, run_id: int):
    check_origin(request)
    run = request.app.state.network_scan.cancel(run_id)
    if "text/html" in request.headers.get("accept", ""):
        return RedirectResponse(f"/network/runs/{run.id}", status_code=303)
    return run


@router.post("/api/network/sources/previews", status_code=201)
def source_preview_api(request: Request, payload: NetworkSourceInput) -> NetworkSourceView:
    return request.app.state.network_scan.catalog.preview(payload)


@router.post("/api/network/sources")
def source_confirm_api(request: Request, payload: NetworkStartRequest) -> NetworkSourceView:
    return request.app.state.network_scan.catalog.confirm(payload.preview_id)


@router.get("/api/network/sources")
def sources_api(
    request: Request, environment: Annotated[Label, Query()] = LOCAL_NAME
) -> list[NetworkSourceView]:
    return request.app.state.network_scan.catalog.list_sources(environment)


@router.get("/api/network/hosts")
def hosts_api(request: Request, query: Annotated[NetworkHostQuery, Query()]) -> NetworkHostsView:
    return request.app.state.network_scan.hosts(query)


def _render_page(request, *, values=None, error=None, status_code=200):
    return templates.TemplateResponse(
        request=request,
        name="network.html",
        context={
            "page_title": "网络扫描",
            "runs": request.app.state.network_scan.runs(limit=20),
            "values": values or {"environment": LOCAL_NAME, "location": LOCAL_NAME},
            "error": error,
        },
        status_code=status_code,
    )


@router.get("/network", response_class=HTMLResponse, include_in_schema=False)
def network_page(
    request: Request,
    address: str = "",
    port: int | None = None,
    environment: str = LOCAL_NAME,
    location: str = LOCAL_NAME,
):
    return _render_page(
        request,
        values=dict(address=address, port=port or "", environment=environment, location=location),
    )


@router.post("/network/previews", include_in_schema=False)
def preview_page(
    request: Request,
    address: Annotated[str, Form()],
    port: Annotated[int, Form()],
    environment: Annotated[str, Form()] = LOCAL_NAME,
    location: Annotated[str, Form()] = LOCAL_NAME,
    expected_service: Annotated[str | None, Form()] = None,
):
    check_origin(request)
    values = dict(
        address=address,
        port=port,
        environment=environment,
        location=location,
        purpose="service" if expected_service else "endpoint",
        expected_service=expected_service or None,
    )
    try:
        preview = request.app.state.network_scan.preview(NetworkPreviewRequest(**values))
    except ValidationError as error:
        return _render_page(request, values=values, error=error.errors()[0]["msg"], status_code=422)
    except GardenError as error:
        return _render_page(request, values=values, error=str(error), status_code=400)
    return RedirectResponse(f"/network/previews/{preview.id}", status_code=303)


@router.get("/network/previews/{preview_id}", response_class=HTMLResponse, include_in_schema=False)
def show_preview_page(request: Request, preview_id: PreviewID):
    service = request.app.state.network_scan
    preview = service.show_preview(preview_id)
    sources = (
        service.catalog.list_sources(preview.environment, preview.scope.source_ids)
        if preview.scope and preview.scope.source_ids
        else []
    )
    return templates.TemplateResponse(
        request=request,
        name="network_plan.html",
        context={"page_title": "确认网络范围", "preview": preview, "sources": sources},
    )


@router.post("/network/runs", include_in_schema=False)
def start_page(request: Request, preview_id: Annotated[str, Form()]):
    check_origin(request)
    try:
        payload = NetworkStartRequest(preview_id=preview_id)
        run = request.app.state.network_scan.start(payload.preview_id)
    except ValidationError:
        return _render_page(request, error="网络扫描预览无效，请重新预览。", status_code=422)
    except ResourceNotFoundError as error:
        return _render_page(request, error=str(error), status_code=404)
    return RedirectResponse(f"/network/runs/{run.id}", status_code=303)


@router.get("/network/runs/{run_id}", response_class=HTMLResponse, include_in_schema=False)
def show_page(request: Request, run_id: int):
    return _render_run(request, run_id)


def _render_run(request, run_id, *, error=None, status_code=200):
    run = request.app.state.network_scan.show(run_id)
    with session_scope() as session:
        entries = entry_choices(session) if any(item.observed_at for item in run.endpoints) else []
        links = run_links(session, run_id)
    return templates.TemplateResponse(
        request=request,
        name="network_run.html",
        context={
            "page_title": f"网络运行 #{run.id}",
            "run": run,
            "error": error,
            "web_entries": entries,
            "web_links": links,
        },
        status_code=status_code,
    )


@router.post("/network/runs/{run_id}/endpoints/{position}/system-records", include_in_schema=False)
def system_record_page(
    request: Request,
    run_id: int,
    position: int,
    record_json: Annotated[str, Form()],
    same_object: Annotated[bool, Form()] = False,
):
    check_origin(request)
    try:
        record = SystemRecord.model_validate_json(record_json)
        import_system_record(
            run_id, position, SystemRecordImport(record=record, same_object=same_object)
        )
    except ValidationError as error:
        return _render_run(request, run_id, error=error.errors()[0]["msg"], status_code=422)
    except ConflictError as error:
        return _render_run(request, run_id, error=str(error), status_code=409)
    except InputValidationError as error:
        return _render_run(request, run_id, error=str(error), status_code=400)
    return RedirectResponse(f"/network/runs/{run_id}#endpoint-{position}", status_code=303)


@router.post("/network/runs/{run_id}/endpoints/{position}/web-links", include_in_schema=False)
def web_link_page(
    request: Request,
    run_id: int,
    position: int,
    entry_id: Annotated[int, Form()],
    action: Annotated[Literal["add", "remove"], Form()],
):
    check_origin(request)
    set_link(run_id, position, entry_id, linked=action == "add")
    return RedirectResponse(f"/network/runs/{run_id}#endpoint-{position}", status_code=303)


def _render_hosts(request, query, *, source_preview=None, error=None, status_code=200):
    catalog = request.app.state.network_scan.hosts(query)
    return templates.TemplateResponse(
        request=request,
        name="network_hosts.html",
        context={
            "page_title": "主机清单",
            "catalog": catalog,
            "source_names": {source.id: source.name for source in catalog.sources},
            "source_ids": query.source_ids,
            "source_preview": source_preview,
            "neighbors_supported": neighbors_supported(),
            "error": error,
        },
        status_code=status_code,
    )


@router.get("/network/hosts", response_class=HTMLResponse, include_in_schema=False)
def hosts_page(request: Request, query: Annotated[NetworkHostQuery, Query()]):
    return _render_hosts(request, query)


@router.post("/network/sources/previews", response_class=HTMLResponse, include_in_schema=False)
def source_preview_page(
    request: Request,
    kind: Annotated[Literal["csv", "explicit", "neighbors"], Form()],
    environment: Annotated[Label, Form()],
    name: Annotated[str, Form()],
    location: Annotated[str, Form()] = LOCAL_NAME,
    address: Annotated[str | None, Form()] = None,
    csv_file: Annotated[UploadFile | None, File()] = None,
):
    check_origin(request)
    query = NetworkHostQuery(environment=environment)
    values = dict(kind=kind, environment=environment, location=location, name=name)
    try:
        if kind == "csv":
            if csv_file is None:
                raise InputValidationError("请选择 UTF-8 CSV 文件。")
            csv_data = csv_file.file.read(1024 * 1024 + 1)
            if len(csv_data) > 1024 * 1024:
                raise InputValidationError("CSV 文件须小于或等于 1 MiB。")
            try:
                values["csv"] = csv_data.decode("utf-8")
            except UnicodeDecodeError as error:
                raise InputValidationError("CSV 文件须使用 UTF-8 编码。") from error
        elif kind == "explicit":
            values["address"] = address
        payload = source_input.validate_python(values)
        preview = request.app.state.network_scan.catalog.preview(payload)
    except ValidationError as error:
        return _render_hosts(request, query, error=error.errors()[0]["msg"], status_code=422)
    except GardenError as error:
        return _render_hosts(request, query, error=str(error), status_code=400)
    return _render_hosts(request, query, source_preview=preview)


@router.post("/network/sources", include_in_schema=False)
def source_confirm_page(request: Request, preview_id: Annotated[PreviewID, Form()]):
    check_origin(request)
    source = request.app.state.network_scan.catalog.confirm(preview_id)
    query = urlencode({"environment": source.environment})
    return RedirectResponse(f"/network/hosts?{query}", status_code=303)


@router.post("/network/scope-preview", include_in_schema=False)
def scope_preview_page(
    request: Request,
    environment: Annotated[Label, Form()],
    location: Annotated[str, Form()],
    ports: Annotated[str, Form()] = "",
    udp_ports: Annotated[str, Form()] = "",
    expected_service: Annotated[str | None, Form()] = None,
    dns_name: Annotated[str | None, Form()] = None,
    addresses: Annotated[list[str] | None, Form()] = None,
    cidr: Annotated[str | None, Form()] = None,
    source_ids: Annotated[list[str] | None, Form()] = None,
):
    check_origin(request)
    query = NetworkHostQuery(environment=environment)
    try:
        tcp_options = dict(
            purpose="service" if expected_service else "endpoint",
            expected_service=expected_service or None,
        )
        selection = [
            {"port": int(port), "protocol": transport, **options}
            for transport, numbers, options in (
                ("tcp", ports, tcp_options),
                ("udp", udp_ports, {"dns_name": dns_name}),
            )
            if numbers.strip()
            for port in numbers.split(",")
        ]
    except ValueError:
        return _render_hosts(request, query, error="请填写逗号分隔的端口。", status_code=422)
    try:
        payload = NetworkScopeRequest(
            environment=environment,
            cidr=cidr,
            source_ids=source_ids or [],
            location=location,
            endpoints=[
                {"address": address, **endpoint}
                for address in (addresses or [])
                for endpoint in selection
            ],
        )
        preview = request.app.state.network_scan.preview(payload)
    except ValidationError as error:
        return _render_hosts(request, query, error=error.errors()[0]["msg"], status_code=422)
    except GardenError as error:
        return _render_hosts(request, query, error=str(error), status_code=400)
    return RedirectResponse(f"/network/previews/{preview.id}", status_code=303)
