"""Collect recent Timberborn Workshop sources for the translation job."""

import json
import os
from pathlib import Path
import re
from tempfile import TemporaryFile
from zipfile import ZipFile

from bs4 import BeautifulSoup
import requests

from convert_toml_to_csv import get_protected_fields, load_config
from util.workshop_sources import update_source

APP = 1062090
WORKSHOP = 'https://steamcommunity.com/workshop/browse/'
DETAILS = 'https://api.steampowered.com/ISteamRemoteStorage/GetPublishedFileDetails/v1/'
DOWNLOAD = 'https://api.leisiyu.dev/platform/steam/workshop'
STATE = Path('.github/data/workshop_state.json')
BATCH_SIZE = 20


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
    with session.post(DOWNLOAD, data={'action': 'download', 'publishedfileid': mod_id},
                      headers={'Authorization': f'Bearer {token}'}, stream=True,
                      allow_redirects=False, timeout=(10, 120)) as response:
        response.raise_for_status()
        if response.status_code != 200 or 'application/zip' not in response.headers.get('Content-Type', ''):
            raise ValueError('Expected a Workshop ZIP')
        with TemporaryFile() as package:
            for chunk in response.iter_content(1024 * 1024):
                package.write(chunk)
            with ZipFile(package) as archive:
                return update_source(archive, data_dir / f'{mod_id}.toml', item['title'], protected)


def sync(session, token, state, own_id, data_dir, protected):
    recent = discover(session, state['through'])
    through = max((item['time_updated'] for item in recent.values()), default=state['through'])
    newest = sorted(recent, key=lambda key: recent[key]['time_updated'], reverse=True)
    queue = list(dict.fromkeys([*newest, *state['pending']]))
    if own_id in queue:
        queue.remove(own_id)
    batch = queue[:BATCH_SIZE]
    pending = queue[BATCH_SIZE:]
    missing = [mod_id for mod_id in batch if mod_id not in recent]
    if missing:
        recent.update(details(session, missing))

    failed = []
    changed = 0
    for i, mod_id in enumerate(batch):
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
                pending.extend(batch[i + 1:])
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
