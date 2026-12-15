"""Add Works from one fixed JSON request; no model calls or page scraping.

Steps, each reported in one receipt: duplicate check (titles and aliases, local
and, with a client, the website) -> catalog row -> readback. Explicit options
add website metadata (kept in the Work's retained profile, fill-only), select
the public card, run a sync limited to these IDs and verify the result through
the standard API. Preview is the default. Re-running the same request reuses
the Works it already created and repeats only what is still missing.
"""

from copy import deepcopy
from datetime import datetime, timezone
import fcntl
import http.client
import ipaddress
import os
import re
import socket
import ssl
import unicodedata
from urllib.parse import urlsplit
from urllib.request import (HTTPHandler, HTTPRedirectHandler, HTTPSHandler, ProxyHandler, Request,
                            build_opener)

from .core import LibraryError, _now, _split
from .sync import content_hash, export_publication


TYPES = ('game', 'anime', 'book', 'movie', 'tv', 'manga', 'comic', 'boardgame')
STATUSES = ('in-progress', 'completed', 'on-hold', 'dropped')
# Editorial policy: films and board games carry no progress status.
NO_STATUS_TYPES = frozenset({'movie', 'boardgame'})
FACT_FIELDS = ('coverUrl', 'creators', 'description', 'releaseDate', 'aliases', 'platforms')
LIST_FACTS = frozenset({'creators', 'aliases', 'platforms'})
SOURCE_KEYS = ('provider', 'externalId', 'url', 'fetchedAt')
# Website metadata providers tried in order; the first one with exactly one
# exact title match wins. A provider with several exact matches stops the
# automatic choice instead of falling through to a weaker source.
PROVIDER_ORDER = {
    'book': ('weread', 'google-books', 'open-library'),
    'game': ('igdb', 'rawg'),
    'anime': ('bangumi', 'tmdb'), 'manga': ('bangumi',), 'comic': ('bangumi',),
    'movie': ('tmdb',), 'tv': ('tmdb', 'bangumi'), 'boardgame': ('bgg',),
}
MAX_WORKS = 50
_DATE = re.compile(r'\d{4}(?:-(?:0[1-9]|1[0-2])(?:-(?:0[1-9]|[12]\d|3[01]))?)?')
_PROGRAM_NAME = re.compile(r'\.(?:exe|app|bat|sh|x86_64)$', re.I)
_STEPS = ('check', 'create', 'readback', 'metadata', 'publish', 'sync', 'verify')

_TEXT = {'type': 'string', 'minLength': 1}
_DATE_TEXT = {'type': 'string', 'pattern': _DATE.pattern}
REQUEST_SCHEMA = {
    '$schema': 'https://json-schema.org/draft/2020-12/schema',
    'title': 'AddWorkRequest', 'type': 'object', 'additionalProperties': False, 'required': ['works'],
    'properties': {'works': {'type': 'array', 'minItems': 1, 'maxItems': MAX_WORKS, 'items': {
        'type': 'object', 'additionalProperties': False, 'required': ['title', 'type'],
        'properties': {
            'title': _TEXT,
            'type': {'enum': list(TYPES)},
            'status': {'enum': [*STATUSES, None], 'description': 'Default completed; films and board games default to empty'},
            'rating': {'type': ['number', 'null'], 'minimum': 0, 'maximum': 100,
                       'description': 'Omit or null when not rated yet'},
            'note': {'type': ['string', 'null'], 'description': 'Short public reaction for the table'},
            'cloud': {'type': 'boolean'},
            'started_on': _DATE_TEXT,
            'ended_on': {**_DATE_TEXT, 'description': 'YYYY, YYYY-MM or YYYY-MM-DD; default the catalog day'},
            'aliases': {'type': 'array', 'items': _TEXT},
            'distinct_from': {'type': 'array', 'items': _TEXT,
                              'description': 'Library IDs or website IDs reviewed as different works'},
            'metadata': {'oneOf': [
                {'type': 'object', 'additionalProperties': False, 'required': ['from'], 'properties': {
                    'from': {'const': 'catalog'}, 'query': _TEXT,
                    'provider': _TEXT, 'external_id': _TEXT,
                    'fields': {'type': 'array', 'items': {'enum': list(FACT_FIELDS)}}}},
                {'type': 'object', 'additionalProperties': False, 'required': ['from', 'facts', 'sources'], 'properties': {
                    'from': {'const': 'manual'},
                    'facts': {'type': 'object', 'additionalProperties': False,
                              'properties': {field: ({'type': 'array', 'items': _TEXT} if field in LIST_FACTS else _TEXT)
                                             for field in FACT_FIELDS}},
                    'sources': {'type': 'array', 'minItems': 1, 'items': {
                        'type': 'object', 'additionalProperties': False, 'required': list(SOURCE_KEYS),
                        'properties': {key: _TEXT for key in SOURCE_KEYS}}}}},
            ]},
        }}}},
}


