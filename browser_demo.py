import base64
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from playwright.sync_api import expect, sync_playwright


def start(module, port, env):
    return subprocess.Popen([sys.executable, '-m', 'uvicorn', f'{module}:app', '--port', str(port)], env=env)


def wait_for(port):
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        try:
            with urlopen(f'http://127.0.0.1:{port}/openapi.json', timeout=1):
                return
        except URLError:
            time.sleep(0.2)
    raise RuntimeError(f'Server on {port} did not start')


def stop(process):
    if process.poll() is None:
        process.terminate()
        process.wait(timeout=10)


def slider(page, value):
    page.locator('#rollout').fill(str(value))
    page.get_by_role('button', name='Publish rollout').click()
    expect(page.locator('#published')).to_have_text(f'{value}% published')


def http(path, method='GET', payload=None, *, auth=None, expected=200):
    data = json.dumps(payload).encode() if payload is not None else None
    headers = {'Content-Type': 'application/json'}
    if auth is not None:
        headers['Authorization'] = auth
    request = Request('http://127.0.0.1:8100' + path, data=data, headers=headers, method=method)
    try:
        with urlopen(request, timeout=3) as response:
            assert response.status == expected, (path, response.status, expected)
            return json.load(response), response.headers
    except HTTPError as error:
        with error:
            assert error.code == expected, (path, error.code, expected)
            return json.load(error), error.headers


def verify_operator_mode(env):
    password = 'ci-only-demo-password'
    server = start('app', 8100, {**env, 'SWITCHBOARD_OPERATOR_PASSWORD': password, 'SWITCHBOARD_REQUIRE_AUTH': '1'})
    try:
        wait_for(8100)
        token = base64.b64encode(f'operator:{password}'.encode()).decode()
        operator = f'Basic {token}'
        prefix = '/api/projects'
        a = '/projects/catalog/environments/production/flags/search-v2'
        b = '/projects/bookstore/environments/production/flags/search-v2'
        http('/api' + a, 'PUT', {'rollout': 85, 'expected_revision': 1}, expected=401)
        http('/api' + a, 'PUT', {'rollout': 85, 'expected_revision': 1}, auth=operator)
        key, headers = http(prefix + '/catalog/sdk-keys', 'POST', {'label': 'Catalog backend'}, auth=operator, expected=201)
        assert headers['Cache-Control'] == 'no-store'
        credential = 'Bearer ' + key['token']
        listed, _ = http(prefix + '/catalog/sdk-keys', auth=operator)
        assert [row['id'] for row in listed] == [key['id']]
        assert all('token' not in row and 'digest' not in row for row in listed)
        snapshot, _ = http('/sdk' + a, auth=credential)
        assert snapshot['rollout'] == 85 and snapshot['project'] == 'catalog'
        http('/sdk' + b, auth=credential, expected=401)
        http('/sdk' + b, auth='Bearer switchboard-local-demo-bookstore', expected=401)
        http('/sdk' + a, auth=operator, expected=401)
        http('/api' + a, auth=credential, expected=401)
        http(prefix + f'/bookstore/sdk-keys/{key["id"]}/revoke', 'POST', {}, auth=operator, expected=404)
        http('/sdk' + a, auth=credential)
        second, _ = http(prefix + '/catalog/sdk-keys', 'POST', {'label': 'New key'}, auth=operator, expected=201)
        http(prefix + f'/catalog/sdk-keys/{key["id"]}/revoke', 'POST', {}, auth=operator)
        http('/sdk' + a, auth=credential, expected=401)
        http('/sdk' + a, auth='Bearer ' + second['token'])
    finally:
        stop(server)


