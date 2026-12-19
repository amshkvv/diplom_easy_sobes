from io import BytesIO
from struct import error as StructError

from fastapi import HTTPException, Request
from PIL import Image, ImageOps
from starlette.datastructures import UploadFile
from starlette.exceptions import HTTPException as StarletteHTTPException

MAX_UPLOAD_BYTES = 5 * 1024 * 1024
MAX_REQUEST_BYTES = MAX_UPLOAD_BYTES + 16 * 1024  # С запасом на заголовки multipart.
MAX_PIXELS = 20_000_000
MAX_SIDE = 512
MAX_STORED_BYTES = 512 * 1024
TOO_LARGE = 'Размер файла должен быть не больше 5 МБ'
INVALID_IMAGE = 'Выберите изображение в формате JPEG, PNG или WebP'


def avatar_url(revision: str | None) -> str | None:
    return f'/api/auth/avatar/{revision}' if revision else None


async def read_avatar(request: Request) -> bytes:
    content_type = request.headers.get('content-type', '').partition(';')[0].strip().lower()
    if content_type != 'multipart/form-data':
        raise HTTPException(422, 'Выберите файл для аватара')

    size = 0

    async def receive():
        nonlocal size
        message = await request.receive()
        size += len(message.get('body', b''))
        if size > MAX_REQUEST_BYTES:
            raise HTTPException(413, TOO_LARGE)
        return message

    limited_request = Request(request.scope, receive=receive)
    try:
        async with limited_request.form(max_files=1, max_fields=0) as form:
            file = form.get('file')
            if not isinstance(file, UploadFile):
                raise HTTPException(422, 'Выберите файл для аватара')
            data = await file.read(MAX_UPLOAD_BYTES + 1)
    except StarletteHTTPException as error:
        if error.status_code == 400:
            raise HTTPException(400, 'Не удалось прочитать загруженный файл') from error
        raise

    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(413, TOO_LARGE)
    return data


def normalize_avatar(data: bytes) -> bytes:
    try:
        with Image.open(BytesIO(data), formats=('JPEG', 'PNG', 'WEBP')) as source:
            if source.width * source.height > MAX_PIXELS:
                raise HTTPException(413, 'Разрешение изображения должно быть не больше 20 Мп')
            image = ImageOps.exif_transpose(source).convert('RGBA')
            side = min(image.width, image.height, MAX_SIDE)
            square = ImageOps.fit(image, (side, side), method=Image.Resampling.LANCZOS)
            square.info.clear()
            output = BytesIO()
            square.save(output, 'WEBP', quality=85)
    except Image.DecompressionBombError as error:
        raise HTTPException(413, 'Разрешение изображения должно быть не больше 20 Мп') from error
    except (OSError, ValueError, SyntaxError, StructError) as error:
        raise HTTPException(422, INVALID_IMAGE) from error

    if output.tell() > MAX_STORED_BYTES:
        raise HTTPException(413, 'Выберите изображение меньшего размера')
    return output.getvalue()
