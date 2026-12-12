"""A bounded working memory derived from the exact paid branch."""

from copy import deepcopy
from hashlib import sha256
import json
import re

from .models import Order
from .services.story_lineage import resolved_parent, saved_series


SNAPSHOT_KEY = 'series_memory_v1'
PROMPT_LIMIT = 2800
ARCHIVE_STEPS = 12
RECALL_STEPS = 48
SLOTS = {'open': 8, 'skills': 6, 'friends': 6, 'closed': 6, 'events': 5,
         'places': 4, 'objects': 4, 'rules': 3}
QUESTION_ID = re.compile(r'q-[0-9a-f]{16}')
WORDS = re.compile(r'[^\W\d_]+', re.UNICODE)
RETURN_WISH = re.compile(r'\b(?:снова|вновь|опять|верн\w*|возврат\w*|вспомн\w*|знаком\w*|прежн\w*|давн\w*)\b')
RUSSIAN_ENDINGS = re.compile(r'(?:ыми|ими|ого|его|ому|ему|ами|ями|ая|яя|ую|юю|ой|ей|ый|ий|ые|ие|ых|их|ым|им|ою|ею|ом|ем|ов|ев|ах|ях|ам|ям|а|я|у|ю|ы|и|е|о|ь)$')
COMMON_NAMES = {'пусть', 'хочу', 'хотим', 'пожалуйста', 'можно', 'добавь', 'верните', 'верни', 'попросим',
                'снова', 'вновь', 'сказка', 'книга', 'сова', 'лиса', 'друг', 'ключ', 'карта'}


def _text(value):
    return ' '.join(value.split()) if isinstance(value, str) else ''


def _short(value, limit):
    text = _text(value)
    return text if len(text) <= limit else text[:limit - 1] + '…'


def _rows(value):
    return value[:20] if isinstance(value, list) else []


def empty():
    return {'world': '', 'partial': False, 'closed_ids': [], **{key: [] for key in SLOTS}}


def _remember(state, group, item, key):
    rows = state[group]
    matching = next((i for i, row in enumerate(rows) if key(row) == key(item)), None)
    if matching is not None:
        return
    rows.append(item)
    if len(rows) > SLOTS[group]:
        # Keep one founding fact (or the oldest outstanding promise), plus recent facts.
        del rows[1]


def advance(prior, story, purpose=None):
    """Add only this manuscript's public fictional facts. No customer form is copied."""
    state = deepcopy(prior)
    episode = story.episode_number
    memory = story.memory if isinstance(story.memory, dict) else {}
    world = memory.get('world_state')
    world = world if isinstance(world, dict) else {}
    changes = memory.get('series_changes')
    changes = changes if isinstance(changes, dict) else {}
    body = _text(story.story_text).casefold()
    state.pop('last_hook_id', None)
    if not state['world']:
        state['world'] = _short(memory.get('world_name'), 80)

    def evidence(item):
        if not isinstance(item, dict):
            return ''
        quote = _text(item.get('evidence'))
        return quote if 6 <= len(quote) <= 150 and len(quote.split()) >= 2 and quote.casefold() in body else ''

    for item in _rows(changes.get('closed')):
        quote = evidence(item)
        if not quote:
            continue
        opened = next((row for row in state['open'] if row['id'] == item.get('id')), None)
        if opened is None:
            continue
        state['open'].remove(opened)
        closed = {**opened, 'answered_in': episode, 'evidence': quote}
        _remember(state, 'closed', closed, lambda row: row['id'])
        state['closed_ids'] = (state['closed_ids'] + [opened['id']])[-64:]

    hook = _text(story.next_hook)
    for value in [*_rows(memory.get('open_threads')), hook]:
        label = _text(value)
        if not label:
            continue
        key = 'q-' + sha256(label.casefold().encode()).hexdigest()[:16]
        if key in state['closed_ids'] or any(row['id'] == key for row in state['closed']):
            continue
        _remember(state, 'open', {'id': key, 'episode': episode, 'text': _short(label, 160)},
                  lambda row: row['id'])
        # The immediate printed hook must be available to the writer with its ID.
        if hook and label == hook:
            state['last_hook_id'] = key

    for item in _rows(changes.get('skills')):
        quote = evidence(item)
        name = _short(item.get('name'), 60) if isinstance(item, dict) else ''
        if not (name and quote):
            continue
        record = {'episode': episode, 'text': name, 'evidence': quote}
        if purpose:
            record['purpose'] = _short(purpose, 32)
        _remember(state, 'skills', record, lambda row: (row['text'].casefold(), row['evidence'].casefold()))

    groups = {'friends': memory.get('allies'), 'places': world.get('locations'), 'objects': world.get('artifacts'),
              'rules': world.get('rules'), 'events': [*_rows(world.get('resolved')), *_rows(story.recap)]}
    for group, values in groups.items():
        for value in _rows(values):
            label = _short(value, 120)
            if label:
                _remember(state, group, {'episode': episode, 'text': label}, lambda row: row['text'].casefold())
    return state


