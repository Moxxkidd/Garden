"""Web and HTTP entry points for a single-endpoint network observation."""

from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError

from app.api.routes.identities import check_origin
from app.core.errors import ResourceNotFoundError, TargetPolicyError
from app.schemas.network import (
    LOCAL_NAME,
    NetworkPreviewRequest,
    NetworkPreviewView,
    NetworkRunView,
    NetworkStartRequest,
    NetworkStartView,
)

router = APIRouter(tags=["network"])
templates = Jinja2Templates(directory=str(Path(__file__).resolve().parents[2] / "templates"))


@router.post("/api/network/previews", status_code=201)
def preview_api(request: Request, payload: NetworkPreviewRequest) -> NetworkPreviewView:
    return request.app.state.network_scan.preview(payload)


@router.post("/api/network/runs", status_code=202)
def start_api(request: Request, payload: NetworkStartRequest) -> NetworkStartView:
    return request.app.state.network_scan.start(payload.preview_id)


@router.get("/api/network/runs")
def runs_api(request: Request) -> list[NetworkRunView]:
    return request.app.state.network_scan.runs()


@router.get("/api/network/runs/{run_id}")
def show_api(request: Request, run_id: int) -> NetworkRunView:
    return request.app.state.network_scan.show(run_id)


def _render_page(request, *, preview=None, values=None, error=None, status_code=200):
    return templates.TemplateResponse(
        request=request,
        name="network.html",
        context={
            "page_title": "网络扫描",
            "runs": request.app.state.network_scan.runs(limit=20),
            "preview": preview,
            "values": values or {"environment": LOCAL_NAME, "location": LOCAL_NAME},
            "error": error,
        },
        status_code=status_code,
    )


@router.get("/network", response_class=HTMLResponse, include_in_schema=False)
def network_page(request: Request):
    return _render_page(request)


@router.post("/network/previews", response_class=HTMLResponse, include_in_schema=False)
def preview_page(
    request: Request,
    address: Annotated[str, Form()],
    port: Annotated[int, Form()],
    environment: Annotated[str, Form()] = LOCAL_NAME,
    location: Annotated[str, Form()] = LOCAL_NAME,
):
    check_origin(request)
    values = dict(address=address, port=port, environment=environment, location=location)
    try:
        preview = request.app.state.network_scan.preview(NetworkPreviewRequest(**values))
    except ValidationError as error:
        return _render_page(request, values=values, error=error.errors()[0]["msg"], status_code=422)
    except TargetPolicyError as error:
        return _render_page(request, values=values, error=str(error), status_code=400)
    return _render_page(request, preview=preview, values=values)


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
    run = request.app.state.network_scan.show(run_id)
    return templates.TemplateResponse(
        request=request,
        name="network_run.html",
        context={"page_title": f"网络运行 #{run.id}", "run": run},
    )
