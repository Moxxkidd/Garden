"""正式 CLI 与本机 Garden Web UI 之间的最小 HTTP 适配。"""

from __future__ import annotations

import json
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from app.core.errors import GardenError
from app.schemas.assessment import (
    AssessmentRunView,
    CoverageDifferenceView,
    PassiveCoverageStartRequest,
)
from app.schemas.scan import ScanOptions, ScanRunView


class LocalApiError(GardenError):
    """本机 Web UI 未就绪或返回不可用响应。"""


class LocalScanApi:
    def __init__(self, base_url: str, *, session_token: str | None = None) -> None:
        self.base_url = base_url.rstrip("/")
        if session_token is None:
            from app.cli.paths import formal_runtime_paths
            from app.cli.web_runtime import WebRuntimeManager

            paths = formal_runtime_paths()
            runtime = WebRuntimeManager(paths=paths)._load_state() if paths else None
            session_token = (
                runtime.session_token if runtime and runtime.base_url == self.base_url else ""
            )
        self.session_token = session_token

    def start_scan(
        self, url: str, options: ScanOptions, *, project_entry_id: int | None = None
    ) -> ScanRunView:
        payload = {"url": url, "options": options.model_dump(exclude_unset=True)}
        if project_entry_id is not None:
            payload["project_entry_id"] = project_entry_id
        return self._scan_request("POST", "/api/scans", payload)

    def get_scan(self, scan_run_id: int) -> ScanRunView:
        return self._scan_request("GET", f"/api/scans/{scan_run_id}")

    def cancel_scan(self, scan_run_id: int) -> ScanRunView:
        return self._scan_request("POST", f"/api/scans/{scan_run_id}/cancel")

    def start_assessment(
        self,
        request: PassiveCoverageStartRequest,
    ) -> AssessmentRunView:
        payload = request.model_dump(exclude_none=True)
        return AssessmentRunView.model_validate(
            self._request_json("POST", "/api/assessments", payload)
        )

    def get_assessment(self, assessment_id: int) -> AssessmentRunView:
        return AssessmentRunView.model_validate(
            self._request_json("GET", f"/api/assessments/{assessment_id}")
        )

    def cancel_assessment(self, assessment_id: int) -> AssessmentRunView:
        return AssessmentRunView.model_validate(
            self._request_json("POST", f"/api/assessments/{assessment_id}/cancel")
        )

    def list_coverage_differences(
        self,
        assessment_id: int,
    ) -> list[CoverageDifferenceView]:
        payload = self._request_json("GET", f"/api/assessments/{assessment_id}/differences")
        return [CoverageDifferenceView.model_validate(item) for item in payload]

    def _scan_request(
        self, method: str, path: str, payload: dict[str, object] | None = None
    ) -> ScanRunView:
        return ScanRunView.model_validate(self._request_json(method, path, payload))

    def _request_json(
        self,
        method: str,
        path: str,
        payload: dict[str, object] | None = None,
    ):
        data = self.request_bytes(method, path, payload)
        try:
            return json.loads(data)
        except ValueError as error:
            raise LocalApiError(f"无法连接本机 Garden Web UI：{error}") from error

    def request_bytes(
        self,
        method: str,
        path: str,
        payload: dict[str, object] | None = None,
    ) -> bytes:
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {"content-type": "application/json"} if data else {}
        if self.session_token:
            headers["Authorization"] = f"Bearer {self.session_token}"
        request = Request(
            f"{self.base_url}{path}",
            data=data,
            method=method,
            headers=headers,
        )
        try:
            with urlopen(request, timeout=120 if path == "/_garden/quiesce" else 5) as response:  # noqa: S310 - loopback URL only
                return response.read()
        except HTTPError as error:
            detail = error.read().decode("utf-8", errors="replace")
            raise LocalApiError(f"本机 Garden Web UI 返回 HTTP {error.code}: {detail}") from error
        except (URLError, OSError, ValueError) as error:
            raise LocalApiError(f"无法连接本机 Garden Web UI：{error}") from error