def main():
    artifacts = Path('demo-artifacts')
    artifacts.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory() as directory, sync_playwright() as playwright:
        env = {**os.environ, 'SWITCHBOARD_DB': str(Path(directory) / 'demo.sqlite3'), 'SWITCHBOARD_LOCAL_DEMO': '1',
               'SWITCHBOARD_REQUIRE_AUTH': '0', 'SWITCHBOARD_OPERATOR_PASSWORD': '',
               'SWITCHBOARD_ALLOWED_HOSTS': '127.0.0.1'}
        api = start('app', 8100, env)
        shop = start('shop', 8101, env)
        try:
            wait_for(8100)
            wait_for(8101)
            http('/api/projects', 'POST', {'name': 'catalog'}, expected=201)
            http('/api/projects/catalog/flags', 'POST', {'name': 'search-v2'}, expected=201)
            http('/api/projects/catalog/flags', 'POST', {'name': 'new-checkout'}, expected=201)
            browser = playwright.chromium.launch()
            context = browser.new_context(viewport={'width': 1200, 'height': 820}, record_video_dir=artifacts)
            panel = context.new_page()
            panel.goto('http://127.0.0.1:8100/')
            expect(panel.locator('#result')).to_contain_text('Classic search')
            panel.get_by_label('Project').select_option('catalog')
            expect(panel.get_by_label('Flag')).to_be_enabled()
            panel.get_by_label('Flag').select_option('new-checkout')
            expect(panel.get_by_role('heading', name='new-checkout')).to_be_visible()
            panel.get_by_label('Project').select_option('bookstore')
            expect(panel.locator('#result')).to_contain_text('Classic search')
            panel.get_by_label('Environment').select_option('staging')
            expect(panel.get_by_label('Environment')).to_be_enabled()
            panel.get_by_label('Test customer IDs').fill('customer-42')
            panel.get_by_role('button', name='Publish rollout').click()
            expect(panel.locator('#result')).to_contain_text('Search v2')
            expect(panel.locator('#published')).to_have_text('0% published')
            panel.get_by_label('Environment').select_option('production')
            expect(panel.locator('#result')).to_contain_text('Classic search')
            slider(panel, 25)
            expect(panel.locator('#result')).to_contain_text('Classic search')
            slider(panel, 100)
            expect(panel.locator('#result')).to_contain_text('Search v2')
            panel.screenshot(path=artifacts / 'rollout.png')
            with panel.expect_popup() as popup:
                panel.get_by_role('link', name='Open demo bookstore').click()
            store = popup.value
            expect(store.locator('#books')).to_contain_text('A Pocket Guide to Astronomy')
            panel.get_by_role('button', name='Restore previous revision').click()
            expect(panel.locator('#published')).to_have_text('25% published')
            expect(panel.locator('#history')).to_contain_text('rollback to r2')
            for _ in range(8):
                store.get_by_role('button', name='Search', exact=True).click()
                try:
                    expect(store.locator('#mode')).to_contain_text('Classic search', timeout=500)
                    break
                except AssertionError:
                    continue
            expect(store.locator('#books')).to_have_text('No books found.')
            slider(panel, 100)
            for _ in range(8):
                store.get_by_role('button', name='Search', exact=True).click()
                try:
                    expect(store.locator('#mode')).to_contain_text('Search v2', timeout=500)
                    break
                except AssertionError:
                    continue
            expect(store.locator('#books')).to_contain_text('A Pocket Guide to Astronomy')
            stop(api)
            time.sleep(2.1)
            store.get_by_role('button', name='Search', exact=True).click()
            expect(store.locator('#mode')).to_contain_text('stale-cache')
            expect(store.locator('#books')).to_contain_text('A Pocket Guide to Astronomy')
            store.screenshot(path=artifacts / 'outage-cache.png')
            panel_video, shop_video = panel.video, store.video
            context.close()
            for video, name in [(panel_video, 'rollout.webm'), (shop_video, 'outage-cache.webm')]:
                video.save_as(artifacts / name)
                Path(video.path()).unlink()
            browser.close()
            verify_operator_mode(env)
        finally:
            stop(api)
            stop(shop)


if __name__ == '__main__':
    main()
