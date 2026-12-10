"""Shared multipart receiver used by the three ANPR Mobile examples."""

import argparse
import getpass
import hmac
import json
import os
import shutil
import tempfile
from pathlib import Path
from uuid import uuid4

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile

MAX_BYTES = 10 * 1024 * 1024
SECRET_HEADER = 'x-marearts-webhook-secret'


def store_delivery(output: Path, metadata: dict, photo: bytes | None, extension: str | None) -> str:
    output.mkdir(parents=True, exist_ok=True)
    delivery_id = uuid4().hex
    stage = Path(tempfile.mkdtemp(prefix='.incoming-', dir=output))
    try:
        (stage / 'metadata.json').write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding='utf-8')
        if photo is not None:
            (stage / f'photo{extension}').write_bytes(photo)
        stage.rename(output / delivery_id)
    except Exception:
        shutil.rmtree(stage)
        raise
    return delivery_id


def create_app(output: Path, shared_secret: str | None = None) -> FastAPI:
    if shared_secret is not None and (not shared_secret or any(not 33 <= ord(c) <= 126 for c in shared_secret)):
        raise ValueError('The shared secret must use printable ASCII without spaces')

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False)

    @app.post('/webhook')
    async def receive(request: Request) -> dict:
        if shared_secret is not None:
            if request.url.scheme != 'https':
                raise HTTPException(400, 'HTTPS required')
            supplied = request.headers.getlist(SECRET_HEADER)
            if len(supplied) != 1 or not hmac.compare_digest(supplied[0].encode(), shared_secret.encode()):
                raise HTTPException(403, 'Authentication failed')

        if request.headers.get('content-type', '').split(';', 1)[0].strip().lower() != 'multipart/form-data':
            raise HTTPException(415, 'Expected multipart/form-data')
        length = request.headers.get('content-length', '')
        if not length.isascii() or not length.isdecimal():
            raise HTTPException(411, 'Content-Length required')
        if len(length) > 8 or int(length) > MAX_BYTES:
            raise HTTPException(413, 'Request is too large')

        async with request.form(max_files=1, max_fields=4) as form:
            values = form.getlist('metadata_json')
            if len(values) != 1 or not isinstance(values[0], str):
                raise HTTPException(400, 'Expected one metadata_json field')
            try:
                metadata = json.loads(values[0])
            except json.JSONDecodeError:
                raise HTTPException(400, 'Invalid metadata_json') from None
            if not isinstance(metadata, dict):
                raise HTTPException(400, 'Expected metadata_json object')

            image = next((value for _, value in form.multi_items() if isinstance(value, UploadFile)), None)
            photo = await image.read() if image is not None else None
            extension = None
            if photo is not None:
                if photo.startswith(b'\xff\xd8\xff'):
                    extension = '.jpg'
                elif photo.startswith(b'\x89PNG\r\n\x1a\n'):
                    extension = '.png'
                else:
                    raise HTTPException(415, 'Expected a JPEG or PNG attachment')

        delivery_id = await run_in_threadpool(store_delivery, output, metadata, photo, extension)
        return {'received': True, 'delivery_id': delivery_id}

    return app


def run(*, tls: bool, authenticated: bool = False) -> None:
    parser = argparse.ArgumentParser(description='Receive ANPR Mobile webhook events')
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=9443 if tls else 9000)
    parser.add_argument('--output', type=Path, default=Path('received_plates'))
    if tls:
        parser.add_argument('--cert', required=True, help='HTTPS certificate chain in PEM format')
        parser.add_argument('--key', required=True, help='HTTPS private key file in PEM format')
    args = parser.parse_args()
    secret = None
    if authenticated:
        secret = os.environ.get('ANPR_WEBHOOK_HEADER_VALUE') or getpass.getpass('Shared secret: ')
    try:
        app = create_app(args.output, secret)
    except ValueError as error:
        parser.error(str(error))
    uvicorn.run(app, host=args.host, port=args.port, access_log=False, proxy_headers=False,
                ssl_certfile=args.cert if tls else None, ssl_keyfile=args.key if tls else None)
