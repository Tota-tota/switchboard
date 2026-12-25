import base64
import os
import secrets
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field, StringConstraints

from flags import Environment, Repository, RevisionConflict, bucket

repository = Repository(Path(os.getenv('SWITCHBOARD_DB', 'switchboard.sqlite3')))


@asynccontextmanager
async def lifespan(app):
    if os.getenv('SWITCHBOARD_REQUIRE_AUTH') == '1' and not os.getenv('SWITCHBOARD_OPERATOR_PASSWORD'):
        raise RuntimeError('Operator password is required')
    repository.initialize()
    yield


app = FastAPI(title='Switchboard', lifespan=lifespan)


@app.get('/', include_in_schema=False)
def dashboard():
    return FileResponse(Path(__file__).with_name('index.html'))


@app.middleware('http')
async def protect_operator(request: Request, call_next):
    password = os.getenv('SWITCHBOARD_OPERATOR_PASSWORD')
    protected = (request.url.path == '/' or request.url.path.endswith('/history')
                 or request.method in {'PUT', 'POST'})
    if protected and password:
        expected = b'Basic ' + base64.b64encode(f'operator:{password}'.encode())
        if not secrets.compare_digest(request.headers.get('authorization', '').encode(), expected):
            return JSONResponse({'detail': 'Operator authentication required'}, status_code=401,
                                headers={'WWW-Authenticate': 'Basic realm="Switchboard"'})
    if request.method in {'PUT', 'POST'}:
        origin = request.headers.get('origin')
        if origin and origin != str(request.base_url).rstrip('/'):
            return JSONResponse({'detail': 'Origin not allowed'}, status_code=403)
        if request.headers.get('content-type', '').split(';')[0].strip().lower() != 'application/json':
            return JSONResponse({'detail': 'Use application/json'}, status_code=415)
    return await call_next(request)


class Publish(BaseModel):
    rollout: int = Field(ge=0, le=100, strict=True)
    expected_revision: int = Field(ge=1, strict=True)
    testers: list[Annotated[str, StringConstraints(strip_whitespace=True, pattern=r'^[A-Za-z0-9_.-]{1,64}$')]] = Field(default_factory=list, max_length=20)


class Rollback(BaseModel):
    revision: int = Field(ge=1, strict=True)
    expected_revision: int = Field(ge=1, strict=True)


@app.get('/api/{environment}/flag')
def flag(environment: Environment):
    return repository.current(environment)


@app.get('/api/{environment}/history')
def history(environment: Environment):
    return repository.history(environment)


@app.get('/api/{environment}/evaluate')
def evaluate(environment: Environment, subject: str = Query(min_length=1, max_length=128)):
    current = repository.current(environment)
    return {'enabled': current.enabled(subject), 'bucket': bucket(environment, current.key, subject),
            'revision': current.revision}


@app.put('/api/{environment}/flag')
def publish(environment: Environment, change: Publish):
    try:
        return repository.change(environment, change.rollout, change.expected_revision, 'local-operator',
                                 testers=change.testers)
    except RevisionConflict as error:
        raise HTTPException(409, 'Flag changed. Refresh and try again.') from error


@app.post('/api/{environment}/rollback')
def rollback(environment: Environment, change: Rollback):
    try:
        return repository.change(environment, None, change.expected_revision, 'local-operator',
                                 rollback_to=change.revision)
    except RevisionConflict as error:
        raise HTTPException(409, 'Flag changed. Refresh and try again.') from error
    except LookupError as error:
        raise HTTPException(404, str(error)) from error