def _text(value, name, *, multiline=False):
    if not isinstance(value, str) or not value.strip() or '\x00' in value or (not multiline and any(c in value for c in '\r\n')):
        raise LibraryError(f'Invalid add-work field: {name}')
    return value


def _https(value, name):
    _text(value, name)
    if not re.fullmatch(r'https://[^\s/@]+(?:/\S*)?', value):
        raise LibraryError(f'{name} must be a public https URL')
    try:
        host = urlsplit(value).hostname or ''
    except ValueError:
        raise LibraryError(f'{name} must be a public https URL') from None
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if host == 'localhost' or host.endswith('.localhost') or (literal is not None and not literal.is_global):
        raise LibraryError(f'{name} must be a public https URL')


def _validate_facts(facts, sources):
    if not isinstance(facts, dict) or set(facts) - set(FACT_FIELDS):
        raise LibraryError('Manual metadata facts accept only ' + ', '.join(FACT_FIELDS))
    for field, value in facts.items():
        if field in LIST_FACTS:
            if not isinstance(value, list) or not value:
                raise LibraryError(f'Invalid metadata list: {field}')
            for item in value:
                _text(item, field)
        else:
            _text(value, field, multiline=field == 'description')
    if 'coverUrl' in facts:
        _https(facts['coverUrl'], 'coverUrl')
    if 'releaseDate' in facts:
        try:
            datetime.fromisoformat(facts['releaseDate'].replace('Z', '+00:00'))
        except ValueError:
            raise LibraryError('releaseDate must be an ISO date') from None
    if not isinstance(sources, list) or not sources:
        raise LibraryError('Metadata requires at least one verified source')
    for source in sources:
        if not isinstance(source, dict) or set(source) != set(SOURCE_KEYS):
            raise LibraryError('Each source has exactly provider, externalId, url and fetchedAt')
        for key in SOURCE_KEYS:
            _text(source[key], 'source.' + key)
        _https(source['url'], 'source.url')
        try:
            datetime.fromisoformat(source['fetchedAt'].replace('Z', '+00:00'))
        except ValueError:
            raise LibraryError('source.fetchedAt must be an ISO time') from None


def validate_request(request):
    if not isinstance(request, dict) or set(request) != {'works'}:
        raise LibraryError('Add-work request must be {"works": [...]}')
    works = request['works']
    if not isinstance(works, list) or not 1 <= len(works) <= MAX_WORKS:
        raise LibraryError(f'Add-work request needs 1..{MAX_WORKS} works')
    spec = REQUEST_SCHEMA['properties']['works']['items']['properties']
    for item in works:
        if not isinstance(item, dict) or set(item) - set(spec) or {'title', 'type'} - set(item):
            raise LibraryError('Each work needs title and type and only supported fields')
        _text(item['title'], 'title')
        if item['type'] not in TYPES:
            raise LibraryError('type must be one of ' + ', '.join(TYPES))
        if 'status' in item and item['status'] not in (*STATUSES, None):
            raise LibraryError('status must be one of ' + ', '.join(STATUSES) + ', or null')
        if 'rating' in item and item['rating'] is not None:
            from .ratings import validate_rating
            validate_rating(item['rating'])
        if item.get('note') is not None:
            _text(item['note'], 'note', multiline=True)
        if 'cloud' in item and not isinstance(item['cloud'], bool):
            raise LibraryError('cloud must be true or false')
        for key in ('started_on', 'ended_on'):
            if key in item and (not isinstance(item[key], str) or not _DATE.fullmatch(item[key])):
                raise LibraryError(f'{key} must be YYYY, YYYY-MM or YYYY-MM-DD')
        if 'started_on' in item and 'ended_on' in item and item['started_on'] > item['ended_on']:
            raise LibraryError('started_on is after ended_on')
        for key in ('aliases', 'distinct_from'):
            if key in item:
                if not isinstance(item[key], list):
                    raise LibraryError(f'{key} must be a list')
                for value in item[key]:
                    _text(value, key)
        metadata = item.get('metadata')
        if metadata is not None:
            if not isinstance(metadata, dict) or metadata.get('from') not in {'catalog', 'manual'}:
                raise LibraryError('metadata.from must be catalog or manual')
            if metadata['from'] == 'manual':
                if set(metadata) != {'from', 'facts', 'sources'}:
                    raise LibraryError('Manual metadata has exactly from, facts and sources')
                _validate_facts(metadata['facts'], metadata['sources'])
            else:
                if set(metadata) - {'from', 'query', 'provider', 'external_id', 'fields'}:
                    raise LibraryError('Unsupported catalog metadata option')
                if ('provider' in metadata) != ('external_id' in metadata):
                    raise LibraryError('Pin a catalog candidate with both provider and external_id')
                for key in ('query', 'provider', 'external_id'):
                    if key in metadata:
                        _text(metadata[key], key)
                if 'query' in metadata and not 2 <= len(metadata['query'].strip()) <= 100:
                    raise LibraryError('Catalog query needs 2..100 characters')
                fields = metadata.get('fields', list(FACT_FIELDS))
                if not isinstance(fields, list) or not fields or set(fields) - set(FACT_FIELDS):
                    raise LibraryError('metadata.fields must list supported fact fields')
    keys = [(_key(item['title']), item['type']) for item in works]
    if len(set(keys)) != len(keys):
        raise LibraryError('The request names the same work twice')


