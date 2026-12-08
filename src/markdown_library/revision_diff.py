"""Sentence-level comparison of two revisions of one note.  It never changes notes.

Made for learning from the owner's edits: give the revision an assistant wrote
and the revision after the owner changed it, and read which sentences were
kept, reworded, deleted or added.  Each changed group says whether only
punctuation or spacing differs, so tone and wording changes stand out from
mechanical ones.  ``similarity`` (shared characters over both bodies, from the
sentence alignment) gives a rough size of the edit; it falls as the owner
rewrites more.  Sentences that repeat many times verbatim make the alignment
slow and arbitrary; ordinary prose does not.

Like ``get`` and ``history`` it goes through the library, which records edits
made outside it (for example in Obsidian) as it scans; it writes nothing else.
Nothing here judges style: turning a difference into a preference is left to
the person and the agent reading the result.
"""
import difflib
import re

from .core import LibraryError, _split

_CLOSE = '”’」』）)'
_BREAK = re.compile(
    rf'(?<=[。！？!?；;…])(?![。！？!?；;…~～{_CLOSE}])'           # after a sentence mark
    rf'|(?<=[~～])(?![。！？!?；;…~～{_CLOSE}0-9０-９])'            # after a tilde, but not in 3~5
    rf'|(?<=[。！？!?…~～][{_CLOSE}])(?![。！？!?；;…~～{_CLOSE}])'  # after one closing quote
    rf'|(?<=[。！？!?…~～][{_CLOSE}][{_CLOSE}])(?![。！？!?；;…~～{_CLOSE}])'  # after two
    r'|(?<=[.!?])\s+(?=\S)')                                        # English: mark then space
# Characters ignored when deciding that only punctuation changed.  Signs that change meaning
# (minus, comparison) are kept.
_PUNCTUATION = re.compile(r'[\s，,。．.！!？?；;：:、~～…—“”‘’"\'「」『』（）()\[\]【】《》*_`#]+')
CURRENT = 'current'


def sentences(markdown):
    """Body sentences in order: paragraphs split after sentence-ending marks; headings and list items stay whole."""
    try:
        body = _split(markdown)[1]
    except Exception:
        body = markdown
    units = []
    for line in body.split('\n'):
        text = line.strip()
        if not text:
            continue
        if re.match(r'(#{1,6}\s|[-*+]\s|\d+[.)]\s|>|\|)', text):
            units.append(text)
            continue
        units.extend(part.strip() for part in _BREAK.split(text) if part.strip())
    return units


def _bare(text):
    return _PUNCTUATION.sub('', text)


def compare(before, after, *, limit=200):
    """Changed sentence groups between two Markdown texts, plus summary counts."""
    left, right = sentences(before), sentences(after)
    if left == right:
        return {'sentences_before': len(left), 'sentences_after': len(right), 'similarity': 1.0,
                'counts': {'unchanged': len(left), 'replaced': 0, 'deleted': 0, 'inserted': 0, 'punctuation_only': 0},
                'changes': [], 'truncated': False}
    matcher = difflib.SequenceMatcher(None, left, right, autojunk=False)
    changes, counts = [], {'unchanged': 0, 'replaced': 0, 'deleted': 0, 'inserted': 0, 'punctuation_only': 0}
    matched = 0.0  # characters shared, counted on both sides, for the overall similarity
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == 'equal':
            counts['unchanged'] += i2 - i1
            matched += 2 * sum(len(sentence) for sentence in left[i1:i2])
            continue
        old, new = left[i1:i2], right[j1:j2]
        kind = {'replace': 'replaced', 'delete': 'deleted', 'insert': 'inserted'}[tag]
        # Equal-length replacements are compared sentence by sentence, so a punctuation-only
        # change is not hidden inside a group that also rewords its neighbour.
        pairs = [([a], [b]) for a, b in zip(old, new)] if kind == 'replaced' and len(old) == len(new) else [(old, new)]
        for part_old, part_new in pairs:
            counts[kind] += 1
            group = {'kind': kind, 'before': part_old, 'after': part_new}
            if kind == 'replaced':
                joined_old, joined_new = ''.join(part_old), ''.join(part_new)
                group['punctuation_only'] = _bare(joined_old) == _bare(joined_new)
                ratio = difflib.SequenceMatcher(None, joined_old, joined_new, autojunk=False).ratio()
                group['ratio'] = round(ratio, 3)
                matched += ratio * (len(joined_old) + len(joined_new))
                counts['punctuation_only'] += group['punctuation_only']
            changes.append(group)
    total = len(changes)
    changes = changes[:limit]
    size = sum(map(len, left)) + sum(map(len, right))
    body_ratio = matched / size if size else 1.0
    return {'sentences_before': len(left), 'sentences_after': len(right), 'similarity': round(body_ratio, 3),
            'counts': counts, 'changes': changes, 'truncated': total > len(changes)}


def _resolve(library, note_id, revision):
    if revision in (None, '', CURRENT):
        current = library.get(note_id)
        return current['sha256'], current['markdown']
    if not re.fullmatch(r'[0-9a-f]{8,64}', revision):
        raise LibraryError('Revision must be a SHA256 (or a unique prefix of at least 8 characters) or "current"')
    matches = [row['sha256'] for row in library.history(note_id) if row['sha256'].startswith(revision)]
    if len(set(matches)) != 1:
        raise LibraryError(f'Revision {revision} does not name exactly one recorded version')
    return matches[0], library.history_markdown(note_id, matches[0])


def revision_diff(library, note_id, *, from_revision, to_revision=CURRENT, limit=200):
    """Compare two recorded revisions (or one and the current draft) of one note."""
    if not 1 <= limit <= 1000:
        raise LibraryError('limit must be 1..1000')
    old_sha, old = _resolve(library, note_id, from_revision)
    new_sha, new = _resolve(library, note_id, to_revision)
    return {'id': note_id, 'from': old_sha, 'to': new_sha, **compare(old, new, limit=limit)}
