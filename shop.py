"""A separately running bookstore that consumes Switchboard through its SDK."""
import os
from pathlib import Path

from fastapi import FastAPI, Query
from fastapi.responses import FileResponse

from flags import DEFAULT_PROJECT, DEMO_KEY, Environment
from sdk import Client

app = FastAPI(title='Papertrail Books')
client = Client(os.getenv('SWITCHBOARD_URL', 'http://127.0.0.1:8100'), project=DEFAULT_PROJECT,
                sdk_key=os.getenv('SWITCHBOARD_SHOP_SDK_KEY') or DEMO_KEY)

BOOKS = (
    ('The City Atlas', 'travel geography maps'),
    ('Orchards at Dusk', 'food gardening plants'),
    ('A Pocket Guide to Astronomy', 'science space stars'),
    ('Night Trains', 'travel rail history'),
    ('The Little Fermentation Book', 'food cooking recipes'),
)


@app.get('/', include_in_schema=False)
def storefront():
    return FileResponse(Path(__file__).with_name('shop.html'))


@app.get('/api/search')
def search(environment: Environment = 'production', subject: str = Query('customer-42', min_length=1, max_length=128),
           q: str = Query('space', max_length=80)):
    decision = client.evaluate(environment, subject)
    query = q.casefold().strip()
    if decision.enabled:
        books = [title for title, tags in BOOKS
                 if all(word in f'{title} {tags}'.casefold() for word in query.split())]
    else:
        books = [title for title, _ in BOOKS if query in title.casefold()]
    return {'variant': 'Search v2' if decision.enabled else 'Classic search', 'source': decision.source,
            'revision': decision.revision, 'books': books}