def _key(text):
    """Compare titles ignoring width, case, spaces, punctuation and symbols.

    A title made only of punctuation or symbols keeps them (without spaces), so
    two different such titles neither share an identity nor escape the check.
    """
    folded = unicodedata.normalize('NFKC', text).casefold()
    return (''.join(c for c in folded if unicodedata.category(c)[0] not in 'PZSC')
            or ''.join(c for c in folded if unicodedata.category(c)[0] not in 'ZC'))


def _names(title, aliases):
    names = {}
    for name in [title, *(aliases or [])]:
        if isinstance(name, str) and (key := _key(name)):
            names.setdefault(key, name)
    return names


def _compare(wanted, other):
    """Return 'same-title', 'similar' or None for two {key: name} maps."""
    if wanted.keys() & other.keys():
        return 'same-title'
    for a in wanted:
        for b in other:
            short, long = sorted((a, b), key=len)
            if len(short) >= 2 and short in long and len(short) * 2 >= len(long):
                return 'similar'
    return None


def idempotency_key(item):
    return 'add-work:' + content_hash({'title': _key(item['title']), 'type': item['type']})[:32]


def _deleted_works(library, state):
    """Recoverable deleted Works: their last retained title still blocks a re-add."""
    from .work_profile import profile
    rows = []
    for note_id, record in state['notes'].items():
        if not record.get('deleted') or record.get('purged') or record.get('kind') != 'work':
            continue
        retained = library._path('.markdown-library/objects/' + str(record.get('sha256')) + '.md')
        try:
            properties = _split(retained.read_text())[0]
        except (OSError, UnicodeError, LibraryError):
            continue
        try:
            aliases = (profile(library, note_id, state) or {}).get('aliases')
        except LibraryError:
            aliases = None
        rows.append({'id': note_id, 'title': properties.get('title'), 'type': properties.get('type'),
                     'aliases': aliases if isinstance(aliases, list) else [], 'deleted': True})
    return rows


def _local_works(library, state, notes):
    from .work_profile import website_properties
    rows = []
    for note in notes.values():
        if note['properties']['kind'] != 'work':
            continue
        properties = website_properties(library, note, state)
        aliases = properties.get('aliases')
        rows.append({'id': note['id'], 'title': properties.get('title'), 'type': properties.get('type'),
                     'aliases': aliases if isinstance(aliases, list) else [], 'deleted': False})
    return rows + _deleted_works(library, state)


def _defaults(state):
    from .work_catalog import _today
    config = state.get('work_catalog') or {}
    return config.get('default_status') or 'completed', _today(config)


def _properties(item, state):
    default_status, today = _defaults(state)
    properties = {'type': item['type']}
    if 'status' in item:
        properties['status'] = item['status']
    else:
        properties['status'] = None if item['type'] in NO_STATUS_TYPES else default_status
    if item.get('rating') is not None:
        properties['rating'] = item['rating']
    if item.get('note') is not None:
        properties['note'] = item['note']
    if item.get('cloud'):
        properties['cloud'] = True
    experience = {}
    if 'started_on' in item:
        experience['startedOn'] = item['started_on']
    experience['endedOn'] = item.get('ended_on', today)
    properties['experiences'] = [experience]
    if item.get('aliases'):
        properties['aliases'] = list(dict.fromkeys(item['aliases']))
    return properties


