"""Collect recent Timberborn Workshop sources for the translation job."""

import json
import os
from pathlib import Path
import re
import math
from tempfile import TemporaryFile
import time
from zipfile import ZipFile

from bs4 import BeautifulSoup
import requests
from urllib3.util import Timeout

from convert_toml_to_csv import get_protected_fields, load_config
from util.workshop_sources import update_source

APP = 1062090
WORKSHOP = 'https://steamcommunity.com/workshop/browse/'
DETAILS = 'https://api.steampowered.com/ISteamRemoteStorage/GetPublishedFileDetails/v1/'
DOWNLOAD = 'https://api.leisiyu.dev/platform/steam/workshop'
STATE = Path('.github/data/workshop_state.json')
DOWNLOAD_TIMEOUT = 30 * 60
INTAKE_TIMEOUT = 3 * 60 * 60


def details(session, ids):
    form = {f'publishedfileids[{i}]': value for i, value in enumerate(ids)}
    form['itemcount'] = len(ids)
    response = session.post(DETAILS, data=form, timeout=30)
    response.raise_for_status()
    items = response.json()['response']['publishedfiledetails']
    if {str(item['publishedfileid']) for item in items} != set(ids):
        raise ValueError('Incomplete Workshop metadata')
    return {
        str(item['publishedfileid']): item for item in items
        if item.get('result') == 1 and item.get('consumer_app_id') == APP
        and any(tag['tag'] == 'Mod' for tag in item.get('tags', []))
    }


def listing(session, through, sort):
    recent = {}
    page = 1
    seen = set()
    while True:
        response = session.get(WORKSHOP, params={
            'appid': APP, 'browsesort': sort, 'requiredtags[]': 'Mod',
            'l': 'english', 'p': page,
        }, timeout=30)
        response.raise_for_status()
        soup = BeautifulSoup(response.content, 'html.parser')
        ids = list(dict.fromkeys(
            match[1] for link in soup.find_all('a', href=True)
            if (match := re.search(r'/filedetails/\?id=([0-9]+)(?:&|$)', link['href']))
        ))
        if not ids or not set(ids) - seen:
            raise ValueError(f'No new Workshop listings on page {page}')
        seen.update(ids)
        mods = details(session, ids)
        if not mods:
            raise ValueError(f'No Timberborn mods on page {page}')
        for mod_id, item in mods.items():
            if item['time_updated'] > through:
                recent[mod_id] = item
        field = 'time_created' if sort == 'mostrecent' else 'time_updated'
        if min(item[field] for item in mods.values()) <= through:
            return recent
        page += 1


def discover(session, through):
    recent = listing(session, through, 'lastupdated')
    recent.update(listing(session, through, 'mostrecent'))
    return recent