def pack(state, story, root_order_id):
    return {'version': 1, 'story_id': story.id, 'child_id': story.child_id, 'root_order_id': root_order_id,
            'state': state}


def _checkpoint(story, root_order_id):
    snapshot = (story.memory or {}).get(SNAPSHOT_KEY) if isinstance(story.memory, dict) else None
    if not isinstance(snapshot, dict):
        return None
    ids = (snapshot.get('version'), snapshot.get('story_id'), snapshot.get('child_id'), snapshot.get('root_order_id'))
    if ids != (1, story.id, story.child_id, root_order_id):
        return None
    state = snapshot.get('state')
    if (not isinstance(state, dict) or type(state.get('partial')) is not bool
            or not isinstance(state.get('world'), str) or len(state['world']) > 80
            or set(state) - (set(SLOTS) | {'world', 'partial', 'closed_ids', 'last_hook_id'})):
        return None
    for group, limit in SLOTS.items():
        rows = state.get(group)
        if not isinstance(rows, list) or len(rows) > limit:
            return None
        for row in rows:
            if (not isinstance(row, dict) or set(row) - {'text', 'id', 'episode', 'purpose', 'evidence', 'answered_in'}
                    or any(not isinstance(v, (str, int)) or isinstance(v, str) and len(v) > 160 for v in row.values())
                    or not isinstance(row.get('text'), str)
                    or type(row.get('episode')) is not int):
                return None
            if group in ('open', 'closed') and not QUESTION_ID.fullmatch(str(row.get('id', ''))):
                return None
            if group in ('skills', 'closed') and not isinstance(row.get('evidence'), str):
                return None
    last = state.get('last_hook_id')
    if last is not None and (not isinstance(last, str) or last not in {row['id'] for row in state['open']}):
        return None
    if (not isinstance(state.get('closed_ids'), list) or len(state['closed_ids']) > 64
            or any(not isinstance(key, str) or not QUESTION_ID.fullmatch(key) for key in state['closed_ids'])):
        return None
    return state


def load_branch(db, payload, child_id, root_order_id, parent):
    state = empty()
    missing = []
    seen = set()
    while parent is not None:
        checkpoint = _checkpoint(parent, root_order_id)
        if checkpoint is not None:
            state = checkpoint
            break
        if parent.id in seen:
            state['partial'] = True
            break
        seen.add(parent.id)
        order = db.get(Order, parent.order_id)
        snapshot = (order.meta or {}).get('questionnaire_v1') if order else None
        purpose = snapshot.get('purpose') if isinstance(snapshot, dict) else None
        try:
            lineage = saved_series(order) if order else None
            if (lineage['root_order_id'] if lineage else parent.order_id) != root_order_id:
                state['partial'] = True
                break
            missing.append((parent, purpose))
            if not lineage:
                state['partial'] = True
                break
            if len(missing) == ARCHIVE_STEPS and lineage['mode'] == 'continue':
                state['partial'] = True
                break
            earlier = resolved_parent(db, payload, child_id, lineage)
        except ValueError:
            # This book itself was verified. No guessing past a missing or invalid older link.
            state['partial'] = True
            break
        if earlier and earlier.episode_number >= parent.episode_number:
            state['partial'] = True
            break
        parent = earlier
    for story, purpose in reversed(missing):
        state = advance(state, story, purpose)
    return state