def _plan(library, state, notes, request, remote=None):
    """Per-item identity and duplicate report; never writes."""
    existing = _local_works(library, state, notes)
    planned = []
    for index, item in enumerate(request['works']):
        key = idempotency_key(item)
        claimed = state['sources'].get(key, {}).get('id')
        entry = {'index': index, 'title': item['title'], 'type': item['type'], 'key': key,
                 'id': None, 'outcome': 'would-create', 'matches': []}
        if claimed and claimed in item.get('distinct_from', []):
            # The title and type identify an earlier add-work Work, but the caller
            # says this is a different work. Do not report it as existing.
            entry.update(id=claimed, outcome='blocked',
                         reason='An earlier add-work run used this title and type for the listed Work; '
                                'add this different work with a distinguishing title, or review.')
            planned.append(entry)
            continue
        if claimed:
            record = state['notes'].get(claimed, {})
            if claimed in notes:
                entry.update(id=claimed, outcome='existing')
            else:
                entry.update(id=claimed, outcome='blocked',
                             reason='This request created the Work before; it is now deleted or missing. Recover it or review.',
                             deleted=bool(record.get('deleted')), purged=bool(record.get('purged')))
                planned.append(entry)
                continue
        wanted = _names(item['title'], item.get('aliases'))
        allowed = set(item.get('distinct_from', []))
        for row in existing:
            if row['id'] == claimed or row['id'] in allowed:
                continue
            level = _compare(wanted, _names(row['title'] or '', row['aliases']))
            if level:
                entry['matches'].append({'where': 'library', 'id': row['id'], 'title': row['title'],
                                         'type': row['type'], 'level': level, 'deleted': row['deleted']})
        for other in request['works'][:index]:
            level = _compare(wanted, _names(other['title'], other.get('aliases')))
            if level and other['type'] == item['type']:
                entry['matches'].append({'where': 'request', 'title': other['title'], 'type': other['type'], 'level': level})
        for row in (remote or {}).get('unclaimed', []):
            # A record with this Work's own slug is its earlier, not yet reconciled, write.
            if str(row.get('id')) in allowed or (claimed and row.get('slug') == 'work-' + claimed):
                continue
            aliases = row.get('aliases') if isinstance(row.get('aliases'), list) else []
            level = _compare(wanted, _names(row.get('title') or '', aliases))
            if level:
                entry['matches'].append({'where': 'website', 'remote_id': row.get('id'), 'title': row.get('title'),
                                         'type': row.get('type'), 'level': level, 'deleted': bool(row.get('deletedAt'))})
        if entry['matches'] and entry['outcome'] == 'would-create':
            entry['outcome'] = 'blocked'
            entry['reason'] = ('Possible duplicate. Use the existing Work, or list the reviewed IDs in '
                               'distinct_from when they are different works.')
        planned.append(entry)
    return planned


def _remote_index(library, client):
    from .transport import _Store
    baselines = _Store(library, client.target).load()['baselines']
    claimed = {str(row.get('remote_id')) for row in baselines.values() if row.get('collection', 'works') == 'works'}
    rows = client.list_collection('works', draft=True, trash=True)
    return {'unclaimed': [row for row in rows if str(row.get('id')) not in claimed]}


class _NotPublic(OSError):
    pass


def _public_address(host, port):
    """Resolve a cover host once; every address must be a public unicast one."""
    found = []
    for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM):
        address = ipaddress.ip_address(info[4][0].split('%')[0])
        if address.version == 6 and address.ipv4_mapped:
            address = address.ipv4_mapped
        if not address.is_global or address.is_multicast:
            raise _NotPublic('cover host is not public')
        found.append(info[4][0])
    if not found:
        raise _NotPublic('cover host has no address')
    return found[0]


class _PublicHTTPSConnection(http.client.HTTPSConnection):
    """Connect only to the checked public address, still verifying the host name."""

    def connect(self):
        address = _public_address(self.host, self.port)
        sock = socket.create_connection((address, self.port), self.timeout, self.source_address)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


class _PublicHTTPSHandler(HTTPSHandler):
    def __init__(self):
        super().__init__()
        self._cover_context = ssl.create_default_context()

    def https_open(self, req):
        return self.do_open(_PublicHTTPSConnection, req, context=self._cover_context)