def import_mod(session, token, item, data_dir, protected):
    mod_id = str(item['publishedfileid'])
    headers = {'Authorization': f'Bearer {token}'}
    deadline = time.monotonic() + DOWNLOAD_TIMEOUT

    def timeout():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError('Workshop download timed out')
        return Timeout(total=remaining, connect=min(10, remaining), read=min(120, remaining))

    def job(form, http_status, code, expected_id=None):
        with session.post(DOWNLOAD, data=form, headers=headers, allow_redirects=False,
                          timeout=timeout()) as response:
            response.raise_for_status()
            if response.status_code != http_status:
                raise ValueError('Unexpected Workshop job response')
            payload = response.json()
        timeout()
        if not isinstance(payload, dict) or payload.get('code') != code or not isinstance(payload.get('data'), dict):
            raise ValueError('Invalid Workshop job response')
        data = payload['data']
        job_id = data.get('job_id')
        progress = data.get('progress_percent')
        if (not isinstance(job_id, str) or not job_id or (expected_id is not None and job_id != expected_id)
                or data.get('status') not in ('queued', 'running', 'packaging', 'completed', 'failed')
                or 'progress_percent' not in data
                or (progress is not None and (type(progress) not in (int, float)
                                               or not math.isfinite(progress) or not 0 <= progress <= 100))):
            raise ValueError('Invalid Workshop job data')
        return payload, data

    payload, current = job({'action': 'download', 'publishedfileid': mod_id}, 202, 202)
    if payload.get('action') != 'download' or str(payload.get('publishedfileid')) != mod_id:
        raise ValueError('Unexpected Workshop download identity')
    job_id = current['job_id']
    delay = 3
    while current['status'] not in ('completed', 'failed'):
        remaining = deadline - time.monotonic()
        if remaining <= delay:
            raise TimeoutError('Workshop download timed out')
        time.sleep(delay)
        _, current = job({'action': 'download_status', 'job_id': job_id}, 200, 200, job_id)
        delay = 5
    if current['status'] == 'failed':
        error = current.get('error') or {}
        print(f"Workshop {mod_id} download failed: {error.get('code')} {error.get('message')}")
        raise ValueError('Workshop download job failed')

    with session.post(DOWNLOAD, data={'action': 'download_result', 'job_id': job_id},
                      headers=headers, stream=True, allow_redirects=False, timeout=timeout()) as response:
        response.raise_for_status()
        if response.status_code != 200 or 'application/zip' not in response.headers.get('Content-Type', ''):
            raise ValueError('Expected a Workshop ZIP')
        with TemporaryFile() as package:
            for chunk in response.iter_content(1024 * 1024):
                timeout()
                package.write(chunk)
            timeout()
            with ZipFile(package) as archive:
                return update_source(archive, data_dir / f'{mod_id}.toml', item['title'], protected)


def sync(session, token, state, own_id, data_dir, protected):
    recent = discover(session, state['through'])
    through = max((item['time_updated'] for item in recent.values()), default=state['through'])
    newest = sorted(recent, key=lambda key: recent[key]['time_updated'], reverse=True)
    queue = list(dict.fromkeys([*newest, *state['pending']]))
    if own_id in queue:
        queue.remove(own_id)
    pending = []
    missing = [mod_id for mod_id in queue if mod_id not in recent]
    if missing:
        recent.update(details(session, missing))

    failed = []
    changed = 0
    deadline = time.monotonic() + INTAKE_TIMEOUT
    for i, mod_id in enumerate(queue):
        # A stalled download service must leave the job time to translate and save the queue.
        if time.monotonic() >= deadline:
            pending.extend(queue[i:])
            break
        if mod_id not in recent:
            print(f'Workshop {mod_id} is no longer available as a Timberborn mod')
            continue
        try:
            result = import_mod(session, token, recent[mod_id], data_dir, protected)
        except Exception as error:
            status = getattr(getattr(error, 'response', None), 'status_code', None)
            print(f'::warning::Workshop {mod_id} deferred ({type(error).__name__}, HTTP {status})')
            failed.append(mod_id)
            if status in (401, 403, 429):
                pending.extend(queue[i + 1:])
                break
        else:
            print(f'Workshop {mod_id}: {result}')
            changed += result == 'changed'

    pending.extend(failed)
    print(f'Workshop intake: {changed} changed, {len(failed)} failed, {len(pending)} pending')
    return {'through': through, 'pending': pending}, bool(failed) and len(pending) == len(queue)


def main():
    token = os.environ['STEAM_TOKEN']
    if not token:
        raise SystemExit('Steam access is not configured')
    own_id = str(json.loads(STATE.with_name('workshop_data.json').read_text('utf-8-sig'))['ItemId'])
    state = json.loads(STATE.read_text('utf-8'))
    protected = get_protected_fields(load_config())
    with requests.Session() as session:
        updated, failed = sync(session, token, state, own_id, Path('data'), protected)
    if updated != state:
        STATE.write_text(json.dumps(updated, indent=2) + '\n', encoding='utf-8')
    if failed:
        raise SystemExit('Workshop downloads did not succeed. The queue is retained.')


if __name__ == '__main__':
    main()
