import json
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Path as ParamPath, Response
from fastapi.responses import FileResponse

from accounts import CurrentUser


MATERIALS_DIR = Path(__file__).resolve().parent / 'materials'
BANK_MANIFEST = MATERIALS_DIR / 'bank' / 'manifest.json'
REVIEW_MANIFEST = MATERIALS_DIR / 'code-review' / 'manifest.json'
STACK_REGISTRY = MATERIALS_DIR.parents[1] / 'shared' / 'stacks.json'
STACK_LABELS = {item['slug']: item['label'] for item in json.loads(STACK_REGISTRY.read_bytes())}
STACK_SLUGS = tuple(STACK_LABELS)
CACHE_CONTROL = 'private, no-store'

Section = Literal['bank', 'code-review']
Stack = Annotated[str, ParamPath(pattern=r'^[a-z0-9][a-z0-9-]{0,49}$')]
Shard = Annotated[str, ParamPath(pattern=r'^[0-9a-f]{2}$')]


def require_material_access(_user: CurrentUser, response: Response):
    response.headers['Cache-Control'] = CACHE_CONTROL


router = APIRouter(prefix='/api/materials', dependencies=[Depends(require_material_access)])


def json_file(path: Path) -> FileResponse:
    if not path.is_file():
        raise HTTPException(404, 'Материал не найден')
    return FileResponse(path, media_type='application/json', headers={'Cache-Control': CACHE_CONTROL})


@router.get('/{section}/manifest.json')
def manifest(section: Section):
    return json_file(MATERIALS_DIR / section / 'manifest.json')


@router.get('/{section}/{stack}.json')
def stack_materials(section: Section, stack: Stack):
    path = MATERIALS_DIR / section / f'{stack}.json'
    if stack in STACK_SLUGS and not path.is_file():
        return []
    return json_file(path)


@router.get('/bank/answers/{stack}/{shard}.json')
def bank_answers(stack: Stack, shard: Shard):
    return json_file(MATERIALS_DIR / 'bank' / 'answers' / stack / f'{shard}.json')
