"""Native Plex catalogue routes for Kodi skins.

Plex JSON becomes PKC metadata before PKC resolves native library identities.
Kodi imports remain local so catalogue transforms can run without Kodi.
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
import json
import re
from urllib.parse import parse_qsl, urlencode, urlsplit
from uuid import uuid4
import xml.etree.ElementTree as ET

PREFIX = 'plugin://plugin.video.plexkodiconnect/starlight/'
DISCOVER = 'https://discover.provider.plex.tv'
METADATA = 'https://metadata.provider.plex.tv'
HOSTS = ('discover.provider.plex.tv', 'metadata.provider.plex.tv')
ROUTES = {'discover', 'genres', 'search', 'people', 'person', 'credits',
          'images', 'item', 'cast', 'watchlist', 'trailers', 'trailer', 'artwork',
          'crew', 'focus', 'similar', 'collection', 'calendar', 'episodes', 'details', 'personcard'}
HUBS = {'trending': 'top_watchlisted', 'popular': 'trending-plex',
        'upcoming': 'coming-soon', 'movies': 'top_watchlisted',
        'tvshows': 'top_watchlisted', 'top_rated': 'top_watchlisted'}
KEY = re.compile(r'[A-Za-z0-9_-]{1,128}')
PERSON_KEY = re.compile(r'[0-9a-f]{24}')
SLUG = re.compile(r'[a-z0-9][a-z0-9-]{0,80}')
# Plex items per metadata request and parallel requests in hydrate()
HYDRATE_BATCH_SIZE = 20
HYDRATE_WORKERS = 4
# discover_cache kinds of the cached Plex JSON answers
HUB_CACHE = 'starlight_hub'
DETAIL_CACHE = 'starlight_detail'


def route(endpoint, **params):
    return PREFIX + endpoint + ('?' + urlencode(params) if params else '')


def parse_route(path, params):
    parsed = urlsplit(path)
    name = parsed.path[len('/starlight/'):]
    if (parsed.scheme != 'plugin' or parsed.netloc != 'plugin.video.plexkodiconnect'
            or parsed.path != '/starlight/' + name or name not in ROUTES):
        raise ValueError('Unknown Starlight route')
    params = dict(params)
    if name == 'focus':
        if params.get('slot') not in ('ListItem', 'Player') or not re.fullmatch('[a-f0-9]{32}', params.get('request', '')):
            raise ValueError('Invalid focus request')
    if name == 'calendar' and params.get('day') not in {str(n) for n in range(-1, 7)}:
        raise ValueError('Invalid calendar day')
    if name in ('item', 'watchlist', 'trailers', 'trailer', 'artwork',
                'crew', 'collection', 'episodes', 'details'):
        if not KEY.fullmatch(params.get('rating_key', '')):
            raise ValueError('Invalid Plex rating key')
    if name == 'watchlist' and params.get('action') not in ('add', 'remove'):
        raise ValueError('Invalid Watchlist action')
    if name == 'watchlist' and params.get('type', 'movie') not in ('movie', 'show'):
        raise ValueError('Invalid Watchlist media type')
    if name in ('person', 'credits', 'images', 'personcard'):
        key = params.get('person_key', '')
        if (key and not PERSON_KEY.fullmatch(key)) or (not key and (name != 'person' or not params.get('name', '').strip())):
            raise ValueError('Invalid Plex person key')
    if name == 'discover':
        if params.get('hub', 'trending') not in HUBS:
            raise ValueError('Unknown Discover hub')
        if params.get('genre') and not SLUG.fullmatch(params['genre']):
            raise ValueError('Invalid genre')
    if name in ('cast', 'similar'):
        if params.get('rating_key') and not KEY.fullmatch(params['rating_key']):
            raise ValueError('Invalid title key')
        if not params.get('rating_key'):
            if (not params.get('dbid', '').isdigit()
                    or int(params['dbid']) < 1
                    or params.get('type') not in ('movie', 'tvshow', 'episode')):
                raise ValueError('Invalid title identity')
    params['query'] = params.get('query', '').strip()[:200]
    return name, params


def safe_image(value):
    if not isinstance(value, str):
        return ''
    try:
        parsed = urlsplit(value)
        if (parsed.scheme != 'https' or not parsed.hostname or parsed.username
                or parsed.password or any(c in value for c in ('|', '"', '\r', '\n')) or parsed.fragment):
            return ''
        if any(k.lower() in ('x-plex-token', 'token', 'auth_token', 'apikey', 'api_key')
               for k, _ in parse_qsl(parsed.query)):
            return ''
    except ValueError:
        return ''
    return value


def artwork(record):
    art = {}
    for key, field in (('poster', 'thumb'), ('thumb', 'thumb'), ('fanart', 'art'),
                       ('landscape', 'art'), ('clearlogo', 'clearLogo')):
        value = safe_image(record.get(field))
        if value:
            art[key] = value
    mapping = {'background': 'fanart', 'coverArt': 'landscape',
               'coverPoster': 'poster', 'clearLogo': 'clearlogo', 'snapshot': 'thumb'}
    for image in record.get('Image', []):
        value = safe_image(image.get('url'))
        key = mapping.get(image.get('type'))
        if key and value:
            art[key] = value
    return art


def _element(name, record):
    element = ET.Element(name)
    for key, value in record.items():
        if key.startswith('_') or value is None:
            continue
        if isinstance(value, list):
            for child in value:
                if isinstance(child, dict):
                    element.append(_element(key, child))
        elif isinstance(value, dict):
            element.append(_element(key, value))
        else:
            element.set(key, str(int(value)) if isinstance(value, bool) else str(value))
    return element


def metadata(records):
    result = []
    seen = set()
    for record in records:
        key = str(record.get('ratingKey', ''))
        kind = record.get('type')
        if kind not in ('movie', 'show') or not KEY.fullmatch(key) or key in seen:
            continue
        seen.add(key)
        record = dict(record)
        record.setdefault('guid', 'plex://%s/%s' % (kind, key))
        result.append(_element('Video' if kind == 'movie' else 'Directory', record))
    return result


def search_records(container):
    titles, people = [], []
    for group in container.get('SearchResults', []):
        for result in group.get('SearchResult', []):
            record = result.get('Metadata') or result.get('Directory') or {}
            if record.get('type') in ('movie', 'show'):
                titles.append(record)
            elif record.get('type') == 'person':
                people.append(record)
    return titles, people


def credits(container, category=''):
    records = {}
    for group in container.get('CreditGroup', []):
        acting = group.get('type') in ('actor', 'appeared')
        if category and acting == (category == 'crew'):
            continue
        for credit in group.get('Credit', []):
            record = dict(credit.get('Metadata') or {})
            key = record.get('ratingKey')
            if not key or record.get('type') not in ('movie', 'show'):
                continue
            if category in ('movie', 'show') and category != record['type']:
                continue
            role = credit.get('role') or group.get('title') or group.get('type', '')
            if key in records:
                roles = records[key]['_role'].split(' / ')
                if role not in roles:
                    records[key]['_role'] += ' / ' + role
            else:
                record['_role'] = role
                record.setdefault('guid', 'plex://%s/%s' % (record['type'], key))
                records[key] = record
    return sorted(records.values(), key=lambda r: (
        -int(r.get('year') or 0), r.get('title', '').casefold(), r['ratingKey']))


def hydrate(records, options=''):
    """
    Fetch external identities in batches; Discover ignores includeGuids.
    options: more query parameters of the metadata request
    """
    wanted = [r['ratingKey'] for r in records if r.get('type') in ('movie', 'show')
              and KEY.fullmatch(str(r.get('ratingKey', ''))) and not r.get('Guid')]
    urls = [METADATA + '/library/metadata/' + ','.join(wanted[start:start + HYDRATE_BATCH_SIZE])
            + '?includeGuids=1&X-Plex-Container-Size=%s' % HYDRATE_BATCH_SIZE + options
            for start in range(0, len(wanted), HYDRATE_BATCH_SIZE)]
    if len(urls) > 1:
        with ThreadPoolExecutor(max_workers=HYDRATE_WORKERS) as executor:
            containers = list(executor.map(_fetch, urls))
    else:
        containers = [_fetch(url) for url in urls]
    details = {}
    for container in containers:
        for record in container.get('Metadata', []):
            details[record.get('ratingKey')] = record
    return [dict(record, **{k: v for k, v in details.get(record.get('ratingKey'), {}).items()
                            if k != 'userState' or k not in record}) for record in records]


def person_properties(person):
    key = person.get('ratingKey') or person.get('metadataId', '')
    if not PERSON_KEY.fullmatch(key):
        return {}
    parts = [person.get('knownFor') or next((c.get('title', '') for c in person.get('CreditType', [])), '')]
    born = person.get('bornAt', '')
    if born:
        try:
            birth = date.fromisoformat(born)
            end = date.fromisoformat(person['diedAt']) if person.get('diedAt') else date.today()
            age = end.year - birth.year - ((end.month, end.day) < (birth.month, birth.day))
            parts.append('%s (%d)' % (born, age))
        except (TypeError, ValueError):
            parts.append(born)
    parts.append(person.get('birthPlace', ''))
    return {'Name': person.get('title', ''), 'Thumb': safe_image(person.get('thumb')),
            'Meta': ' · '.join(str(p) for p in parts if p),
            'Biography': re.sub(r'<[^>]*>', '', person.get('summary', '')),
            'ProviderKey': key, 'CreditsPath': route('credits', person_key=key),
            'ImagesPath': route('images', person_key=key)}


def publish_person(window, request, fields):
    for key, value in fields.items():
        if window.getProperty('Starlight.Person.Request') != request:
            return False
        window.setProperty('Starlight.Person.' + key, value)
    return True


def person_images(container, person):
    images = container.get('Image', []) or person.get('Image', [])
    result, seen = [], set()
    for image in images:
        url = safe_image(image.get('url'))
        if url and url not in seen:
            seen.add(url)
            result.append(dict(image, url=url))
    return result


def smarttube_trailer(title, year):
    return 'plugin://plugin.video.smarttube/trailer?' + urlencode({'title': title, 'year': year or ''})


def play_url(url):
    import sys
    import xbmc
    import xbmcgui
    import xbmcplugin
    if int(sys.argv[1]) >= 0:
        xbmcplugin.setResolvedUrl(int(sys.argv[1]), True, xbmcgui.ListItem(path=url))
    else:
        xbmc.Player().play(url)


def watchlist_request(key, action, kind='movie'):
    if not KEY.fullmatch(key) or action not in ('add', 'remove') or kind not in ('movie', 'show'):
        raise ValueError('Invalid Watchlist request')
    return {'rating_key': key, 'plex_type': kind}


def _fetch(url, cache_kind=None):
    """
    Returns the MediaContainer of the Plex JSON answer for url. cache_kind:
    discover_cache kind to reuse a fresh answer for the same Plex account
    """
    from . import clientinfo, discover_cache, entrypoint, plex_discover, utils
    from .downloadutils import DownloadUtils
    account = discover_cache.active_account_hash()
    if not account or not utils.window('plex_token') or utils.window('plex_restricteduser') == 'true':
        raise entrypoint.ListingException()
    if cache_kind:
        payload = discover_cache.read_json(url, cache_kind)
        if payload is not None:
            return payload
    headers = clientinfo.getXArgsDeviceInfo(
        {'X-Plex-Token': utils.window('plex_token'), 'Accept': 'application/json'}, include_token=False)
    response = DownloadUtils().downloadUrl(url, authenticate=False, headerOptions=headers,
                                          return_response=True, allow_redirects=False,
                                          timeout=entrypoint.DISCOVER_HTTP_TIMEOUT)
    if response is not None and response.status_code in entrypoint.DISCOVER_REDIRECT_STATUS_CODES:
        redirects = plex_discover.provider_redirect_urls(response.headers.get('Location'), HOSTS)
        if redirects:
            response = DownloadUtils().downloadUrl(redirects[0], authenticate=False, headerOptions=headers,
                                                  return_response=True, allow_redirects=False,
                                                  timeout=entrypoint.DISCOVER_HTTP_TIMEOUT)
    if (response is None or response.status_code != 200
            or not discover_cache.account_matches(account)):
        raise entrypoint.ListingException()
    try:
        payload = response.json().get('MediaContainer')
    except (ValueError, AttributeError):
        raise entrypoint.ListingException()
    if not isinstance(payload, dict):
        raise entrypoint.ListingException()
    if cache_kind:
        discover_cache.put_json(url, payload, cache_kind, account)
    return payload


def _pages(url, cache_kind=None):
    """
    Returns all Metadata records of the paged answer for url. cache_kind:
    discover_cache kind to reuse the complete list as one record, so pages of
    different ages never mix
    """
    from . import discover_cache, entrypoint
    account = discover_cache.active_account_hash()
    if cache_kind:
        cached = discover_cache.read_json(url, cache_kind)
        if cached is not None:
            return cached['Metadata']
    records, start = [], 0
    while True:
        page = _fetch(url + ('&' if '?' in url else '?') + urlencode({
            'X-Plex-Container-Start': start, 'X-Plex-Container-Size': 100}))
        if not discover_cache.account_matches(account):
            raise entrypoint.ListingException()
        batch = page.get('Metadata', [])
        records.extend(batch)
        start += len(batch)
        total = int(page.get('totalSize', start))
        if start >= total:
            break
        if not batch:
            from .entrypoint import ListingException
            raise ListingException()
    if cache_kind:
        discover_cache.put_json(url, {'Metadata': records}, cache_kind, account)
    return records


def build_cards(records, source, online=False, account_hash=None, native=False):
    from . import discover_cache, entrypoint, watchlist
    options = {'native': 1} if native else {}
    by_key = {str(r.get('ratingKey')): r for r in records}
    cards = []
    listing = discover_cache.listing_hints(account_hash)
    for _, item, folder in entrypoint._discover_cards(metadata(records), source, account_hash=account_hash):
        props = item.setdefault('extraproperties', {})
        key = props['ratingKey']
        record = by_key[key]
        if '_role' in record:
            item['label2'] = record['_role']
        local = bool(item.get('movieid') or item.get('tvshowid') or props.get('DBID'))
        if online and local:
            continue
        hint = discover_cache.watchlist_hint(
            key, watchlist.provider_state_hint(record.get('userState')), listing)
        if hint:
            props['PlexWatchlistHint'] = hint
        item.setdefault('art', {}).update(artwork(record))
        props.update({'Starlight.Source': 'More from Plex' if online else 'Plex',
                      'Starlight.ProviderKey': key, 'Starlight.InLibrary': str(local).lower(),
                      'Starlight.InfoPath': route('item', rating_key=key, **options),
                      'Starlight.CastPath': route('cast', rating_key=key),
                      'Starlight.TrailersPath': route('trailers', rating_key=key, **options),
                      'Starlight.WatchlistAdd': route('watchlist', rating_key=key, action='add', type=record['type']),
                      'Starlight.WatchlistRemove': route('watchlist', rating_key=key, action='remove', type=record['type']),
                      'Starlight.RoleYear': ' · '.join(str(v) for v in (record.get('_role'), record.get('year')) if v)})
        present = props.get('PlexWatchlistHint') == 'present'
        props['Starlight.PrimaryLabel'] = ('Play' if local else 'Remove from watchlist' if present else 'Add to watchlist')
        props['Starlight.PrimaryAction'] = item['file'] if local else props['Starlight.WatchlistRemove' if present else 'Starlight.WatchlistAdd']
        props['Starlight.BoardRank'] = str(len(cards) + 1)
        if not local:
            item['file'] = props['Starlight.InfoPath']
            item['isFolder'] = False
            item['IsPlayable'] = 'false'
        item['trailer'] = route('trailer', rating_key=key, **options)
        cards.append((item['file'], item, folder if local else False))
    return cards


def _emit(cards, content='movies'):
    import sys
    import xbmcplugin
    from . import widgets
    output = [widgets.create_listitem(widgets.prepare_listitem(card)) for _, card, _ in cards]
    output = [card for card in output if card is not None]
    xbmcplugin.setContent(int(sys.argv[1]), content)
    xbmcplugin.addSortMethod(int(sys.argv[1]), xbmcplugin.SORT_METHOD_UNSORTED)
    xbmcplugin.addDirectoryItems(int(sys.argv[1]), output, len(output))


def _person_cards(people, native=False):
    import sys
    import xbmcgui
    import xbmcplugin
    cards = []
    for person in people:
        key = person.get('metadataId') or person.get('ratingKey') or person.get('key', '').rsplit('/', 1)[-1]
        name = person.get('title') or person.get('tag', '')
        url = route('person', person_key=key, name=name) if PERSON_KEY.fullmatch(str(key)) else route('person', name=name)
        if native and PERSON_KEY.fullmatch(str(key)):
            url = route('person', person_key=key, dialog=1)
        card = xbmcgui.ListItem(name, path=url, offscreen=True)
        card.setArt({'thumb': safe_image(person.get('thumb'))})
        card.getVideoInfoTag().setTitle(name)
        card.setProperty('Starlight.PersonKey', str(key) if PERSON_KEY.fullmatch(str(key)) else '')
        if PERSON_KEY.fullmatch(str(key)):
            card.setProperty('PlexKey', str(key))
            if person.get('summary'):
                card.getVideoInfoTag().setPlot(person_properties(person).get('Biography', ''))
        card.setProperty('Starlight.RoleYear', person.get('role', ''))
        card.setProperty('role', person.get('role', ''))
        card.setProperty('PlexType', 'person')
        card.setLabel2(person.get('role', ''))
        card.setProperty('Starlight.Source', 'Plex')
        card.setProperty('IsPlayable', 'false')
        cards.append((url, card, False))
    if native == 'dialog':
        if cards:
            xbmcgui.Dialog().info(cards[0][1])
        return
    xbmcplugin.setContent(int(sys.argv[1]), 'actors')
    xbmcplugin.addDirectoryItems(int(sys.argv[1]), cards, len(cards))


def _person(params):
    import xbmc
    import xbmcgui
    from . import discover_cache
    account = discover_cache.active_account_hash()
    if params.get('dialog') == '1' and params.get('person_key'):
        person = _person_record(params['person_key'])
        if person and discover_cache.account_matches(account):
            _person_cards([person], native='dialog')
        return
    window = xbmcgui.Window(11103)
    request = params.get('request')
    if request:
        if window.getProperty('Starlight.Person.Request') != request:
            return
    else:
        request = uuid4().hex
        window.setProperty('Starlight.Person.Request', request)
        publish_person(window, request, {'Name': params.get('name', ''), 'Thumb': '', 'Meta': '',
                                       'Tab': 'library', 'Hub': xbmcgui.Window(10000).getProperty('Starlight.Hub')})
    publish_person(window, request, dict.fromkeys(('Biography', 'ProviderKey', 'CreditsPath', 'ImagesPath'), ''))
    key = params.get('person_key')
    if not key:
        _, people = search_records(_fetch(DISCOVER + '/library/search?' + urlencode({
            'query': params['name'], 'searchTypes': 'people', 'searchProviders': 'discover', 'includeMetadata': 1})))
        matches = [p for p in people if p.get('title', '').casefold() == params['name'].strip().casefold()]
        if len(matches) != 1:
            if (not params.get('request')
                    and window.getProperty('Starlight.Person.Request') == request
                    and discover_cache.account_matches(account)):
                xbmc.executebuiltin('ActivateWindow(11103)')
            return
        key = matches[0].get('metadataId')
        if not PERSON_KEY.fullmatch(str(key)):
            return
    people = _fetch(DISCOVER + '/library/people/' + key, DETAIL_CACHE).get('Metadata', [])
    if people and discover_cache.account_matches(account):
        publish_person(window, request, person_properties(people[0]))
    if (not params.get('request')
            and window.getProperty('Starlight.Person.Request') == request
            and discover_cache.account_matches(account)):
        xbmc.executebuiltin('ActivateWindow(11103)')


def _image_cards(images):
    import sys
    import xbmcgui
    import xbmcplugin
    cards = []
    for image in images:
        url = image['url']
        card = xbmcgui.ListItem(image.get('alt') or image.get('type', 'Image'), path=url, offscreen=True)
        card.setArt({'thumb': url})
        card.getVideoInfoTag().setTitle(image.get('alt') or image.get('type', 'Image'))
        card.setProperty('Starlight.Source', 'Plex')
        cards.append((url, card, False))
    xbmcplugin.setContent(int(sys.argv[1]), 'images')
    xbmcplugin.addDirectoryItems(int(sys.argv[1]), cards, len(cards))


def similar_records(record):
    titles = []
    for similar in record.get('Similar', []):
        guid = similar.get('guid', '')
        match = re.fullmatch(r'plex://(movie|show)/([A-Za-z0-9_-]{1,128})', guid)
        if match:
            titles.append({'type': match[1], 'ratingKey': match[2], 'guid': guid})
    return titles


def _air_date(fields, value):
    try:
        day = date.fromisoformat(value)
    except (TypeError, ValueError):
        return
    delta = (day - date.today()).days
    prefix = 'Next_Aired' if delta > 0 else 'Last_Aired'
    fields[prefix] = value
    fields[prefix + '.Long'] = day.strftime('%A, %d %B %Y')
    fields[prefix + ('.Days_Until_Aired' if delta > 0 else '.Days_From_Aired')] = str(abs(delta))


def focus_fields(record):
    """Flatten one exact provider record for the skin service."""
    kind, key = record.get('type'), record.get('ratingKey', '')
    if not KEY.fullmatch(str(key)):
        return {}
    if kind == 'person':
        person = person_properties(record)
        if not person:
            return {}
        fields = {'Key': key, 'DBType': 'actor', 'Monitor.Type': 'person', 'Title': person['Name'], 'Poster': person['Thumb'],
                  'Biography': person['Biography'], 'Plot': person['Biography'],
                  'Birthday': record.get('bornAt'), 'Deathday': record.get('diedAt'),
                  'Country': record.get('birthPlace')}
        age = re.search(r'\((\d+)\)', person['Meta'])
        if age:
            fields['Age'] = age[1]
        return {name: value for name, value in fields.items() if value}
    if kind not in ('movie', 'show', 'season', 'episode'):
        return {}
    art = artwork(record)
    show = {'show': key, 'season': record.get('parentRatingKey'),
            'episode': record.get('grandparentRatingKey')}.get(kind)
    fields = {'Key': key, 'ShowKey': show, 'RootKey': show or key,
              'DBType': 'tvshow' if kind == 'show' else kind,
              'Monitor.Type': 'movie' if kind == 'movie' else 'tv',
              'Title': record.get('title'), 'Plot': record.get('summary'), 'Tagline': record.get('tagline'),
              'Premiered': record.get('originallyAvailableAt'), 'Status': record.get('status'),
              'Studio.1.Name': record.get('studio'),
              'TVShow.Fanart': safe_image(record.get('grandparentArt') or record.get('parentArt')),
              'TVShow.Landscape': safe_image(record.get('grandparentArt') or record.get('parentArt'))}
    fields.update({name.capitalize(): value for name, value in art.items()})
    if kind in ('episode', 'season'):
        fields['SeasonKey'] = key if kind == 'season' else record.get('parentRatingKey')
        fields['Monitor.Season'] = record.get('index' if kind == 'season' else 'parentIndex')
        if kind == 'episode':
            fields['Monitor.Episode'] = record.get('index')
    for field in ('ShowKey', 'RootKey', 'SeasonKey'):
        if not KEY.fullmatch(fields.get(field) or ''):
            fields.pop(field, None)
    if fields.get('RootKey'):
        fields['Trailer'] = route('trailer', rating_key=fields['RootKey'], native=1)
    for name in ('Genre', 'Country', 'Director', 'Writer', 'Creator', 'Producer', 'Role', 'Network', 'Studio'):
        group = 'Cast' if name == 'Role' else name
        entries = record.get(name, [])
        if entries and group in ('Genre', 'Country', 'Director', 'Writer', 'Creator'):
            fields[group] = ' / '.join(r['tag'] for r in entries if r.get('tag'))
        if group in ('Genre', 'Country'):
            continue
        limit = 1 if group in ('Network', 'Studio') else 9
        for index, entry in enumerate(entries[:limit], 1):
            prefix = '%s.%d.' % (group, index)
            fields[prefix + 'Name'] = entry.get('tag')
            if group in ('Network', 'Studio'):
                continue
            fields[prefix + 'Role'] = entry.get('role') or group
            if group == 'Cast':
                continue
            fields[prefix + 'Thumb'] = safe_image(entry.get('thumb'))
            fields[prefix + 'job'] = fields[prefix + 'Role']
            person = entry.get('key', '').rsplit('/', 1)[-1]
            if PERSON_KEY.fullmatch(person):
                fields[prefix + 'Key'] = person
    for collection in record.get('Collection', []):
        match = re.fullmatch(r'/library/collections/([A-Za-z0-9_-]{1,128})/children', collection.get('key', ''))
        if match:
            fields.update({'Set.Key': match[1], 'Set.Name': collection.get('tag')})
            break
    for rating in record.get('Rating', []):
        source = rating.get('image', '').partition(':')[0]
        try:
            value = float(rating.get('value'))
        except (TypeError, ValueError):
            continue
        if not 0 < value <= 10:
            continue
        if source == 'imdb':
            fields['IMDb_Rating'] = '%.1f' % value
        elif source == 'rottentomatoes':
            critic = rating.get('type') == 'critic'
            fields['RottenTomatoes_' + ('Rating' if critic else 'UserMeter')] = str(round(value * 10))
            if critic:
                image = rating['image'].split('.')[-1]
                fields['RottenTomatoes_Image'] = 'fresh' if image == 'ripe' else image
    if kind == 'movie' and record.get('originallyAvailableAt'):
        if record['originallyAvailableAt'] <= date.today().isoformat():
            fields['Status'] = fields.get('Status') or 'Released'
    _air_date(fields, record.get('lastEpisodeOriginallyAvailableAt'))
    for episode in record.get('_airing', []):
        day = episode.get('originallyAvailableAt')
        if not day:
            continue
        if day > date.today().isoformat():
            if day > fields.get('Next_Aired', day):
                continue
            fields['Next_Aired.Season'] = episode.get('parentIndex')
            fields['Next_Aired.Episode'] = episode.get('index')
            fields['Status'] = fields.get('Status') or 'Returning Series'
        elif day < fields.get('Last_Aired', day):
            continue
        _air_date(fields, day)
    return {name: str(value) for name, value in fields.items() if value is not None and value != ''}


def _detail(key):
    url = METADATA + '/library/metadata/' + key + '?includeGuids=1'
    return next((r for r in _fetch(url, DETAIL_CACHE).get('Metadata', [])
                 if r.get('ratingKey') == key), {})


def _person_record(key):
    url = DISCOVER + '/library/people/' + key
    return next((r for r in _fetch(url, DETAIL_CACHE).get('Metadata', [])
                 if key in (r.get('ratingKey'), r.get('metadataId'))), {})


def _focus_key(params):
    from . import entrypoint, plex_discover
    kind = params.get('plex_type')
    plex_type = 'show' if kind == 'tvshow' else kind
    if plex_type not in ('movie', 'show', 'episode', 'season'):
        return None
    key = params.get('rating_key', '')
    guid = params.get('guid', '')
    if KEY.fullmatch(key) and not key.isdecimal():
        return key
    exact = plex_discover._rating_key_from_guid(guid, plex_type)
    if exact:
        return exact
    if PERSON_KEY.fullmatch(guid):
        return guid
    dbid = params.get('dbid', '')
    local_key = key or guid
    if len(dbid) > 10 or (local_key.isdecimal() and len(local_key) > 10):
        return None
    if dbid.isdecimal() or local_key.isdecimal():
        from .plex_db import PlexDB
        with PlexDB(lock=False) as db:
            row = (db.item_by_kodi_id(int(dbid), kind) if dbid.isdecimal()
                   else db.item_by_id(int(local_key), plex_type))
        if row:
            exact = plex_discover._rating_key_from_guid(row.get('plex_guid'), plex_type)
            if exact:
                return exact
    if kind in ('movie', 'tvshow') and params.get('tmdb_id'):
        return entrypoint._review_rating_key({'plex_type': kind, 'tmdb_id': params['tmdb_id']})
    return None


def _episodes(key, since=''):
    url = METADATA + '/library/metadata/%s/children?includeGuids=1'
    seasons = _pages(url % key, DETAIL_CACHE)
    for season in seasons:
        parent = season.get('ratingKey', '')
        if season.get('type') != 'season' or not KEY.fullmatch(parent):
            continue
        if since and season.get('lastEpisodeOriginallyAvailableAt', '') < since:
            continue
        for episode in _pages(url % parent, DETAIL_CACHE):
            if episode.get('type') == 'episode' and episode.get('grandparentRatingKey') == key:
                yield episode


def _focus(params, account):
    import xbmcgui
    from . import discover_cache
    window = xbmcgui.Window(10000)
    prefix = 'PlexHelper.' + params['slot'] + '.'
    request = params['request']
    if window.getProperty(prefix + 'Request') != request:
        return
    person = params.get('person_key', '')
    if PERSON_KEY.fullmatch(person):
        record = _person_record(person)
    else:
        key = _focus_key(params)
        record = _detail(key) if key and KEY.fullmatch(key) else {}
        expected = 'show' if params.get('plex_type') == 'tvshow' else params.get('plex_type')
        if record.get('type') != expected:
            record = {}
    if record.get('type') == 'show' and record.get('lastEpisodeOriginallyAvailableAt', '') > date.today().isoformat():
        from .entrypoint import ListingException
        try:
            record = dict(record, _airing=list(_episodes(record['ratingKey'], date.today().isoformat())))
        except ListingException:
            pass
    if discover_cache.account_matches(account) and window.getProperty(prefix + 'Request') == request:
        window.setProperty(prefix + 'Result', json.dumps([request, focus_fields(record)]))


def _related(name, params, account):
    from . import discover_cache, entrypoint
    key = params.get('rating_key')
    if not key or (key.isdecimal() and name == 'similar'):
        key = _focus_key(dict(params, plex_type=params.get('type')))
    if not key or not KEY.fullmatch(key):
        return
    url = METADATA + '/library/metadata/' + key
    if name == 'collection':
        url = METADATA + '/library/collections/' + key + '/children?includeGuids=1'
        records = _pages(url, DETAIL_CACHE)
    elif name == 'episodes':
        episodes = [_element('Video', r) for r in _episodes(key)]
        if episodes and discover_cache.account_matches(account):
            entrypoint._add_discover_cards(episodes, url)
        return
    else:
        record = _detail(key)
        if name == 'crew':
            _person_cards([dict(person, role=person.get('role') or group)
                           for group in ('Director', 'Creator', 'Writer', 'Producer')
                           for person in record.get(group, [])], native=True)
            return
        if name == 'details':
            if record:
                tag = 'Video' if record['type'] in ('movie', 'episode') else 'Directory'
                entrypoint._add_discover_cards([_element(tag, record)], url)
            return
        records = similar_records(record)
        if params.get('first') == '1':
            records = records[:1]
    # Plex recommends some titles without having their details
    records = [record for record in hydrate(records) if record.get('title')]
    _emit(build_cards(records, url, account_hash=account, native=True))


def _calendar_schedule(shows, offset, account):
    from . import discover_cache, entrypoint
    # The eight day rows share the account cache. Start each row on a different
    # batch so concurrent cold requests populate distinct parts of the index.
    batches = [shows[i:i + HYDRATE_BATCH_SIZE] for i in range(0, len(shows), HYDRATE_BATCH_SIZE)]
    start = (offset + 1) % max(1, len(batches))
    since = (date.today() - timedelta(days=1)).isoformat()
    for batch in batches[start:] + batches[:start]:
        if not discover_cache.account_matches(account):
            raise entrypoint.ListingException()
        url = (METADATA + '/library/metadata/' + ','.join(batch)
               + '?includeElements=Metadata&includeFields=ratingKey,type,lastEpisodeOriginallyAvailableAt')
        for show in _fetch(url, HUB_CACHE).get('Metadata', []):
            key = show.get('ratingKey')
            if key in batch and show.get('lastEpisodeOriginallyAvailableAt', '') >= since:
                yield from _episodes(key, since)


def _calendar(offset):
    """Use the library air date and the exact synced Plex episode GUID."""
    import xbmc
    from . import discover_cache, entrypoint
    from .plex_db import PlexDB
    account = discover_cache.active_account_hash()
    day = date.today() + timedelta(days=offset)
    params = {'filter': {'field': 'airdate', 'operator': 'is', 'value': day.isoformat()}}
    result = json.loads(xbmc.executeJSONRPC(json.dumps({
        'jsonrpc': '2.0', 'id': 1, 'method': 'VideoLibrary.GetEpisodes', 'params': params})))
    with PlexDB(lock=False) as db:
        db.cursor.execute("SELECT DISTINCT plex_guid FROM show WHERE plex_guid LIKE 'plex://show/%' ORDER BY plex_guid")
        shows = [guid.rsplit('/', 1)[-1] for guid, in db.cursor.fetchall()
                 if re.fullmatch(r'plex://show/[0-9a-f]{24}', guid)]
        rows = [db.item_by_kodi_id(r['episodeid'], 'episode')
                for r in result.get('result', {}).get('episodes', [])]
    keys = [r['plex_guid'].rsplit('/', 1)[-1] for r in rows if r and
            re.fullmatch(r'plex://episode/[A-Za-z0-9_-]{1,128}', r.get('plex_guid') or '')]
    records = {}
    for start in range(0, len(keys), HYDRATE_BATCH_SIZE):
        batch = keys[start:start + HYDRATE_BATCH_SIZE]
        url = METADATA + '/library/metadata/' + ','.join(batch) + '?includeGuids=1'
        for episode in _fetch(url, DETAIL_CACHE).get('Metadata', []):
            if episode.get('type') == 'episode' and episode.get('ratingKey') in batch:
                records[episode['ratingKey']] = episode
    try:
        for episode in _calendar_schedule(shows, offset, account):
            if episode.get('originallyAvailableAt') == day.isoformat():
                records[episode['ratingKey']] = episode
    except entrypoint.ListingException:
        if not records:
            raise
    if records and discover_cache.account_matches(account):
        items = [_element('Video', r) for r in records.values()]
        entrypoint._add_discover_cards(items, route('calendar', day=offset))


def dispatch(path, params):
    """Run one validated route and close directory handles exactly once."""
    import sys
    import xbmcgui
    import xbmcplugin
    from . import app, discover_cache, entrypoint, transfer, watchlist, widgets
    try:
        name, params = parse_route(path, params)
    except ValueError:
        if int(sys.argv[1]) >= 0:
            xbmcplugin.endOfDirectory(int(sys.argv[1]), False)
        return
    app.init(entrypoint=True)
    directory = name not in ('item', 'person', 'watchlist', 'trailer', 'focus')
    account = discover_cache.active_account_hash()
    try:
        if name == 'focus':
            _focus(params, account)
        elif name == 'calendar':
            _calendar(int(params['day']))
        elif name == 'personcard':
            person = _person_record(params['person_key'])
            if person:
                _person_cards([person], native=True)
        elif name in ('similar', 'collection', 'episodes', 'details', 'crew'):
            _related(name, params, account)
        elif name == 'watchlist':
            args = watchlist_request(params['rating_key'], params['action'], params.get('type', 'movie'))
            request = watchlist.begin_key(args, 'present' if params['action'] == 'add' else 'absent')
            if request is not None:
                transfer.plex_command('WATCHLIST_DETAIL_KEY?' + urlencode(request))
            else:
                command = 'WATCHLIST_ADD_KEY' if params['action'] == 'add' else 'WATCHLIST_REMOVE_KEY'
                transfer.plex_command(command + '?' + urlencode(args))
        elif name == 'person':
            _person(params)
        elif name == 'discover':
            hub = params.get('hub', 'trending')
            genre = params.get('genre')
            url = (DISCOVER + '/library/categories/' + genre + '/' + {
                'trending': 'trending-' + genre, 'popular': 'genre-popular',
                'upcoming': 'coming-soon'}.get(hub, 'top-watchlisted')) if genre else (
                    DISCOVER + '/hubs/sections/home/' + HUBS[hub])
            records = _pages(url, HUB_CACHE)
            if hub in ('movies', 'tvshows'):
                records = [r for r in records if r.get('type') == ('movie' if hub == 'movies' else 'show')]
            if hub == 'top_rated':
                records.sort(key=lambda r: -float(r.get('rating') or r.get('audienceRating') or 0))
            _emit(build_cards(hydrate(records), url, account_hash=account))
        elif name == 'genres':
            container = _fetch(DISCOVER + '/hubs/sections/home/genres', HUB_CACHE)
            cards = []
            for genre in container.get('Directory', []):
                slug = genre.get('slug', '')
                if SLUG.fullmatch(slug):
                    url = route('discover', genre=slug, hub='trending')
                    title = genre.get('title', slug)
                    card = xbmcgui.ListItem(title, path=url, offscreen=True)
                    card.setArt({'thumb': safe_image(genre.get('thumb'))})
                    card.getVideoInfoTag().setTitle(title)
                    card.setProperty('Starlight.Source', 'Plex')
                    cards.append((url, card, True))
            xbmcplugin.setContent(int(sys.argv[1]), 'files')
            xbmcplugin.addDirectoryItems(int(sys.argv[1]), cards, len(cards))
        elif name in ('search', 'people'):
            if params['query']:
                url = DISCOVER + '/library/search?' + urlencode({'query': params['query'], 'searchProviders': 'discover',
                                                               'searchTypes': 'people' if name == 'people' else 'movies,tv',
                                                               'includeMetadata': 1, 'limit': 50})
                titles, people = search_records(_fetch(url))
                if name == 'people':
                    _person_cards(people, native=params.get('native') == '1')
                else:
                    xbmcplugin.setPluginCategory(int(sys.argv[1]), 'More from Plex')
                    _emit(build_cards(hydrate(titles), url, online=True, account_hash=account))
        elif name == 'credits':
            url = DISCOVER + '/library/people/' + params['person_key'] + '/credits'
            category = params.get('category')
            records = credits(_fetch(url, DETAIL_CACHE), category)
            _emit(build_cards(hydrate(records), url, account_hash=account, native=bool(category)))
        elif name == 'images':
            url = DISCOVER + '/library/people/' + params['person_key']
            person = (_fetch(url, DETAIL_CACHE).get('Metadata') or [{}])[0]
            _image_cards(person_images(_fetch(url + '/images', DETAIL_CACHE), person))
        elif name == 'cast' and params.get('dbid') and params.get('native') == '1':
            key = _focus_key(dict(params, plex_type=params['type']))
            if key:
                _person_cards(_detail(key).get('Role', []), native=True)
        elif name == 'cast' and params.get('dbid'):
            from .plex_db import PlexDB
            from . import plex_functions
            with PlexDB(lock=False) as database:
                local = database.item_by_kodi_id(int(params['dbid']), params['type'])
            if local:
                root = plex_functions.GetPlexMetadata(local['plex_id'])
                if ET.iselement(root) and len(root):
                    _person_cards([dict(r.attrib) for r in root[0].findall('Role')])
        elif name == 'cast':
            record = _detail(params['rating_key'])
            _person_cards(record.get('Role', []), native=params.get('native') == '1')
        elif name in ('trailers', 'trailer'):
            _trailers(params['rating_key'], play=name == 'trailer', native=params.get('native') == '1')
        else:
            url = METADATA + '/library/metadata/' + params['rating_key'] + '?includeGuids=1'
            records = _fetch(url, DETAIL_CACHE).get('Metadata', [])
            if name == 'artwork':
                _image_cards([{'type': key, 'url': value} for r in records for key, value in artwork(r).items()])
            else:
                cards = build_cards(records, url, account_hash=account, native=params.get('native') == '1')
                if cards:
                    card = widgets.create_listitem(widgets.prepare_listitem(cards[0][1]), as_tuple=False)
                    if discover_cache.account_matches(account):
                        props = cards[0][1].get('extraproperties', {})
                        if props.get('Starlight.InLibrary') == 'false':
                            window = xbmcgui.Window(10000)
                            window.setProperty(watchlist.DETAIL_IDENTITY, 'plex.' + params['rating_key'])
                            window.clearProperty(watchlist.DETAIL_STATE)
                            window.clearProperty(watchlist.DETAIL_PENDING)
                            args = {'rating_key': params['rating_key'],
                                    'plex_type': 'show' if cards[0][1].get('type') in ('show', 'tvshow') else 'movie',
                                    'watchlist_hint': props.get('PlexWatchlistHint', '')}
                            watchlist.bootstrap_status_key(args)
                            transfer.plex_command('WATCHLIST_STATUS_KEY?' + urlencode(args))
                        xbmcgui.Dialog().info(card)
    except entrypoint.ListingException:
        if name == 'focus':
            window = xbmcgui.Window(10000)
            prefix = 'PlexHelper.' + params['slot'] + '.'
            if window.getProperty(prefix + 'Request') == params['request']:
                window.setProperty(prefix + 'Result', json.dumps([params['request'], {}]))
            return
        if directory:
            xbmcplugin.endOfDirectory(int(sys.argv[1]), False)
        else:
            if name == 'trailer' and int(sys.argv[1]) >= 0:
                xbmcplugin.setResolvedUrl(int(sys.argv[1]), False, xbmcgui.ListItem())
            xbmcgui.Dialog().notification('Plex', 'Plex metadata is unavailable')
        return
    if directory:
        xbmcplugin.endOfDirectory(int(sys.argv[1]), discover_cache.account_matches(account), cacheToDisc=False)


def _trailers(key, play=False, native=False):
    import sys
    import xbmcgui
    import xbmcplugin
    from . import discover_cache, entrypoint, plex_functions
    from .plex_api import mass_api
    account = discover_cache.active_account_hash()
    record = (_fetch(METADATA + '/library/metadata/' + key + '?includeGuids=1').get('Metadata') or [{}])[0]
    # Prefer the exact synced PMS title and PKC's existing local-extra player.
    matches = mass_api(metadata([record]), check_by_guid=True, match_external_ids=True)
    if matches:
        root = plex_functions.GetPlexMetadata(matches[0].plex_id)
        if ET.iselement(root) and len(root):
            api = entrypoint.API(root[0])
            trailer = api.trailer(force_play=True)
            if not play and api.extras() is not None:
                entrypoint.extras(matches[0].plex_id)
                return
            if trailer:
                if play:
                    if not discover_cache.account_matches(account):
                        raise entrypoint.ListingException()
                    play_url(trailer)
                else:
                    entrypoint.extras(matches[0].plex_id)
                return
    try:
        extras = _pages(METADATA + '/library/metadata/' + key + '/extras')
    except entrypoint.ListingException:
        extras = []
    choices = []
    for extra in sorted(extras, key=lambda r: r.get('extraType') != 1):
        if native and play and str(extra.get('extraType')) != '1':
            continue
        for media in extra.get('Media', []):
            url = safe_image(media.get('url'))
            if url and urlsplit(url).hostname not in ('youtube.com', 'www.youtube.com', 'm.youtube.com', 'youtu.be'):
                choices.append((url, extra))
                break
    if not choices and native:
        if play:
            if int(sys.argv[1]) >= 0:
                xbmcplugin.setResolvedUrl(int(sys.argv[1]), False, xbmcgui.ListItem())
            else:
                xbmcgui.Dialog().notification('Plex', 'No Plex trailer available')
        return
    if not choices:
        choices = [(smarttube_trailer(record.get('title', ''), record.get('year')), {'title': 'Search trailers on SmartTube'})]
    if play:
        if not discover_cache.account_matches(account):
            raise entrypoint.ListingException()
        play_url(choices[0][0])
        return
    cards = []
    for url, extra in choices:
        card = xbmcgui.ListItem(extra.get('title', 'Trailer'), path=url, offscreen=True)
        card.getVideoInfoTag().setTitle(extra.get('title', 'Trailer'))
        card.getVideoInfoTag().setPremiered(extra.get('originallyAvailableAt', ''))
        card.setArt(artwork(extra))
        card.setProperty('Starlight.Source', 'SmartTube' if url.startswith('plugin://plugin.video.smarttube/') else 'Plex')
        card.setProperty('IsPlayable', 'true')
        cards.append((url, card, False))
    xbmcplugin.setContent(int(sys.argv[1]), 'videos')
    xbmcplugin.addDirectoryItems(int(sys.argv[1]), cards, len(cards))