class _NoPlainHTTP(HTTPHandler):
    def http_open(self, req):
        raise _NotPublic('cover redirect left https')


class _HttpsOnlyRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urlsplit(newurl).scheme != 'https':
            raise _NotPublic('cover redirect left https')
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _cover_opener():
    # No environment proxies: the address check must see the real destination.
    return build_opener(ProxyHandler({}), _PublicHTTPSHandler(), _NoPlainHTTP(), _HttpsOnlyRedirect())


def check_cover(url, *, opener=None, timeout=10):
    """Fetch the first bytes without a referer; a cover must answer 200/206 with an image type.

    Only https to public addresses is followed, including every redirect, so a
    cover URL cannot make this machine request loopback or private services.
    """
    if urlsplit(url).scheme != 'https':
        return {'ok': False, 'reason': 'cover URL is not https'}
    request = Request(url, headers={'User-Agent': 'markdown-library/0.1', 'Range': 'bytes=0-1023'})
    try:
        with (opener or _cover_opener()).open(request, timeout=timeout) as response:
            status = getattr(response, 'status', None) or response.getcode()
            kind = (response.headers.get('Content-Type') or '').lower()
    except Exception as exc:
        if isinstance(exc, _NotPublic) or isinstance(getattr(exc, 'reason', None), _NotPublic):
            return {'ok': False, 'reason': 'not a public https address'}
        return {'ok': False, 'reason': type(exc).__name__}
    if status not in (200, 206) or not kind.startswith('image/'):
        return {'ok': False, 'reason': f'HTTP {status} {kind or "no content type"}'}
    return {'ok': True}


def _summary(candidate):
    return {key: candidate.get(key) for key in ('provider', 'externalId', 'title', 'creators', 'releaseDate')
            if candidate.get(key) not in (None, '', [])}


def _from_candidate(candidate, fields, now):
    facts = {}
    for field in fields:
        value = candidate.get(field)
        if field in LIST_FACTS:
            values = [v.strip() for v in value if isinstance(v, str) and v.strip()] if isinstance(value, list) else []
            if field == 'aliases':
                values = [v for v in values if not _PROGRAM_NAME.search(v)]
            if values:
                facts[field] = list(dict.fromkeys(values))
        elif isinstance(value, str) and value.strip():
            facts[field] = value.strip()
    source = candidate.get('source') or {}
    sources = [{'provider': source.get('provider') or candidate.get('provider'),
                'externalId': source.get('externalId') or candidate.get('externalId'),
                'url': source.get('url'), 'fetchedAt': source.get('fetchedAt') or now}]
    return facts, sources


def _catalog_metadata(item, spec, client, now):
    query = spec.get('query', item['title'])
    fields = spec.get('fields', list(FACT_FIELDS))
    if 'provider' in spec:
        chosen = {'provider': spec['provider'], 'externalId': spec['external_id']}
        how = 'pinned'
    else:
        found = client.metadata_search(item['type'], query)
        candidates = [c for c in found.get('candidates', []) if isinstance(c, dict) and c.get('type', item['type']) == item['type']]
        wanted = {_key(item['title']), _key(query)}
        exact = [c for c in candidates if wanted & set(_names(c.get('title') or '', c.get('aliases')))]
        order = list(PROVIDER_ORDER.get(item['type'], ()))
        order += sorted({c.get('provider') for c in exact} - set(order) - {None})
        chosen, how = None, 'no-exact-match'
        for provider in order:
            hits = [c for c in exact if c.get('provider') == provider]
            if len(hits) == 1:
                chosen, how = hits[0], 'unique-exact-title'
                break
            if len(hits) > 1:
                how = 'ambiguous'
                break
        if chosen is None:
            return {'status': 'no-reliable-match', 'reason': how, 'query': query,
                    'candidates': [_summary(c) for c in candidates[:8]],
                    'providers': found.get('providers', [])}
    detail = client.metadata_details(item['type'], query, chosen['provider'], chosen['externalId'])
    candidate = detail.get('candidate') if isinstance(detail, dict) else None
    if not isinstance(candidate, dict) or candidate.get('externalId') != chosen['externalId']:
        return {'status': 'failed', 'reason': 'The website did not resolve the chosen candidate'}
    facts, sources = _from_candidate(candidate, fields, now)
    if not facts:
        return {'status': 'no-facts', 'reason': 'The candidate has none of the requested fields',
                'chosen': _summary(candidate)}
    try:
        _validate_facts(facts, sources)
    except LibraryError as exc:
        return {'status': 'failed', 'reason': str(exc), 'chosen': _summary(candidate)}
    return {'status': 'found', 'how': how, 'chosen': _summary(candidate), 'facts': facts, 'sources': sources}


