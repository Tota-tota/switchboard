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


def verify_operator_mode(env):
    password = 'ci-only-demo-password'
    server = start('app', 8100, {**env, 'SWITCHBOARD_OPERATOR_PASSWORD': password, 'SWITCHBOARD_REQUIRE_AUTH': '1'})
    flag_url = 'http://127.0.0.1:8100/api/production/flag'
    try:
        wait_for(8100)
        with urlopen(flag_url, timeout=3) as response:
            snapshot = json.load(response)
        data = json.dumps({'rollout': 0, 'expected_revision': snapshot['revision']}).encode()
        headers = {'Content-Type': 'application/json'}
        try:
            with urlopen(Request(flag_url, data=data, headers=headers, method='PUT'), timeout=3):
                raise AssertionError('Unauthenticated publish succeeded')
        except HTTPError as error:
            with error:
                assert error.code == 401
        token = base64.b64encode(f'operator:{password}'.encode()).decode()
        headers['Authorization'] = f'Basic {token}'
        with urlopen(Request(flag_url, data=data, headers=headers, method='PUT'), timeout=3) as response:
            assert json.load(response)['rollout'] == 0
    finally:
        stop(server)


def main():
    artifacts = Path('demo-artifacts')
    artifacts.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory() as directory, sync_playwright() as playwright:
        env = {**os.environ, 'SWITCHBOARD_DB': str(Path(directory) / 'demo.sqlite3')}
        api = start('app', 8100, env)
        shop = start('shop', 8101, env)
        try:
            wait_for(8100)
            wait_for(8101)
            browser = playwright.chromium.launch()
            context = browser.new_context(viewport={'width': 1200, 'height': 820}, record_video_dir=artifacts)
            panel = context.new_page()
            panel.goto('http://127.0.0.1:8100/')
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
