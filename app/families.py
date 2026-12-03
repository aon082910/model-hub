"""Versions of the same model grouped into a family."""
from typing import Optional

from sqlalchemy import func
from sqlmodel import Session, select

from app import sources
from app.models import Model3D, ModelFamily


def members(session: Session, family_id: int) -> list:
    return session.exec(select(Model3D).where(Model3D.family_id == family_id).order_by(Model3D.created_at, Model3D.id)).all()


def family_summary(session: Session, model: Model3D) -> Optional[dict]:
    if not model.family_id:
        return None
    family = session.get(ModelFamily, model.family_id)
    if not family:
        return None
    return {"id": family.id, "name": family.name, "members": [
        {"id": m.id, "filename": m.filename, "extension": m.extension, "version_label": m.version_label, "created_at": m.created_at,
         "size_bytes": m.size_bytes, "recommended": m.recommended}
        for m in members(session, family.id)]}


def leave_families(session: Session, family_ids) -> None:
    """After models left the index: dissolve any family that is down to one model (or none). Does not commit."""
    for fid in {f for f in family_ids if f}:
        left = members(session, fid)
        if len(left) <= 1:
            for m in left:
                m.family_id, m.version_label = None, None
                session.add(m)
            family = session.get(ModelFamily, fid)
            if family:
                session.delete(family)


def group(session: Session, model_ids: list, name: Optional[str] = None) -> ModelFamily:
    """Put these models in one family (joining existing families together). Commits."""
    models = session.exec(select(Model3D).where(Model3D.id.in_(model_ids))).all()
    existing = sorted({m.family_id for m in models if m.family_id})
    family = session.get(ModelFamily, existing[0]) if existing else ModelFamily()
    if name:
        family.name = name
    session.add(family)
    session.flush()
    absorbed = set(existing[1:])
    for other in absorbed:
        for m in members(session, other):
            m.family_id = family.id
            session.add(m)
        gone = session.get(ModelFamily, other)
        if gone:
            session.delete(gone)
    for m in models:
        m.family_id = family.id
        session.add(m)
    session.commit()
    session.refresh(family)
    return family


def suggest(session: Session, model: Model3D, limit: int = 10) -> list:
    """Other models that look like versions of this one: the same shape, or the same name apart from a version suffix."""
    out, seen = [], {model.id}
    mine = sources.suggest_query(model.filename).lower()
    candidates = []
    if model.geometry_hash:
        candidates += session.exec(select(Model3D).where(Model3D.geometry_hash == model.geometry_hash, Model3D.id != model.id)).all()
    if mine:
        for other in session.exec(select(Model3D).where(Model3D.id != model.id, Model3D.filename.ilike(f"%{mine.split()[0]}%")).limit(300)).all():
            if sources.suggest_query(other.filename).lower() == mine:
                candidates.append(other)
    for other in candidates:
        if other.id in seen or (model.family_id and other.family_id == model.family_id):
            continue
        seen.add(other.id)
        out.append({"id": other.id, "filename": other.filename, "size_bytes": other.size_bytes, "in_family": other.family_id,
                    "same_shape": bool(model.geometry_hash and other.geometry_hash == model.geometry_hash)})
        if len(out) >= limit:
            break
    return out


# ---------- one model made of several files (a figure and its diorama, the 3MF and the STLs...) ----------

MAX_FOLDER_FILES = 50     # a folder with more model files than this is a dump of many models, not one model


def _folder(path: str) -> str:
    """The folder a model file sits in, relative to the library ("" for the library folder itself)."""
    return path.replace("\\", "/").rsplit("/", 1)[0] if "/" in path.replace("\\", "/") else ""


def folder_groups(session: Session) -> list:
    """Folders holding 2..MAX_FOLDER_FILES model files that are not already one group, as
    [{"folder", "name", "model_ids", "files", "skipped"}]. Files at the top of the library are never grouped:
    that folder holds many unrelated models. A file already grouped with files in another folder stays where it is
    (it is counted in "skipped")."""
    from app.config import MODEL_EXTENSIONS
    rows = session.exec(select(Model3D.id, Model3D.path, Model3D.family_id)
                        .where(Model3D.extension.in_(MODEL_EXTENSIONS))).all()
    by_folder, folder_of_family = {}, {}
    for mid, path, fid in rows:
        folder = _folder(path)
        by_folder.setdefault(folder, []).append((mid, fid))
        if fid:
            folder_of_family.setdefault(fid, set()).add(folder)
    out = []
    for folder, items in sorted(by_folder.items()):
        if not folder or len(items) < 2 or len(items) > MAX_FOLDER_FILES:
            continue
        usable = [(mid, fid) for mid, fid in items if not fid or folder_of_family[fid] == {folder}]
        fids = {fid for _, fid in usable}
        if len(usable) < 2 or (len(fids) == 1 and None not in fids):     # too few, or already one group
            continue
        out.append({"folder": folder, "name": folder.rsplit("/", 1)[-1][:40], "model_ids": [mid for mid, _ in usable],
                    "files": len(usable), "skipped": len(items) - len(usable)})
    return out


def group_by_folder(session: Session, folders: Optional[list] = None) -> dict:
    """Group the files of each folder from folder_groups() (or only the folders named) into one model. Commits.
    Running it again later adds new files to their folder's group."""
    wanted = set(folders) if folders is not None else None
    groups = [g for g in folder_groups(session) if wanted is None or g["folder"] in wanted]
    for g in groups:
        existing = session.exec(select(Model3D.family_id).where(Model3D.id.in_(g["model_ids"]), Model3D.family_id.is_not(None))).first()
        keep_name = existing and (session.get(ModelFamily, existing) or ModelFamily()).name
        group(session, g["model_ids"], None if keep_name else g["name"])
    return {"groups": len(groups), "files": sum(g["files"] for g in groups)}
