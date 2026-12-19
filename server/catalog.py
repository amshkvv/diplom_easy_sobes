import json
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator
from sqlalchemy import JSON, CheckConstraint, String, false, func, select
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.orm import Mapped, mapped_column

from accounts import Db
from database import Base
from materials import BANK_MANIFEST, REVIEW_MANIFEST, STACK_SLUGS, require_material_access
from models import Publication, new_id
from publications import Admin, visible_publications

router = APIRouter(prefix='/api')
PUBLICATION_TYPES = {'question': 'question', 'livecoding': 'task'}

Kind = Literal['question', 'livecoding', 'review']
Grade = Literal['Intern', 'Junior', 'Middle', 'Senior', 'Principal']
Label = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=150)]


class Company(BaseModel):
    model_config = ConfigDict(extra='forbid')

    slug: Label
    name: Label


class DiffLine(BaseModel):
    model_config = ConfigDict(extra='forbid')

    num: int = Field(strict=True, ge=0, le=1_000_000)
    kind: Literal['context', 'removed', 'added']
    code: str = Field(max_length=4000)


class ReviewFile(BaseModel):
    model_config = ConfigDict(extra='forbid')

    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=512)]
    lines: list[DiffLine] = Field(max_length=2000)


class Draft(BaseModel):
    model_config = ConfigDict(extra='forbid')

    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=600)]
    topic: Annotated[str, StringConstraints(strip_whitespace=True, max_length=150)] = ''
    body: str = Field(default='', max_length=500_000)
    answer: str = Field(default='', max_length=500_000)
    grades: list[Grade] = Field(default_factory=list, max_length=5)
    companies: list[Company] = Field(default_factory=list, max_length=100)
    difficulty: Annotated[str, StringConstraints(strip_whitespace=True, max_length=50)] = ''
    tags: list[Label] = Field(default_factory=list, max_length=50)
    environment: list[Label] = Field(default_factory=list, max_length=50)
    files: list[ReviewFile] = Field(default_factory=list, max_length=25)

    @field_validator('files')
    @classmethod
    def limit_diff(cls, files: list[ReviewFile]) -> list[ReviewFile]:
        if sum(len(file.lines) for file in files) > 10_000:
            raise ValueError('Дифф содержит слишком много строк')
        if sum(len(line.code) for file in files for line in file.lines) > 500_000:
            raise ValueError('Дифф слишком длинный')
        return files


class CatalogItem(Base):
    __tablename__ = 'catalog_items'
    __table_args__ = (
        CheckConstraint("kind IN ('question', 'livecoding', 'review')", name='ck_catalog_kind'),
        CheckConstraint('archived OR data IS NOT NULL', name='ck_catalog_active_data'),
    )

    stack: Mapped[str] = mapped_column(String(50), primary_key=True)
    kind: Mapped[str] = mapped_column(String(10), primary_key=True)
    id: Mapped[str] = mapped_column(String(200), primary_key=True)
    archived: Mapped[bool] = mapped_column(server_default=false())
    data: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))


def require_stack(stack: str) -> None:
    if stack in STACK_SLUGS:
        return
    for manifest in (BANK_MANIFEST, REVIEW_MANIFEST):
        if any(entry['stack'] == stack for entry in json.loads(manifest.read_bytes())):
            return
    raise HTTPException(404, 'Стек не найден')


def validate_draft(kind: Kind, draft: Draft, *, creating: bool = False) -> None:
    if kind == 'review' and draft.difficulty not in ('Легко', 'Средне', 'Сложно'):
        raise HTTPException(422, 'Укажите сложность ревью')
    if creating:
        if len(draft.title) > 200:
            raise HTTPException(422, 'Заголовок должен быть не длиннее 200 символов')
        if not draft.topic:
            raise HTTPException(422, 'Укажите тему')
        if kind != 'question' and not draft.body.strip():
            raise HTTPException(422, 'Добавьте условие задачи')
        if kind != 'review' and not draft.grades:
            raise HTTPException(422, 'Укажите хотя бы один грейд')


def source_exists(db: Db, stack: str, kind: Kind, item_id: str) -> bool:
    if item_id.startswith('pub-'):
        publication_type = PUBLICATION_TYPES.get(kind)
        if publication_type is None:
            return False
        return db.scalar(select(Publication.id).where(
            Publication.id == item_id, Publication.stack == stack,
            Publication.type == publication_type, Publication.status == 'approved',
        )) is not None

    manifest = REVIEW_MANIFEST if kind == 'review' else BANK_MANIFEST
    try:
        items = json.loads((manifest.parent / f'{stack}.json').read_bytes())
    except FileNotFoundError:
        return False
    if kind == 'review':
        return any(item['slug'] == item_id for item in items)
    return any(item['id'] == item_id and item['kind'] == kind for item in items)