def _stem(word):
    value = word.casefold().replace('ё', 'е')
    stem = RUSSIAN_ENDINGS.sub('', value) if len(value) >= 3 else value
    return stem if len(stem) >= 2 else value


def _wished_names(note, child_name):
    if not isinstance(note, str) or not RETURN_WISH.search(note.casefold().replace('ё', 'е')):
        return None
    words = WORDS.findall(note[:4000])
    if not words:
        return None
    ignored = {_stem(word) for word in COMMON_NAMES | set(WORDS.findall(child_name or ''))}
    proper = {_stem(word) for word in words if word[0].isupper()} - ignored
    quoted = re.findall('[«„"]([^»“"\n]{2,75})[»“"]', note[:4000])
    phrases = [{_stem(word) for word in WORDS.findall(value)} for value in quoted[:3]]
    return [_stem(word) for word in words], proper, [phrase for phrase in phrases if phrase]


def _excerpt(sentence, matched, sequence=()):
    text = _text(sentence)
    if len(text) <= 155:
        return text
    tokens = list(WORDS.finditer(text))
    stems = [_stem(word.group()) for word in tokens]
    offsets = [i for i in range(len(stems)) if sequence and stems[i:i + len(sequence)] == sequence]
    anchor = (tokens[offsets[0]].start() if offsets else
              next((word.start() for word, stem in zip(tokens, stems) if stem in matched), 0))
    start = min(max(0, anchor - 45), len(text) - 150)
    return ('…' if start else '') + text[start:start + 150] + ('…' if start + 150 < len(text) else '')


def _find_mention(story, wish):
    wanted_words, proper, quoted = wish
    wanted = set(wanted_words)
    memory = story.memory if isinstance(story.memory, dict) else {}
    world = memory.get('world_state')
    props = world.get('artifacts') if isinstance(world, dict) else None
    labels = []
    for kind, entries in [('friend', memory.get('allies')), ('object', props)]:
        for entry in _rows(entries):
            name = _short(entry, 100)
            words = WORDS.findall(name)
            sequence = [_stem(word) for word in words]
            keys = set(sequence)
            named = {_stem(word) for word in words if word[0].isupper()}
            if not keys:
                continue
            exact = (len(keys) > 1 and any(wanted_words[i:i + len(sequence)] == sequence
                                           for i in range(len(wanted_words))))
            if exact or (named & proper):
                labels.append((kind, name, sequence, exact))
    # For older books without a cast list only match an explicit name or quoted phrase.
    if not labels and not proper and not quoted:
        return []
    source = {'episode': story.episode_number, 'title': _short(story.title, 70)}
    sentences = re.split(r'(?<=[.!?…])\s+|\n+', story.story_text or '')
    found = []
    for kind, label, sequence, exact in labels:
        keys = set(sequence)
        best = ''
        confirmed_words = False
        for sentence in sentences:
            sentence_words = [_stem(word) for word in WORDS.findall(sentence)]
            words = set(sentence_words)
            if keys <= words or (keys & proper & words):
                best = _excerpt(sentence, keys & words)
                if any(sentence_words[i:i + len(sequence)] == sequence for i in range(len(sentence_words))):
                    confirmed_words = True
                    best = _excerpt(sentence, keys, sequence)
                    break
        found.append((exact and confirmed_words, {**source, 'kind': kind, 'name': label, 'quote': best}))
    if found:
        return found
    for sentence in sentences:
        words = {_stem(word) for word in WORDS.findall(sentence)}
        if proper & words or any(phrase <= words for phrase in quoted):
            return [(False, {**source, 'kind': 'passage', 'quote': _excerpt(sentence, wanted & words)})]
    return []


