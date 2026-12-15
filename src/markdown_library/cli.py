"""JSON command line interface with an explicit Vault and explicit network commands."""

import argparse
import json
import os
from pathlib import Path
import sys

from .core import Library, LibraryError


def _read(filename):
    return sys.stdin.buffer.read().decode("utf-8") if filename == "-" else Path(filename).read_bytes().decode("utf-8")


def parser():
    result = argparse.ArgumentParser(description="Local Markdown library. Saving and publishing are separate actions.")
    result.add_argument("--vault", required=True, help="Explicit absolute Vault path")
    commands = result.add_subparsers(dest="command", required=True)
    commands.add_parser("init", help="Explicitly initialize a local Vault")
    listing = commands.add_parser("list", help="List managed notes, discovering native edits and renames")
    listing.add_argument("--query", default="")
    for name in ("get", "unpublish", "publication"):
        commands.add_parser(name).add_argument("id")
    search = commands.add_parser('search', help='Bounded current-note search; returns identities and hashes, not full bodies')
    search.add_argument('--query', default='')
    search.add_argument('--kind', choices=['note', 'work', 'post'])
    search.add_argument('--folder')
    search.add_argument('--limit', type=int, default=20)
    search.add_argument('--offset', type=int, default=0)
    check = commands.add_parser('check', help='Read-only editorial checks from the Vault rules file; exits 2 when an error-level rule matches')
    check.add_argument('ids', nargs='*')
    check.add_argument('--kind', choices=['note', 'work', 'post'])
    check.add_argument('--folder')
    check.add_argument('--rules', type=Path, help='Rules JSON; default <vault>/config/editorial-checks.json')
    check.add_argument('--limit', type=int, default=200)
    revision = commands.add_parser('revision-diff', help='Read-only sentence-level comparison of two revisions of one note')
    revision.add_argument('id')
    revision.add_argument('--from', dest='from_revision', required=True, help='Earlier revision SHA256 (unique prefix ok)')
    revision.add_argument('--to', dest='to_revision', default='current', help='Later revision SHA256, or current (default)')
    revision.add_argument('--limit', type=int, default=200)
    report = commands.add_parser('time-report', help='Summarize recorded device time per day; --apply fills the daily note heading')
    report.add_argument('dates', nargs='*', help='YYYY-MM-DD; default: the latest recorded days')
    report.add_argument('--days', type=int, default=7)
    report.add_argument('--apply', action='store_true')
    report.add_argument('--create-missing', action='store_true', help='Create a daily note from the template when none exists')
    report.add_argument('--include-running', action='store_true', help='Also write days that have not ended on the recording device')
    commands.add_parser('sources', help='Read provenance for one current note, including merged source redirects').add_argument('id')
    messages = commands.add_parser('source-messages', help='Read bounded recorded messages from an explicitly selected local workbench')
    messages.add_argument('id')
    messages.add_argument('--workbench', required=True)
    messages.add_argument('--job-id')
    messages.add_argument('--role', choices=['user', 'assistant'])
    messages.add_argument('--offset', type=int, default=0)
    messages.add_argument('--limit', type=int, default=10)
    messages.add_argument('--max-chars', type=int, default=20000)
    messages.add_argument('--text-offset', type=int, default=0)
    cover = commands.add_parser('cover-source', help='Preview/apply recording that an existing note already covers a chat source; body unchanged')
    cover.add_argument('id', nargs='?')
    cover.add_argument('--source', help='Covered-source JSON file, or - for stdin')
    cover.add_argument('--expected-hash', help="The note's current SHA256")
    cover.add_argument('--schema', action='store_true')
    cover.add_argument('--apply', action='store_true')
    cover.add_argument('--expected-token')
    for name in ('organize', 'move', 'merge'):
        command = commands.add_parser(name, help='Preview/apply guarded organization; move accepts a batch')
        command.add_argument('--schema', action='store_true')
        command.add_argument('--request', help='JSON request file, or - for stdin')
        command.add_argument('--apply', action='store_true')
        command.add_argument('--expected-token')
    navigation = commands.add_parser('navigation', help='Preview/refresh native directories, retaining custom indexes and Bases')
    navigation.add_argument('--scope', action='append', help='Visible relative folder; repeat to limit refresh')
    navigation.add_argument('--apply', action='store_true')
    navigation.add_argument('--expected-token')
    work_review = commands.add_parser('prepare-work-review', help='Prepare Work body as a linked Post current draft; never select or publish')
    work_review.add_argument('id')
    work_review.add_argument('--expected-hash', required=True)
    work_review.add_argument('--expected-post-hash')
    work_review.add_argument('--expected-token')
    work_review.add_argument('--apply', action='store_true')
    register = commands.add_parser("register", aliases=["track-existing"], help="Preview tracking one existing Markdown file in place; never selects publication")
    register.add_argument("path", help="Explicit visible relative .md path inside the Vault")
    register.add_argument("--title", help="Title only if missing; defaults to the filename")
    register.add_argument("--kind", choices=["note", "work", "post"], default="note")
    register.add_argument("--apply", action="store_true")
    register.add_argument("--expected-hash", help="Original current-file SHA256; required with --apply")
    original = commands.add_parser("restore-original", help="Restore exact pre-registration original in place; retains history and removes managed identity")
    original.add_argument("id")
    original.add_argument("--expected-hash", required=True)
    for name in ("create", "import"):
        command = commands.add_parser(name)
        command.add_argument("file", help="UTF-8 Markdown file, or - for stdin")
        command.add_argument("--title", required=True)
        command.add_argument("--kind", choices=["note", "work", "post"], default="note")
        if name == "create":
            command.add_argument("--path", help="Relative visible .md destination; refuses overwrite")
            command.add_argument("--properties", help="JSON properties file")
        else:
            command.add_argument("--source-id", required=True)
            command.add_argument("--source", help="Private provenance JSON file")
    replace = commands.add_parser("replace")
    replace.add_argument("id")
    replace.add_argument("file", help="Complete replacement Markdown, preserving frontmatter id")
    replace.add_argument("--expected-hash", required=True)
    edit = commands.add_parser("edit", help="Exact old/new text edits on one note, optional rename; preview unless --apply")
    edit.add_argument("id", nargs="?")
    edit.add_argument("--request", help="JSON {edits:[{old,new,count}], expected_hash?, rename?:{destination}}, or - for stdin")
    edit.add_argument("--schema", action="store_true")
    edit.add_argument("--apply", action="store_true")
    tracker = commands.add_parser("tracker-summary", help="Check a job tracker's event lines and regenerate its marked stage summary")
    tracker.add_argument("id")
    tracker.add_argument("--as-of", help="Label for the summary heading; default today's Beijing date as MM-DD")
    tracker.add_argument("--apply", action="store_true")
    history = commands.add_parser("history")
    history.add_argument("id")
    history.add_argument("--revision", help="Read a specific SHA256 revision")
    restore = commands.add_parser("restore")
    restore.add_argument("id")
    restore.add_argument("revision")
    restore.add_argument("--expected-hash", required=True)
    for name in ("publish", "delete", "recover"):
        command = commands.add_parser(name)
        command.add_argument("id")
        command.add_argument("--expected-hash", required=True)
        if name == "recover":
            command.add_argument("--path", help="Optional relative destination")
    missing_delete = commands.add_parser("confirm-missing-delete", help="Explicitly confirm a native deletion using the last retained object; missing scans alone never delete")
    missing_delete.add_argument("id")
    missing_delete.add_argument("--expected-hash", required=True)
    missing_delete.add_argument("--apply", action="store_true")
    commands.add_parser("publications", help="Selected public snapshots, including withdrawal/delete intents")
    article = commands.add_parser('publish-article', help='Preview or publish one private note as an independent Post; no frontend waiting')
    article.add_argument('--schema', action='store_true', help='Return the JSON request schema without reading a Vault')
    article.add_argument('--request', help='JSON request file, or - for stdin')
    article.add_argument('--draft', metavar='NOTE_ID', help='Print a prefilled request from one private note; reads only')
    article.add_argument('--apply', action='store_true', help='Execute an explicitly authorized publication')
    article.add_argument('--client-env-file', help='Explicit private dotenv configuration; parsed as data, never executed')
    article.add_argument('--url')
    article.add_argument('--api-key-env', default='HOMEPAGE_API_KEY')
    article.add_argument('--timeout', type=float, default=20)
    article.add_argument('--allow-loopback-http', action='store_true')
    add_work = commands.add_parser('add-work', help='Preview or add Works: duplicate check, catalog row, readback; optional metadata, public card, limited sync and API check')
    add_work.add_argument('--schema', action='store_true', help='Return the JSON request schema without reading a Vault')
    add_work.add_argument('--request', help='JSON request file, or - for stdin')
    add_work.add_argument('--apply', action='store_true', help='Write the library; without it nothing changes')
    add_work.add_argument('--publish', action='store_true', help='Select the public card; only when the owner asked for it')
    add_work.add_argument('--sync', action='store_true', help='Send these Works now with a limited sync, then verify them through the API')
    add_work.add_argument('--lookup', action='store_true', help='Read-only preview that also checks the website and looks up metadata')
    add_work.add_argument('--resume-pending', action='store_true', help='With --sync, continue these Works\' unconfirmed website drafts after review')
    add_work.add_argument('--no-cover-check', action='store_true', help='Keep cover URLs without loading their first bytes')
    add_work.add_argument('--client-env-file', help='Explicit private dotenv configuration; parsed as data, never executed')
    add_work.add_argument('--url')
    add_work.add_argument('--api-key-env', default='HOMEPAGE_API_KEY')
    add_work.add_argument('--timeout', type=float, default=20)
    add_work.add_argument('--allow-loopback-http', action='store_true')
    sync = commands.add_parser("sync-plan", help="Offline plan from selected snapshots and explicit remote/baseline JSON files")
    sync.add_argument("--remote", required=True, help="Complete remote records JSON: {works: [...], posts: [...]}")
    sync.add_argument("--baseline", required=True, help="Baseline JSON keyed by library ID; use {} initially")
    sync.add_argument("--works-drafts-and-versions", action="store_true", help="Assert externally verified Works draft/version support; does not execute a write")
    online = commands.add_parser("sync", help="Explicit Payload one-shot read/plan; --apply enables selected unblocked operations")
    online.add_argument("--url", help="Explicit HTTPS origin; otherwise reads only HOMEPAGE_URL")
    online.add_argument("--api-key-env", default="HOMEPAGE_API_KEY", help="Name of environment variable holding API key; no automatic config file reads")
    online.add_argument("--allow-loopback-http", action="store_true")
    online.add_argument("--timeout", type=float, default=20)
    online.add_argument("--apply", action="store_true")
    online.add_argument("--only", action="append", metavar="ID", help="Limit all sync mutations to these library IDs; repeat for a batch")
    online.add_argument("--accept-remote", action="store_true", help="With --apply, receive one-sided remote changes into selected or unselected imported drafts; never selects publication")
    online.add_argument("--resume-pending", action="append", default=[], metavar="ID", help="Explicitly continue a reviewed discovered draft, never re-POST")
    online.add_argument("--works-drafts-and-versions", action="store_true", help="Assert externally verified backend/client capability")
    bootstrap = commands.add_parser("bootstrap", help="Preview/import existing website records as local working files; never writes to the website")
    bootstrap.add_argument("--snapshot", help="Complete JSON snapshot file containing target, works, posts, optional published variants")
    bootstrap.add_argument("--target", help="Explicit source origin for an offline snapshot")
    bootstrap.add_argument("--url", help="Explicit HTTPS origin for read-only API source; or HOMEPAGE_URL")
    bootstrap.add_argument("--api-key-env", default="HOMEPAGE_API_KEY")
    bootstrap.add_argument("--allow-loopback-http", action="store_true")
    bootstrap.add_argument("--timeout", type=float, default=20)
    bootstrap.add_argument("--apply", action="store_true", help="Import local working files/history only; never select publication or write remote")
    adopt = commands.add_parser("adopt", help="Verify selected library snapshots against existing published records; --apply stores local baselines only")
    adopt.add_argument("ids", nargs="+", help="Explicit library IDs to adopt; other records are untouched")
    adopt.add_argument("--url", help="Explicit HTTPS origin; otherwise HOMEPAGE_URL")
    adopt.add_argument("--api-key-env", default="HOMEPAGE_API_KEY")
    adopt.add_argument("--allow-loopback-http", action="store_true")
    adopt.add_argument("--timeout", type=float, default=20)
    adopt.add_argument("--apply", action="store_true", help="Save verified local baselines; never publishes or writes the website")
    mapping = commands.add_parser("map-imported", help="Observe original bootstrap private/draft records; --apply stores local imported-draft mappings only")
    mapping.add_argument("ids", nargs="+", help="Explicit imported library IDs")
    mapping.add_argument("--url", help="Explicit HTTPS origin; otherwise HOMEPAGE_URL")
    mapping.add_argument("--api-key-env", default="HOMEPAGE_API_KEY")
    mapping.add_argument("--allow-loopback-http", action="store_true")
    mapping.add_argument("--timeout", type=float, default=20)
    mapping.add_argument("--apply", action="store_true", help="Save verified draft mapping receipts; never select or publish content")
    relations = commands.add_parser("relations", help="Preview or refresh Work/Post backlinks without publication")
    relations.add_argument("--apply", action="store_true")
    for name in ("sync-review", "sync-resolve", "lifecycle-review", "lifecycle-resolve"):
        command = commands.add_parser(name, help="Review or explicitly resolve working-draft/lifecycle conflicts; never publish")
        if name in {"sync-resolve", "lifecycle-resolve"}:
            command.add_argument("id")
            command.add_argument("--expected-hash", required=True)
            command.add_argument("--expected-remote-version", required=True)
            command.add_argument("--expected-review-token", required=True)
            command.add_argument("--apply", action="store_true")
            if name == "sync-resolve":
                command.add_argument("--resolutions", required=True, help="JSON file mapping field names to local/remote/base or {present,value}")
            else:
                command.add_argument("--decision", choices=["delete", "restore"], required=True)
        else:
            command.add_argument("ids", nargs="*")
            if name == "sync-review":
                command.add_argument("--include-values", action="store_true", help="Explicitly include private draft field values")
        command.add_argument("--url")
        command.add_argument("--api-key-env", default="HOMEPAGE_API_KEY")
        command.add_argument("--allow-loopback-http", action="store_true")
        command.add_argument("--timeout", type=float, default=20)
    return result