def require_item(db: Db, stack: str, kind: Kind, item_id: str) -> None:
    if db.get(CatalogItem, (stack, kind, item_id)) is None and not source_exists(db, stack, kind, item_id):
        raise HTTPException(404, 'Материал не найден')


def upsert_item(db: Db, item: CatalogItem) -> None:
    insert = sqlite.insert if db.get_bind().dialect.name == 'sqlite' else postgresql.insert
    statement = insert(CatalogItem).values(
        stack=item.stack, kind=item.kind, id=item.id, archived=item.archived, data=item.data,
    )
    changes = {'archived': statement.excluded.archived}
    if not item.archived:
        changes['data'] = statement.excluded.data
    db.execute(statement.on_conflict_do_update(index_elements=['stack', 'kind', 'id'], set_=changes))
    db.commit()


def item_view(item: CatalogItem, *, summary: bool = False) -> dict:
    data = None if item.archived else item.data
    if summary and data is not None:
        fields = ['title', 'topic', 'grades', 'companies', 'difficulty', 'tags']
        if item.kind == 'livecoding':
            fields.append('body')
        elif item.kind == 'review':
            fields.extend(('body', 'environment', 'files'))
        data = {**{field: data[field] for field in fields}, 'hasAnswer': bool(data['answer'].strip())}
    return {'id': item.id, 'stack': item.stack, 'kind': item.kind, 'archived': item.archived, 'data': data}


@router.get('/catalog/counts', dependencies=[Depends(require_material_access)])
def catalog_counts(db: Db):
    totals = {stack: {'question': 0, 'livecoding': 0, 'review': 0} for stack in STACK_SLUGS}

    def add(stack: str, kind: str, amount: int):
        if stack in totals:
            totals[stack][kind] += amount

    for row in json.loads(BANK_MANIFEST.read_bytes()):
        add(row['stack'], 'question', row.get('questions', row['count']))
        add(row['stack'], 'livecoding', row.get('livecoding', 0))
    for row in json.loads(REVIEW_MANIFEST.read_bytes()):
        add(row['stack'], 'review', row['count'])

    published = visible_publications(None).with_only_columns(
        Publication.stack, Publication.type, func.count(),
    ).group_by(Publication.stack, Publication.type)
    for stack, type_, count in db.execute(published):
        add(stack, 'question' if type_ == 'question' else 'livecoding', count)

    overlays = select(CatalogItem.stack, CatalogItem.kind, CatalogItem.id, CatalogItem.archived)
    for stack, kind, item_id, archived in db.execute(overlays):
        if archived and not item_id.startswith(('admin-', 'pub-')):
            add(stack, kind, -1)
        elif not archived and item_id.startswith('admin-'):
            add(stack, kind, 1)

    return {stack: {kind: max(0, count) for kind, count in items.items()} for stack, items in totals.items()}


@router.get('/catalog/{stack}', dependencies=[Depends(require_material_access)])
def list_catalog(stack: str, db: Db, kind: Kind | None = None):
    require_stack(stack)
    query = select(CatalogItem).where(CatalogItem.stack == stack)
    if kind is not None:
        query = query.where(CatalogItem.kind == kind)
    return [item_view(item, summary=True) for item in db.scalars(query.order_by(CatalogItem.kind, CatalogItem.id))]


@router.get('/catalog/{stack}/{kind}/{item_id}', dependencies=[Depends(require_material_access)])
def catalog_detail(stack: str, kind: Kind, item_id: str, db: Db):
    require_stack(stack)
    item = db.get(CatalogItem, (stack, kind, item_id))
    if item is None:
        raise HTTPException(404, 'Материал не найден')
    return item_view(item)


@router.post('/admin/catalog/{stack}/{kind}', status_code=201)
def create_item(stack: str, kind: Kind, draft: Draft, db: Db, admin: Admin):
    require_stack(stack)
    validate_draft(kind, draft, creating=True)
    item = CatalogItem(stack=stack, kind=kind, id=f'admin-{new_id()}', archived=False, data=draft.model_dump())
    result = item_view(item)
    db.add(item)
    db.commit()
    return result


@router.put('/admin/catalog/{stack}/{kind}/{item_id}')
def replace_item(stack: str, kind: Kind, item_id: str, draft: Draft, db: Db, admin: Admin):
    require_stack(stack)
    require_item(db, stack, kind, item_id)
    validate_draft(kind, draft)
    item = CatalogItem(stack=stack, kind=kind, id=item_id, archived=False, data=draft.model_dump())
    upsert_item(db, item)
    return item_view(item)


@router.delete('/admin/catalog/{stack}/{kind}/{item_id}', status_code=204)
def archive_item(stack: str, kind: Kind, item_id: str, db: Db, admin: Admin):
    require_stack(stack)
    require_item(db, stack, kind, item_id)
    upsert_item(db, CatalogItem(stack=stack, kind=kind, id=item_id, archived=True, data=None))
    return Response(status_code=204)