def _resolve_metadata(item, client, *, network, cover_checker):
    spec = item.get('metadata')
    if not spec:
        return {'status': 'not-requested'}
    now = datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')
    if spec['from'] == 'manual':
        result = {'status': 'found', 'how': 'manual', 'facts': deepcopy(spec['facts']),
                  'sources': deepcopy(spec['sources'])}
    elif not network:
        return {'status': 'planned', 'reason': 'Catalog lookup runs with a client (--lookup or --apply)'}
    else:
        try:
            result = _catalog_metadata(item, spec, client, now)
        except LibraryError as exc:
            return {'status': 'failed', 'reason': str(exc)}
    if result['status'] == 'found' and 'coverUrl' in result['facts']:
        if not network or cover_checker is None:
            result['cover_check'] = 'planned'
        else:
            checked = cover_checker(result['facts']['coverUrl'])
            result['cover_check'] = 'ok' if checked['ok'] else 'rejected: ' + checked['reason']
            if not checked['ok']:
                del result['facts']['coverUrl']
                if not result['facts']:
                    return {**result, 'status': 'no-facts', 'reason': 'The only fact was a cover that did not load'}
    return result


def _fill(current, facts, sources):
    """Fill empty profile fields only; append provenance when something was added."""
    added = {}
    for field, value in facts.items():
        previous = current.get(field)
        if previous not in (None, '', []) or (field == 'coverUrl' and current.get('cover') is not None):
            continue
        added[field] = deepcopy(value)
    if added:
        merged = list(current.get('sources') or [])
        for source in sources:
            if not any(old.get('provider') == source['provider'] and old.get('externalId') == source['externalId']
                       for old in merged if isinstance(old, dict)):
                merged.append(deepcopy(source))
        if merged != list(current.get('sources') or []):
            added['sources'] = merged
    return added


def _readback(note, item, properties, *, created=True):
    current = note['properties']
    expected = {key: properties.get(key) for key in ('type', 'status', 'rating', 'note')}
    actual = {key: current.get(key) for key in expected}
    rows = current.get('experiences') or []
    first = rows[0] if rows else {}
    differs = sorted(key for key in expected if expected[key] != actual[key])
    ended = properties['experiences'][0]['endedOn'] if created else item.get('ended_on')
    if ended is not None and first.get('endedOn') != ended:
        differs.append('ended_on')
    if bool(current.get('cloud')) != bool(item.get('cloud')):
        differs.append('cloud')
    if current.get('title') != item['title']:
        differs.append('title')
    return {'status': 'verified' if not differs else 'differs', 'differs': differs}


def _receipt(entries, *, applied, options, stopped_at=None):
    states = [entry['steps'][step]['status'] for entry in entries for step in _STEPS if step in entry['steps']]
    failed = any(s in {'blocked', 'failed', 'needs_review', 'differs'} for s in states)
    status = ('blocked' if any(e['outcome'] == 'blocked' for e in entries)
              else 'needs_review' if failed else 'done' if applied else 'preview')
    answer = {'status': status, 'applied': applied, 'options': options, 'remote_writes': False,
              'works': [{key: value for key, value in entry.items() if key != 'key'} for entry in entries]}
    if stopped_at:
        answer['stopped_at'] = stopped_at
    if status in {'blocked', 'needs_review'} or stopped_at:
        answer['resume'] = ('Fix what the steps report, then run the same request with the same options. '
                            'Works already added are reused, metadata only fills empty fields, '
                            'and the limited sync reconciles pending writes instead of creating again.')
    return answer