def dispatch(arguments):
    if arguments.command in {'organize', 'move', 'merge'}:
        from .organize import REQUEST_SCHEMA, organize
        if arguments.schema:
            if arguments.apply or arguments.request or arguments.expected_token:
                raise LibraryError('--schema cannot be combined with an operation')
            return REQUEST_SCHEMA
        if not arguments.request:
            raise LibraryError('Organization requires --request or --schema')
        return organize(Library(arguments.vault), json.loads(_read(arguments.request)),
                        apply=arguments.apply, expected_token=arguments.expected_token,
                        operation=None if arguments.command == 'organize' else arguments.command)
    if arguments.command == 'cover-source':
        from .source_coverage import REQUEST_SCHEMA, cover_source
        if arguments.schema:
            if arguments.id or arguments.source or arguments.apply or arguments.expected_token:
                raise LibraryError('--schema cannot be combined with an operation')
            return REQUEST_SCHEMA
        if not arguments.id or not arguments.source or not arguments.expected_hash:
            raise LibraryError('cover-source requires an id, --source and --expected-hash, or --schema')
        return cover_source(Library(arguments.vault), arguments.id, json.loads(_read(arguments.source)),
                            expected_hash=arguments.expected_hash, apply=arguments.apply,
                            expected_token=arguments.expected_token)
    if arguments.command == 'navigation':
        from .navigation import refresh_navigation
        if arguments.apply and not arguments.expected_token:
            raise LibraryError('Navigation apply requires a current preview token')
        return refresh_navigation(Library(arguments.vault), apply=arguments.apply,
                                  expected_token=arguments.expected_token, scopes=arguments.scope)
    if arguments.command == 'publish-article':
        from .article_publish import REQUEST_SCHEMA, publish_article, client_settings
        if arguments.schema:
            if arguments.apply or arguments.request:
                raise LibraryError('--schema cannot be combined with a request or apply')
            return REQUEST_SCHEMA
        if arguments.draft:
            if arguments.apply or arguments.request:
                raise LibraryError('--draft cannot be combined with a request or apply')
            from .article_publish import draft_request
            return draft_request(Library(arguments.vault), arguments.draft)
        if not arguments.request:
            raise LibraryError('publish-article requires --request, --draft or --schema')
        request = json.loads(_read(arguments.request))
        client = None
        if arguments.apply:
            from .transport import PayloadClient
            url, key = client_settings(arguments.client_env_file, url=arguments.url, api_key_env=arguments.api_key_env)
            client = PayloadClient(url, key, arguments.timeout, allow_loopback_http=arguments.allow_loopback_http)
        return publish_article(Library(arguments.vault), request, client=client, apply=arguments.apply)
    if arguments.command == 'add-work':
        from .add_work import REQUEST_SCHEMA, add_works, check_cover
        if arguments.schema:
            if arguments.apply or arguments.request:
                raise LibraryError('--schema cannot be combined with a request or apply')
            return REQUEST_SCHEMA
        if not arguments.request:
            raise LibraryError('add-work requires --request or --schema')
        request = json.loads(_read(arguments.request))
        client = None
        if arguments.sync or arguments.lookup or arguments.client_env_file or arguments.url:
            from .article_publish import client_settings
            from .transport import PayloadClient
            url, key = client_settings(arguments.client_env_file, url=arguments.url, api_key_env=arguments.api_key_env)
            client = PayloadClient(url, key, arguments.timeout, allow_loopback_http=arguments.allow_loopback_http)
        return add_works(Library(arguments.vault), request, apply=arguments.apply, publish=arguments.publish,
                         sync=arguments.sync, lookup=arguments.lookup, resume_pending=arguments.resume_pending,
                         client=client,
                         cover_checker=None if arguments.no_cover_check else check_cover)
    if arguments.command == 'edit':
        from .note_edit import REQUEST_SCHEMA, edit_note
        if arguments.schema:
            return REQUEST_SCHEMA
        if not arguments.id or not arguments.request:
            raise LibraryError('edit requires an id and --request, or --schema')
        return edit_note(Library(arguments.vault), arguments.id, json.loads(_read(arguments.request)),
                         apply=arguments.apply)
    if arguments.command == 'tracker-summary':
        from datetime import datetime, timedelta, timezone
        from .job_tracker import tracker_summary
        as_of = arguments.as_of or datetime.now(timezone(timedelta(hours=8))).strftime('%m-%d')
        return tracker_summary(Library(arguments.vault), arguments.id, as_of=as_of, apply=arguments.apply)
    if arguments.command == "init":
        library = Library.initialize(arguments.vault)
        return {"initialized": True, "vault": str(library.vault)}
    library = Library(arguments.vault)
    action = arguments.command
    if action == 'search':
        from .note_queries import search_notes
        return search_notes(library, arguments.query, kind=arguments.kind, folder=arguments.folder,
                            limit=arguments.limit, offset=arguments.offset)
    if action == 'check':
        from .checks import check_notes
        return check_notes(library, ids=arguments.ids, kind=arguments.kind, folder=arguments.folder,
                           rules_path=arguments.rules, limit=arguments.limit)
    if action == 'revision-diff':
        from .revision_diff import revision_diff
        return revision_diff(library, arguments.id, from_revision=arguments.from_revision,
                             to_revision=arguments.to_revision, limit=arguments.limit)
    if action == 'time-report':
        from .time_report import time_report
        return time_report(library, dates=arguments.dates, days=arguments.days, apply=arguments.apply,
                           create_missing=arguments.create_missing, include_running=arguments.include_running)
    if action == 'sources':
        from .note_queries import note_sources
        return note_sources(library, arguments.id)
    if action == 'source-messages':
        from .note_queries import source_messages
        return source_messages(library, arguments.id, workbench=arguments.workbench,
            job_id=arguments.job_id, role=arguments.role, offset=arguments.offset,
            limit=arguments.limit, max_chars=arguments.max_chars, text_offset=arguments.text_offset)
    if action == "relations":
        from .relations import refresh_relations
        return refresh_relations(library, apply=arguments.apply)
    if action in {"sync-review", "sync-resolve", "lifecycle-review", "lifecycle-resolve"}:
        from .transport import PayloadClient
        url = arguments.url or os.environ.get("HOMEPAGE_URL")
        key = os.environ.get(arguments.api_key_env)
        if not url or not key:
            raise LibraryError(f"{action} requires an explicit URL and named API-key environment variable")
        client = PayloadClient(url, key, arguments.timeout, allow_loopback_http=arguments.allow_loopback_http)
        if action == "sync-review":
            from .transport import review_sync
            return review_sync(library, client, arguments.ids or None, include_values=arguments.include_values)
        if action == "lifecycle-review":
            from .lifecycle import review_lifecycle
            return review_lifecycle(library, client, arguments.ids or None)
        guards = {"expected_hash": arguments.expected_hash,
                  "expected_remote_version": arguments.expected_remote_version,
                  "expected_review_token": arguments.expected_review_token, "apply": arguments.apply}
        if action == "sync-resolve":
            from .transport import resolve_sync
            return resolve_sync(library, client, arguments.id, json.loads(_read(arguments.resolutions)), **guards)
        from .lifecycle import resolve_lifecycle
        return resolve_lifecycle(library, client, arguments.id, arguments.decision, **guards)
    if action == "list":
        return library.list_notes(arguments.query)
    if action in {"get", "unpublish", "publication"}:
        return getattr(library, action)(arguments.id)
    if action == 'prepare-work-review':
        from .work_review import prepare_work_review
        return prepare_work_review(library, arguments.id, arguments.expected_hash,
            expected_post_hash=arguments.expected_post_hash, expected_token=arguments.expected_token,
            apply=arguments.apply)
    if action in {"register", "track-existing"}:
        return library.register(arguments.path, title=arguments.title, kind=arguments.kind,
                                apply=arguments.apply, expected_hash=arguments.expected_hash)
    if action == "restore-original":
        return library.restore_original(arguments.id, expected_hash=arguments.expected_hash)
    if action == "create":
        return library.create(_read(arguments.file), title=arguments.title, kind=arguments.kind,
                              properties=json.loads(_read(arguments.properties)) if arguments.properties else None,
                              path=arguments.path)
    if action == "import":
        return library.import_note(_read(arguments.file), source_id=arguments.source_id,
                                   title=arguments.title, kind=arguments.kind,
                                   source=json.loads(_read(arguments.source)) if arguments.source else None)
    if action == "replace":
        return library.replace(arguments.id, _read(arguments.file), expected_hash=arguments.expected_hash)
    if action == "history":
        if arguments.revision:
            return {"id": arguments.id, "sha256": arguments.revision,
                    "markdown": library.history_markdown(arguments.id, arguments.revision)}
        return library.history(arguments.id)
    if action == "restore":
        return library.restore(arguments.id, arguments.revision, expected_hash=arguments.expected_hash)
    if action in {"publish", "delete"}:
        return getattr(library, action)(arguments.id, expected_hash=arguments.expected_hash)
    if action == "recover":
        return library.recover(arguments.id, path=arguments.path, expected_hash=arguments.expected_hash)
    if action == "confirm-missing-delete":
        return library.confirm_missing_delete(arguments.id, expected_hash=arguments.expected_hash, apply=arguments.apply)
    if action == "publications":
        return library.publications()
    if action == "sync-plan":
        from .sync import plan_sync
        return plan_sync(library.publications(), json.loads(_read(arguments.baseline)),
                         json.loads(_read(arguments.remote)),
                         capabilities={"works_drafts_and_versions": arguments.works_drafts_and_versions})
    if action == "sync":
        from .transport import PayloadClient
        from .catalog_sync import sync_catalog as sync_once
        url = arguments.url or os.environ.get("HOMEPAGE_URL")
        key = os.environ.get(arguments.api_key_env)
        if not url or not key:
            raise LibraryError("sync requires --url or HOMEPAGE_URL and the named API-key environment variable")
        client = PayloadClient(url, key, arguments.timeout, allow_loopback_http=arguments.allow_loopback_http)
        return sync_once(library, client, apply=arguments.apply,
                         works_drafts_and_versions=arguments.works_drafts_and_versions,
                         accept_remote=arguments.accept_remote, resume_pending=arguments.resume_pending,
                         only_ids=arguments.only)
    if action == "bootstrap":
        from .bootstrap import bootstrap
        if arguments.snapshot:
            if arguments.url:
                raise LibraryError("bootstrap accepts a snapshot or configured API source, not both")
            return bootstrap(library, snapshot=json.loads(_read(arguments.snapshot)), target=arguments.target, apply=arguments.apply)
        from .transport import PayloadClient
        url = arguments.url or os.environ.get("HOMEPAGE_URL")
        key = os.environ.get(arguments.api_key_env)
        if not url or not key:
            raise LibraryError("bootstrap requires --snapshot or an explicit URL and named API-key environment variable")
        client = PayloadClient(url, key, arguments.timeout, allow_loopback_http=arguments.allow_loopback_http)
        return bootstrap(library, client=client, target=arguments.target, apply=arguments.apply)
    if action in {"adopt", "map-imported"}:
        from .transport import PayloadClient, adopt_existing, map_imported
        url = arguments.url or os.environ.get("HOMEPAGE_URL")
        key = os.environ.get(arguments.api_key_env)
        if not url or not key:
            raise LibraryError(f"{action} requires --url or HOMEPAGE_URL and the named API-key environment variable")
        client = PayloadClient(url, key, arguments.timeout, allow_loopback_http=arguments.allow_loopback_http)
        operation = adopt_existing if action == "adopt" else map_imported
        return operation(library, client, arguments.ids, apply=arguments.apply)
    raise LibraryError(f"Unknown command: {action}")


def main(argv=None):
    arguments = parser().parse_args(argv)
    try:
        output = dispatch(arguments)
        print(json.dumps(output, ensure_ascii=False, allow_nan=False))
        if arguments.command == 'add-work' and output.get('status') in {'blocked', 'needs_review'}:
            return 2
        if arguments.command == 'publish-article' and output.get('status') == 'needs_review':
            return 2
        if arguments.command == 'tracker-summary' and output.get('status') == 'needs_review':
            return 2
        if arguments.command == 'check' and not output['clean']:
            return 2
        if arguments.command in {'organize', 'move', 'merge', 'navigation', 'cover-source'} and (
                output.get('status') == 'needs_review' or output.get('state') == 'needs_review'):
            return 2
        return 0
    except (LibraryError, OSError, ValueError, TypeError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
