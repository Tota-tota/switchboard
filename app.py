import base64
import os
import secrets
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Path as APIPath, Query, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field, StringConstraints
from starlette.middleware.trustedhost import TrustedHostMiddleware

from flags import DuplicateName, Environment, InvalidSDKKey, Repository, RevisionConflict, bucket

repository = Repository(Path(os.getenv('SWITCHBOARD_DB', 'switchboard.sqlite3')))
Slug = Annotated[str, APIPath(pattern=r'^[a-z][a-z0-9-]{0,62}$')]
PREFIX = '/api/projects/{project}/environments/{environment}/flags/{key}'
bearer = HTTPBearer(auto_error=False)


def demo_enabled():
    return os.getenv('SWITCHBOARD_REQUIRE_AUTH') != '1' and os.getenv('SWITCHBOARD_LOCAL_DEMO') == '1'


@asynccontextmanager
async def lifespan(app):
    if not demo_enabled() and not os.getenv('SWITCHBOARD_OPERATOR_PASSWORD'):
        raise RuntimeError('Operator password is required')
    repository.initialize(demo_key=demo_enabled())
    yield


app = FastAPI(title='Switchboard', lifespan=lifespan)


@app.exception_handler(LookupError)
async def not_found(request: Request, error: LookupError):
    return JSONResponse({'detail': str(error)}, status_code=404)


@app.exception_handler(DuplicateName)
async def duplicate(request: Request, error: DuplicateName):
    return JSONResponse({'detail': 'This name is already in use'}, status_code=409)


@app.get('/', include_in_schema=False)
def dashboard():
    return FileResponse(Path(__file__).with_name('index.html'))


@app.middleware('http')
async def protect_operator(request: Request, call_next):
    password = os.getenv('SWITCHBOARD_OPERATOR_PASSWORD')
    protected = request.url.path == '/' or request.url.path.startswith('/api/')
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
    response = await call_next(request)
    if request.url.path.startswith(('/api/', '/sdk/')):
        response.headers['Cache-Control'] = 'no-store'
    return response


class Publish(BaseModel):
    rollout: int = Field(ge=0, le=100, strict=True)
    expected_revision: int = Field(ge=1, strict=True)
    testers: list[Annotated[str, StringConstraints(strip_whitespace=True, pattern=r'^[A-Za-z0-9_.-]{1,64}$')]] = Field(default_factory=list, max_length=20)


class Rollback(BaseModel):
    revision: int = Field(ge=1, strict=True)
    expected_revision: int = Field(ge=1, strict=True)


class Name(BaseModel):
    name: str = Field(pattern=r'^[a-z][a-z0-9-]{0,62}$')


class KeyLabel(BaseModel):
    label: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]


@app.get('/api/projects')
def projects():
    return repository.projects()


@app.post('/api/projects', status_code=201)
def create_project(body: Name):
    repository.create_project(body.name)
    return {'project': body.name}


@app.get('/api/projects/{project}/flags')
def flags(project: Slug):
    return repository.flags(project)


@app.post('/api/projects/{project}/flags', status_code=201)
def create_flag(project: Slug, body: Name):
    repository.create_flag(project, body.name)
    return {'project': project, 'key': body.name}


@app.get('/api/projects/{project}/sdk-keys')
def keys(project: Slug):
    return repository.sdk_keys(project)


@app.post('/api/projects/{project}/sdk-keys', status_code=201)
def create_key(project: Slug, body: KeyLabel):
    return repository.create_sdk_key(project, body.label)


@app.post('/api/projects/{project}/sdk-keys/{key_id}/revoke')
def revoke(project: Slug, key_id: Annotated[str, APIPath(pattern=r'^(demo|[a-f0-9]{32})$')]):
    repository.revoke_sdk_key(project, key_id)
    return {'revoked': True}


@app.get('/sdk/projects/{project}/environments/{environment}/flags/{key}')
def sdk_flag(project: Slug, environment: Environment, key: Slug,
             credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]):
    if credentials is not None and len(credentials.credentials) <= 128:
        try:
            return repository.sdk_snapshot(project, environment, key, credentials.credentials, demo_key=demo_enabled())
        except InvalidSDKKey:
            pass
    raise HTTPException(401, 'Invalid SDK key for this project', headers={'WWW-Authenticate': 'Bearer'})


@app.get(PREFIX)
def flag(project: Slug, environment: Environment, key: Slug):
    return repository.current(environment, project=project, key=key)


@app.get(PREFIX + '/history')
def history(project: Slug, environment: Environment, key: Slug):
    return repository.history(environment, project=project, key=key)


@app.get(PREFIX + '/evaluate')
def evaluate(project: Slug, environment: Environment, key: Slug, subject: str = Query(min_length=1, max_length=128)):
    current = repository.current(environment, project=project, key=key)
    return {'enabled': current.enabled(subject), 'bucket': bucket(environment, key, subject, project),
            'revision': current.revision}


@app.put(PREFIX)
def publish(project: Slug, environment: Environment, key: Slug, change: Publish):
    try:
        return repository.change(environment, change.rollout, change.expected_revision, 'local-operator',
                                 testers=change.testers, project=project, key=key)
    except RevisionConflict as error:
        raise HTTPException(409, 'Flag changed. Refresh and try again.') from error


@app.post(PREFIX + '/rollback')
def rollback(project: Slug, environment: Environment, key: Slug, change: Rollback):
    try:
        return repository.change(environment, None, change.expected_revision, 'local-operator',
                                 rollback_to=change.revision, project=project, key=key)
    except RevisionConflict as error:
        raise HTTPException(409, 'Flag changed. Refresh and try again.') from error
    except LookupError as error:
        raise HTTPException(404, str(error)) from error


app.add_middleware(TrustedHostMiddleware, allowed_hosts=[
    host.strip() for host in os.getenv('SWITCHBOARD_ALLOWED_HOSTS', 'localhost,127.0.0.1,control').split(',')
    if host.strip()
])
