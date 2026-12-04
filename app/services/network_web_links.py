"""Store operator-selected relationships without running either inventory module."""

from pydantic import TypeAdapter
from sqlalchemy import select

from app.core.errors import ResourceNotFoundError
from app.db.bootstrap import session_scope
from app.models.network import NetworkObservation, NetworkWebLink
from app.models.project import Project, ProjectEntry
from app.redaction.display import redact_display_text
from app.schemas.network import UTCTimestamp
from app.services.project_transactions import atomic_import

utc_timestamp = TypeAdapter(UTCTimestamp)


def entry_choices(session):
    return [
        dict(id=entry.id, project=project, name=entry.name, origin=entry.origin)
        for entry, project in session.execute(
            select(ProjectEntry, Project.name)
            .join(Project, Project.id == ProjectEntry.project_id)
            .order_by(Project.id, ProjectEntry.id)
        )
    ]


def run_links(session, run_id):
    links = {}
    pairs = session.execute(
        select(NetworkWebLink, ProjectEntry)
        .join(ProjectEntry, ProjectEntry.id == NetworkWebLink.entry_id)
        .where(NetworkWebLink.run_id == run_id)
        .order_by(NetworkWebLink.position, NetworkWebLink.entry_id)
    )
    for link, entry in pairs:
        links.setdefault(link.position, []).append(
            dict(
                entry_id=entry.id,
                project_id=entry.project_id,
                name=redact_display_text(entry.name),
                entry_origin=link.entry_origin,
                linked_at=utc_timestamp.dump_python(
                    utc_timestamp.validate_python(link.linked_at), mode="json"
                ),
                href=f"/projects/{entry.project_id}#entry-{entry.id}",
            )
        )
    return links


def set_link(run_id: int, position: int, entry_id: int, *, linked: bool):
    with session_scope() as session, atomic_import(session):
        observation = session.get(NetworkObservation, (run_id, position))
        if observation is None or observation.observed_at is None:
            raise ResourceNotFoundError("所选端点观察不存在。")
        existing = session.get(NetworkWebLink, (run_id, position, entry_id))
        if linked and existing is None:
            entry = session.get(ProjectEntry, entry_id)
            if entry is None:
                raise ResourceNotFoundError("Web 入口不存在。")
            session.add(
                NetworkWebLink(
                    run_id=run_id,
                    position=position,
                    entry_id=entry_id,
                    entry_origin=entry.origin,
                )
            )
        elif not linked and existing is not None:
            session.delete(existing)
        session.flush()
        return run_links(session, run_id).get(position, [])