def requested_history(db, payload, child_id, root_order_id, parent, note, child_name):
    wish = _wished_names(note, child_name)
    if not wish or parent is None:
        return None
    facts = []
    seen = set()
    complete = False
    earliest = parent.episode_number
    while parent is not None and parent.id not in seen and len(seen) < RECALL_STEPS:
        seen.add(parent.id)
        order = db.get(Order, parent.order_id)
        try:
            lineage = saved_series(order) if order else None
            if (lineage['root_order_id'] if lineage else parent.order_id) != root_order_id:
                break
            earliest = parent.episode_number
            matches = _find_mention(parent, wish)
            exact = [fact for verified, fact in matches if verified]
            if exact:
                return {'status': 'found' if len(exact) == 1 else 'ambiguous', 'facts': exact[:2]}
            for _, fact in matches:
                if fact not in facts and len(facts) < 2:
                    facts.append(fact)
            if not lineage:
                break
            if lineage['mode'] == 'new':
                complete = True
                break
            if len(seen) == RECALL_STEPS:
                break
            earlier = resolved_parent(db, payload, child_id, lineage)
        except ValueError:
            break
        if not earlier or earlier.episode_number >= parent.episode_number:
            break
        parent = earlier
    if facts:
        return {'status': 'possible', 'facts': facts, 'earliest_checked': earliest}
    return {'status': 'not_found' if complete else 'partial', 'earliest_checked': earliest}


def prompt_notes(state, purpose, recall=None):
    """Give each category a chance before spending the remaining space on recent details."""
    if not state:
        return ''
    def encode(value):
        return json.dumps(value, ensure_ascii=False, separators=(',', ':'))
    notes = {'world': state['world'], 'partial': bool(state.get('partial'))}
    if state.get('last_hook_id'):
        notes['printed_hook_id'] = state['last_hook_id']
    if recall:
        notes['requested'] = recall
        if len(encode(notes)) > PROMPT_LIMIT:
            notes['requested'] = {'status': 'partial'}
    ordered = {}
    for key in SLOTS:
        rows = state[key]
        if key == 'friends':
            rows = rows[:1] + rows[1:][::-1]
        elif key == 'open':
            rows = sorted(rows, key=lambda r: (r['id'] != state.get('last_hook_id'), r['episode']))
        elif key == 'skills':
            rows = sorted(rows, key=lambda r: (r.get('purpose') != purpose, -r['episode']))
        else:
            rows = list(reversed(rows))
        ordered[key] = rows
    for i in range(max(SLOTS.values())):
        for group, rows in ordered.items():
            if i >= len(rows):
                continue
            row = {k: v for k, v in rows[i].items() if k != 'purpose'}
            updated = {**notes, group: [*notes.get(group, []), row]}
            if len(encode(updated)) <= PROMPT_LIMIT:
                notes = updated
    return encode(notes)


def selected_text(words):
    """Retain the ending verbatim when an oversized archival source must be excerpted."""
    body = words.get('story_text')
    if body is None:
        body = '\n\n'.join(chapter['title'] + '\n' + '\n\n'.join(chapter['paragraphs'])
                            for chapter in words.get('chapters', []))
    if len(body) > 9000:
        body = body[:900] + '\n[…]\n' + body[-7900:]
    hook = words['next_hook']
    if len(hook) > 1000:
        hook = hook[:400] + ' […] ' + hook[-550:]
    return json.dumps({'title': words['title'][:255], 'story_text': body, 'next_hook': hook},
                      ensure_ascii=False)


def immediate_notes(memory, recap):
    def labels(items):
        return [_short(item, 120) for item in _rows(items)[:4] if isinstance(item, str)]

    memory = memory if isinstance(memory, dict) else {}
    world = memory.get('world_state')
    world = world if isinstance(world, dict) else {}
    canon = {'world_name': _short(memory.get('world_name'), 80),
             'world_state': {k: labels(world[k]) for k in ('locations', 'artifacts', 'resolved') if k in world},
             'allies': labels(memory.get('allies')), 'open_threads': labels(memory.get('open_threads'))}
    traits = memory.get('character_traits')
    if isinstance(traits, dict):
        canon['character_traits'] = {}
        for name, trait in traits.items():
            if len(canon['character_traits']) == 4:
                break
            if isinstance(name, str) and type(trait) in (str, int, bool):
                canon['character_traits'][_short(name, 40)] = _short(str(trait), 60)
    if type(memory.get('character_level')) is int:
        canon['character_level'] = memory['character_level']
    return json.dumps(canon, ensure_ascii=False), json.dumps(labels(recap), ensure_ascii=False)