def add_works(library, request, *, apply=False, publish=False, sync=False, lookup=False,
              resume_pending=False, client=None, cover_checker=check_cover):
    """Preview (default) or add the requested Works; see module docstring."""
    validate_request(request)
    library.validate()
    from .bootstrap import _index
    options = {'publish': publish, 'sync': sync, 'lookup': lookup, 'resume_pending': resume_pending}
    if resume_pending and not sync:
        raise LibraryError('--resume-pending continues a limited sync; use it with --sync')
    catalog = any((item.get('metadata') or {}).get('from') == 'catalog' for item in request['works'])
    network = apply or lookup
    if (lookup or (apply and (sync or catalog))) and client is None:
        raise LibraryError('Website lookups and sync need a configured client (--client-env-file)')
    if lookup and apply:
        raise LibraryError('--lookup is a read-only preview; apply looks up metadata by itself')
    remote = _remote_index(library, client) if client is not None and network else None
    state, notes = _index(library)
    entries = _plan(library, state, notes, request, remote)
    for entry, item in zip(entries, request['works']):
        entry['steps'] = {'check': {'status': 'blocked' if entry['outcome'] == 'blocked' else 'ok',
                                    'website_checked': remote is not None}}
        if entry['matches']:
            entry['steps']['check']['matches'] = entry.pop('matches')
        else:
            entry.pop('matches')
        if entry['outcome'] == 'blocked':
            continue
        entry['steps']['metadata'] = _resolve_metadata(item, client, network=network,
                                                       cover_checker=cover_checker if network else None)
        if not apply:
            properties = _properties(item, state)
            entry['steps']['create'] = ({'status': 'planned', 'properties': properties}
                                        if entry['outcome'] == 'would-create' else {'status': 'existing'})
            entry['steps']['publish'] = {'status': 'planned' if publish else 'skipped'}
            entry['steps']['sync'] = {'status': 'planned' if sync else 'skipped'}
    if not apply or any(entry['outcome'] == 'blocked' for entry in entries):
        return _receipt(entries, applied=False, options=options)

    lockfile = library._path('.markdown-library/add-work.lock')
    with os.fdopen(os.open(lockfile, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600), 'a') as operation:
        try:
            fcntl.flock(operation, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise LibraryError('Another add-work run is in progress; run again when it ends') from None
        return _apply(library, request, entries, options, client=client, publish=publish, sync=sync,
                      remote=remote, resume_pending=resume_pending)


def _apply(library, request, entries, options, *, client, publish, sync, remote, resume_pending):
    from .work_profile import profile
    items = request['works']
    with library._lock():
        state = library._load()
        notes = library._scan(state)
        # Repeat the duplicate check under the lock; a concurrent edit may have added a Work.
        again = _plan(library, state, notes, request, remote)
        if any(row['outcome'] == 'blocked' for row in again):
            for entry, row in zip(entries, again):
                if row['outcome'] == 'blocked':
                    entry.update(outcome='blocked', reason=row.get('reason'))
                    entry['steps']['check'] = {'status': 'blocked', 'matches': row.get('matches', [])}
            library._save(state)
            return _receipt(entries, applied=False, options=options, stopped_at='check')
        writes, created = [], {}
        for entry, row, item in zip(entries, again, items):
            if row['outcome'] == 'existing':
                entry.update(id=row['id'], outcome='existing')
                entry['steps']['create'] = {'status': 'existing', 'id': row['id']}
                continue
            properties = _properties(item, state)
            found = entry['steps'].get('metadata', {})
            if found.get('status') == 'found':
                facts = deepcopy(found['facts'])
                if 'aliases' in facts:
                    properties['aliases'] = list(dict.fromkeys(properties.get('aliases', []) + facts.pop('aliases')))
                properties.update(facts, sources=deepcopy(found['sources']))
                found.update(status='filled', fields=sorted(found['facts']))
            note = library._create(state, '', title=item['title'], kind='work', properties=properties)
            writes.append((note['path'], note['markdown'], None))
            state['sources'][entry['key']] = {'id': note['id'], 'source': {
                'type': 'add-work', 'title': item['title'], 'work_type': item['type'], 'added_at': _now()}}
            entry.update(id=note['id'], outcome='created')
            entry['steps']['create'] = {'status': 'done', 'id': note['id']}
            created[note['id']] = properties
        if writes:
            library._commit(state, writes)
        else:
            library._save(state)

    for entry, item in zip(entries, items):
        current = library.get(entry['id'])
        if entry['id'] in created:
            entry['steps']['readback'] = _readback(current, item, created[entry['id']])
        else:
            # Never overwrite later edits of an existing Work; only report differences.
            check = _readback(current, item, _properties(item, library._read_state()), created=False)
            entry['steps']['readback'] = {'status': 'existing-kept', 'differs_from_request': check['differs']}
        found = entry['steps'].get('metadata', {})
        if entry['id'] not in created and found.get('status') == 'found':
            retained = profile(library, entry['id']) or {}
            added = _fill(retained, found['facts'], found['sources'])
            if added:
                try:
                    library.replace(entry['id'], current['markdown'], expected_hash=current['sha256'],
                                    website_metadata={**retained, **added})
                    found.update(status='filled', fields=sorted(set(added) - {'sources'}))
                except LibraryError as exc:
                    found.update(status='failed', reason=str(exc))
            else:
                found.update(status='unchanged', reason='Every found field already has a value')
        for key in ('facts', 'sources'):
            found.pop(key, None)

    selected = {}
    for entry in entries:
        if not publish:
            entry['steps']['publish'] = {'status': 'skipped'}
            continue
        current = library.get(entry['id'])
        before = library.publication(entry['id'])
        try:
            record = library.publish(entry['id'], expected_hash=current['sha256'])
        except LibraryError as exc:
            entry['steps']['publish'] = {'status': 'failed', 'reason': str(exc)}
            return _receipt(entries, applied=True, options=options, stopped_at='publish')
        selected[entry['id']] = record
        entry['steps']['publish'] = {'status': 'unchanged' if before == record['snapshot'] else 'selected'}

    if not sync:
        for entry in entries:
            entry['steps']['sync'] = {'status': 'skipped', 'reason': 'Selected cards go out with the next scheduled sync'
                                      if publish else 'Not requested'}
        return _receipt(entries, applied=True, options=options)
    return _sync_and_verify(library, client, entries, options, resume_pending=resume_pending)


def _sync_and_verify(library, client, entries, options, *, resume_pending):
    from .catalog_sync import sync_catalog
    from .transport import _Store, _verify_both
    chosen = {}
    for entry in entries:
        record = next((row for row in library.publications() if row['id'] == entry['id']), None)
        if record and record['state'] == 'published':
            chosen[entry['id']] = record
        else:
            entry['steps']['sync'] = {'status': 'skipped', 'reason': 'Private: no public card is selected'}
            entry['steps']['verify'] = {'status': 'skipped'}
    if not chosen:
        return _receipt(entries, applied=True, options=options)
    waiting = sorted(set(chosen) & set(_Store(library, client.target).load()['pending'])) if resume_pending else []
    try:
        receipt = sync_catalog(library, client, apply=True, works_drafts_and_versions=True,
                               accept_remote=True, only_ids=sorted(chosen), resume_pending=waiting)
    except LibraryError as exc:
        for entry in entries:
            if entry['id'] in chosen:
                entry['steps']['sync'] = {'status': 'failed', 'reason': str(exc)}
        return _receipt(entries, applied=True, options={**options}, stopped_at='sync')
    rows = {}
    for row in receipt['results']:
        rows.setdefault(row['id'], row)
    pending = set(receipt.get('pending_ids', []))
    good = {'observed', 'unchanged', 'remote-draft-imported', 'reconciled'}
    stopped = None
    baselines = _Store(library, client.target).load()['baselines']
    for entry in entries:
        if entry['id'] not in chosen:
            continue
        row = rows.get(entry['id'], {'status': 'unchanged'})
        ok = row.get('status') in good and entry['id'] not in pending and not row.get('blocked_by')
        entry['steps']['sync'] = {'status': row.get('status') if ok else 'needs_review',
                                  **({} if ok else {'sync_status': row.get('status'), 'reason': row.get('reason'),
                                                    'pending': entry['id'] in pending})}
        if not ok:
            entry['steps']['verify'] = {'status': 'skipped', 'reason': 'Sync did not finish for this Work'}
            stopped = stopped or 'sync'
            continue
        baseline = baselines.get(entry['id'])
        current = next(row for row in library.publications() if row['id'] == entry['id'])
        try:
            if not baseline:
                raise LibraryError('No observed website identity')
            _verify_both(client, current, baseline['remote_id'])
            formal = client.get('works', baseline['remote_id'], draft=False)
            if formal.get('visibility') != 'public':
                raise LibraryError('The published card is not public')
            export = export_publication(current)['fields']
            entry['steps']['verify'] = {'status': 'verified', 'remote_id': baseline['remote_id'],
                                        'fields': sorted(k for k in export if k not in {'_status', 'slug'})}
        except LibraryError as exc:
            entry['steps']['verify'] = {'status': 'failed', 'reason': str(exc)}
            stopped = stopped or 'verify'
    answer = _receipt(entries, applied=True, options=options, stopped_at=stopped)
    if pending:
        answer['resume'] = ('A website write was not confirmed. Check the website draft of the pending Works '
                            '(sync-review), then run the same request with --sync --resume-pending; '
                            'it continues that draft and never creates a second record.')
    answer['remote_writes'] = any(row.get('applied') for row in receipt['results'])
    answer['frontend'] = 'asynchronous'
    return answer
