"""API router composition."""

from fastapi import APIRouter

from app.api.routes.assessments import router as assessments_router
from app.api.routes.assets import router as assets_router
from app.api.routes.collection_pages import router as collection_pages_router
from app.api.routes.collection_queue import router as collection_queue_router
from app.api.routes.credentials import router as credentials_router
from app.api.routes.delivery import router as delivery_router
from app.api.routes.demo_auth import router as demo_auth_router
from app.api.routes.evidence import router as evidence_router
from app.api.routes.findings import router as findings_router
from app.api.routes.health import router as health_router
from app.api.routes.identities import router as identities_router
from app.api.routes.inventory import router as inventory_router
from app.api.routes.jobs import router as jobs_router
from app.api.routes.maintenance import router as maintenance_router
from app.api.routes.network import router as network_router
from app.api.routes.pages import router as pages_router
from app.api.routes.project_pages import router as project_pages_router
from app.api.routes.projects import router as projects_router
from app.api.routes.scan_preview_pages import router as scan_preview_router
from app.api.routes.scans import router as scans_router
from app.api.routes.sessions import router as sessions_router
from app.api.routes.targets import router as targets_router

api_router = APIRouter()
api_router.include_router(maintenance_router)
api_router.include_router(delivery_router)
api_router.include_router(collection_queue_router)
api_router.include_router(collection_pages_router)
api_router.include_router(projects_router)
api_router.include_router(project_pages_router)
api_router.include_router(identities_router)
api_router.include_router(assets_router)
api_router.include_router(pages_router)
api_router.include_router(network_router)
api_router.include_router(scan_preview_router)
api_router.include_router(scans_router)
api_router.include_router(assessments_router)
api_router.include_router(targets_router)
api_router.include_router(credentials_router)
api_router.include_router(jobs_router)
api_router.include_router(sessions_router)
api_router.include_router(inventory_router)
api_router.include_router(findings_router)
api_router.include_router(evidence_router)
api_router.include_router(demo_auth_router)
api_router.include_router(health_router)
