"""Long-running fictional series through checkout, paid generation and the writing prompt."""

import json
from types import SimpleNamespace

import pytest
from sqlalchemy.orm import Session

from backend.app import series_memory
from backend.app.models import Order
from backend.app.services import story_lineage, story_service, text_service
from backend.app.services.telegram_checkout import create_telegram_invoice
from test_series_explicit import manuscripts, publish
from test_telegram_checkout import checkout_engine, checkout_postgres


FIRST = {'external_user_id': 'fictional-memory-a', 'story_mode': 'new', 'child_name': 'Мира',
         'age': 7, 'gender': 'female', 'style': 'adventure', 'purpose': 'friendship', 'image_style': 'ink'}


def follow(book):
    return {'external_user_id': FIRST['external_user_id'], 'story_mode': 'continue', 'source_story_id': book.id}


@pytest.fixture
def author(monkeypatch, manuscripts):
    calls = []
    drafts = []

    def write(inputs, *, archetype):
        notes = json.loads(inputs['series_notes']) if inputs.get('series_notes') else {}
        calls.append((notes, text_service._prompt(inputs, archetype)))
        draft = drafts.pop(0)
        action = draft['action']
        old = {row['text']: row['id'] for row in notes.get('open', [])}
        changes = {'skills': [{'name': name, 'evidence': quote} for name, quote in draft.get('skills', [])],
                   'closed': [{'id': old.get(question, 'not-from-this-branch'), 'evidence': quote}
                              for question, quote in draft.get('close', [])]}
        chapters = '\n\n'.join(f'Глава {n}. {name}\n\n{scene}' for n, name, scene in [
            ('первая', 'У окна', 'Мира вышла на крыльцо.'),
            ('вторая', 'Зов', draft.get('setup', 'В саду кто-то зашуршал.')),
            ('третья', 'Решение', action), ('четвёртая', 'Домой', draft['outcome']),
        ])
        return {'title': draft['title'], 'story_text': chapters, 'next_hook': draft['hook'],
                'recap': [action], 'image_prompts': ['cover', 'one', 'two', 'three', 'four'],
                'memory': {'world_name': draft.get('world', ''),
                           'world_state': {'resolved': [draft['outcome']]},
                           'allies': draft.get('friends', []), 'open_threads': draft.get('open', []),
                           'series_changes': changes}}

    monkeypatch.setattr(story_service, 'generate_story_payload', text_service.generate_story_payload)
    monkeypatch.setattr(text_service.settings, 'text_provider', 'openrouter')
    monkeypatch.setattr(text_service, '_call_openrouter', write)
    monkeypatch.setattr(text_service, '_call_openai_direct', lambda *a, **k: pytest.fail('unexpected second writer'))
    def issue(db, request, draft):
        drafts.append(draft)
        return publish(db, request)[0]
    return issue, calls


def tale(title, action, hook, **values):
    return {'title': title, 'action': action, 'hook': hook, 'outcome': values.pop('outcome', action), **values}


@pytest.mark.parametrize('engine_name', ['checkout_engine', 'checkout_postgres'])
def test_four_books_keep_their_own_promises_friends_and_practice_after_a_fork(engine_name, request, author, monkeypatch):
    issue, calls = author
    old_question = 'Кто прислал сове красное письмо?'
    first_hook = 'Кому отдать медный ключ?'
    first_action = 'Мира подняла над пристанью жёлтый флажок.'
    new_action = 'Мира раздала флажки и показала соседям, как позвать паром.'
    with Session(request.getfixturevalue(engine_name)) as db:
        one = issue(db, FIRST, tale('Липовый берег', first_action, first_hook, world='Липовый берег',
                                    setup='На липе жила сова Варя.', friends=['сова Варя'],
                                    skills=[('подавать сигнал', first_action)], open=[old_question]))
        twin = issue(db, FIRST, tale('Город иных фонарей', 'Мира завязала белый бант.', 'Где ледяной парус?',
                                     world='Город иных фонарей', friends=['Филин Посторонний']))
        assert one.child_id != twin.child_id and calls[-1][0] == {}
        foreign = issue(db, {**FIRST, 'external_user_id': 'fictional-memory-b'},
                        tale('Библиотека другой семьи', 'Мира раскрыла чужеземный атлас.', 'Чей это атлас?',
                             friends=['Лис Другой Семьи']))
        # A fresh checkpoint never scans earlier books. The normal ownership
        # and fingerprint verification of the direct parent still runs.
        monkeypatch.setattr(series_memory, 'resolved_parent', lambda *args: pytest.fail('unneeded archive traversal'))
        closed = 'Плотник Паша отпер своим ключом дверь.'
        two = issue(db, follow(one), tale('Дверь у реки', closed, 'Кто спрятал весло?',
                                          close=[(first_hook, closed)]))
        branch = issue(db, follow(two), tale('Боковой канал', 'Мира зажгла боковой маяк.',
                                             'Куда идёт зелёное судно?', friends=['Енот Бокового канала']))
        three = issue(db, follow(two), tale('Возвращение Вари', new_action, 'Где зимует лодка?',
                                            setup='На берегу опять ждала сова Варя.',
                                            skills=[('подавать сигнал', new_action)]))
        notes, prompt = calls[-1]
        assert first_hook in {q['text'] for q in notes['closed']} and old_question in {q['text'] for q in notes['open']}
        assert 'сова Варя' in prompt and first_action in prompt
        assert all(word not in prompt for word in ('Филин Посторонний', 'Бокового канала', 'зелёное судно', 'Лис Другой Семьи'))
        answered = 'Красное письмо прислала бабушка Вари.'
        four = issue(db, follow(three), tale('Почта на берегу', answered, 'На каком берегу живёт бабушка?',
                                             close=[(old_question, answered), ('Где зимует лодка?', 'Несуществующая фраза.')]))
        notes, prompt = calls[-1]
        assert [(s['episode'], s['evidence']) for s in notes['skills']] == [(3, new_action), (1, first_action)]
        assert 'сова Варя' in prompt and notes['world'] == 'Липовый берег'
        saved = four.memory[series_memory.SNAPSHOT_KEY]['state']
        assert {'text': old_question, 'answered_in': 4, 'evidence': answered}.items() <= next(
            q for q in saved['closed'] if q['text'] == old_question).items()
        assert old_question not in [q['text'] for q in saved['open']]
        assert 'Где зимует лодка?' in [q['text'] for q in saved['open']]
        issue(db, follow(branch), tale('Корабль канала', 'Мира подняла зелёный флаг.', 'Где синяя верёвка?'))
        other_notes, other_prompt = calls[-1]
        assert old_question in [q['text'] for q in other_notes['open']]
        assert new_action not in other_prompt and answered not in other_prompt
        assert 'Енот Бокового канала' in other_prompt
        issue(db, follow(twin), tale('Парус на льду', 'Мира растянула парус.', 'Кто позвал с моста?'))
        twin_notes, twin_prompt = calls[-1]
        assert twin_notes['world'] == 'Город иных фонарей' and 'сова Варя' not in twin_prompt
        with pytest.raises(ValueError, match='Source book'):
            create_telegram_invoice(db, {**follow(four), 'external_user_id': 'fictional-memory-b'})
        with pytest.raises(ValueError, match='Source book'):
            create_telegram_invoice(db, follow(foreign))
        restarted = issue(db, {**FIRST, 'child_id': one.child_id}, tale('Совсем новая', 'Мира открыла коробку.',
                                                                       'Что внутри синего мешка?'))
        assert restarted.episode_number == 1 and calls[-1][0] == {} and 'сова Варя' not in calls[-1][1]
        assert len(calls) == 10


@pytest.mark.parametrize('engine_name', ['checkout_engine', 'checkout_postgres'])
def test_archival_links_are_rebuilt_locally_and_stop_at_an_unverified_child(engine_name, request, author):
    issue, calls = author
    def archive(db, story):
        story.memory = {k: v for k, v in story.memory.items() if k not in (series_memory.SNAPSHOT_KEY, 'series_changes')}
        db.commit()
    with Session(request.getfixturevalue(engine_name)) as db:
        first = issue(db, FIRST, tale('Старый берег', 'Мира помахала чайке.', 'Где синий камень?',
                                      friends=['чайка Архивная']))
        archive(db, first)
        second = issue(db, follow(first), tale('Ракушка', 'Мира нашла ракушку.', 'Кто нарисовал карту?'))
        archive(db, second)
        third = issue(db, follow(second), tale('Утро на берегу', 'Мира разложила карту.', 'Где причал?'))
        assert 'чайка Архивная' in calls[-1][1]
        assert not calls[-1][0].get('skills') and not calls[-1][0]['partial']
        # The next test purchase starts from a pre-checkpoint copy of this exact book.
        archive(db, third)
        twin = issue(db, FIRST, tale('Архив сестры', 'Мира поехала на коньках.', 'Где снег?',
                                     friends=['Кот Ледяной']))
        older_order = db.get(Order, second.order_id)
        link = {**older_order.meta['series_v1'], 'parent_story_id': twin.id,
                'parent_sha256': story_lineage._digest(twin)}
        older_order.meta = {**older_order.meta, 'series_v1': link}
        db.commit()
        issue(db, follow(third), tale('На пристани', 'Мира опустила трап.', 'Кто на борту?'))
        notes, prompt = calls[-1]
        assert notes['partial'] and 'Мира нашла ракушку.' in prompt
        assert 'чайка Архивная' not in prompt and 'Кот Ледяной' not in prompt


def test_old_series_without_checkpoints_stops_at_local_lookup_budget(checkout_engine, author, monkeypatch):
    issue, calls = author
    with Session(checkout_engine) as db:
        first = issue(db, FIRST, tale('Ручей', 'Мира собрала лодочку.', 'Кто на острове?', friends=['Енот Истока']))
        book = first
        for n in range(2, series_memory.ARCHIVE_STEPS + 3):
            book.memory = {key: value for key, value in book.memory.items() if key != series_memory.SNAPSHOT_KEY}
            if n == 8:
                book.memory, book.recap = ['historical-invalid-memory'], 'historical-invalid-recap'
            db.commit()
            book = issue(db, follow(book), tale(f'Шлюз {n}', f'Мира прошла шлюз номер {n}.', f'Кому открыть шлюз {n}?'))
        book.memory = {key: value for key, value in book.memory.items() if key != series_memory.SNAPSHOT_KEY}
        db.commit()
        looked_up = []
        real = series_memory.resolved_parent
        def tracked(db, payload, child_id, lineage):
            looked_up.append(lineage['parent_story_id'])
            return real(db, payload, child_id, lineage)
        monkeypatch.setattr(series_memory, 'resolved_parent', tracked)
        issue(db, follow(book), tale('Море', 'Мира увидела море.', 'Кто машет с маяка?'))
        notes, prompt = calls[-1]
        assert notes['partial'] is True and len(looked_up) == series_memory.ARCHIVE_STEPS - 1
        assert 'Енот Истока' not in prompt and 'historical-invalid' not in prompt
        assert book.next_hook in prompt and book.title in prompt


def test_corrupt_working_snapshot_cannot_expand_the_prompt_or_export_extra_keys(checkout_engine, author):
    issue, calls = author
    with Session(checkout_engine) as db:
        root = issue(db, FIRST, tale('Озеро', 'Мира нашла плот.', 'Где весло?', friends=['Рыжая Цапля']))
        record = root.memory[series_memory.SNAPSHOT_KEY]
        bad = 'private-archival-field' * 500
        root.memory = {**root.memory, series_memory.SNAPSHOT_KEY: {
            **record, 'state': {**record['state'], 'last_hook_id': bad},
        }}
        db.commit()
        issue(db, follow(root), tale('На плоту', 'Мира подняла весло.', 'Где остров?'))
        notes, prompt = calls[-1]
        assert bad not in prompt and len(json.dumps(notes, ensure_ascii=False, separators=(',', ':'))) <= series_memory.PROMPT_LIMIT
        assert 'Рыжая Цапля' in prompt


@pytest.mark.parametrize('engine_name', ['checkout_engine', 'checkout_postgres'])
def test_named_wish_finds_evicted_second_friend_only_on_selected_branch(engine_name, request, author, monkeypatch):
    issue, calls = author
    wish = 'Пусть Мира снова встретит сову Варю.'
    with Session(request.getfixturevalue(engine_name)) as db:
        root = issue(db, FIRST, tale('Лесная почта', 'Мира взяла конверт.', 'Где письмо?', friends=['лесной ёж']))
        good_fact = 'Сова Варя показала Мире фарфоровый свисток.'
        two = issue(db, follow(root), tale('Старая почта', good_fact, 'Куда лететь дальше?', friends=['сова Варя']))
        opposite = 'Сова Варя подарила Мире каменный венок.'
        issue(db, follow(root), tale('Другая почта', opposite, 'Когда плыть обратно?',
                                     friends=['сова Варя', 'барсук Орман'], setup='Барсук Орман упаковал посылку.'))
        foreign = 'Сова Варя развернула чужеземное знамя.'
        issue(db, {**FIRST, 'external_user_id': 'fictional-other'},
              tale('Дальний порт', foreign, 'Где паром?', friends=['сова Варя']))
        book = two
        for i in range(8):
            book = issue(db, follow(book), tale(f'Гавань {i}', f'Мира оглядела причал номер {i}.',
                                               f'Кто стоит у причала {i}?', friends=[f'Капитан номер {i}']))
        state = book.memory[series_memory.SNAPSHOT_KEY]['state']
        assert 'сова Варя' not in {friend['text'] for friend in state['friends']}
        issue(db, {**follow(book), 'parent_note': wish},
              tale('Посылка вернулась', 'Мира свернула карту.', 'Чья печать на конверте?'))
        notes, prompt = calls[-1]
        assert notes['requested'] == {'status': 'found', 'facts': [
            {'episode': 2, 'title': 'Старая почта', 'kind': 'friend', 'name': 'сова Варя', 'quote': good_fact}]}
        assert good_fact in prompt and opposite not in prompt and foreign not in prompt
        assert len(json.dumps(notes, ensure_ascii=False, separators=(',', ':'))) <= series_memory.PROMPT_LIMIT
        issue(db, {**follow(book), 'parent_note': 'Пусть Мира снова встретит барсука Ормана.'},
              tale('Из далёкого порта', 'Мира смотала канат.', 'Чьи сети на мачте?'))
        assert calls[-1][0]['requested'] == {'status': 'not_found', 'earliest_checked': 1}
        monkeypatch.setattr(series_memory, 'RECALL_STEPS', 2)
        issue(db, {**follow(book), 'parent_note': wish}, tale('Новый флаг', 'Мира осмотрела шов.', 'Кто сшил флаг?'))
        clipped = calls[-1][0]['requested']
        assert clipped == {'status': 'partial', 'earliest_checked': book.episode_number - 1} and good_fact not in calls[-1][1]


def test_unprinted_cast_entry_and_unqualified_name_are_only_possible():
    story = SimpleNamespace(episode_number=3, title='Корабль', memory={'allies': ['сова Варя', 'лиса Варя']},
                            story_text='Мира долго ждала корабль. Сова пролетела мимо, рядом стояла лиса Варя.')
    def lookup(note):
        return series_memory._find_mention(story, series_memory._wished_names(note, 'Мира'))
    hits = lookup('Пусть Мира снова встретит сову Варю.')
    assert not any(exact for exact, fact in hits)
    story.story_text = 'Мира долго ждала корабль.'
    assert any(not exact and fact['name'] == 'сова Варя' and not fact['quote'] for exact, fact in lookup('Верни сову Варю.'))
    assert not any(exact for exact, fact in lookup('Верните Варю.'))
    story.memory = {'world_state': {'artifacts': ['медный компас']}}
    story.story_text = 'Мира взяла медный компас.'
    assert lookup('Хочется снова найти медный компас.')[0] == (
        True, {'episode': 3, 'title': 'Корабль', 'kind': 'object', 'name': 'медный компас', 'quote': story.story_text})


def test_bounded_chronicle_preserves_founders_and_recent_hook_and_ignores_private_fields():
    history = series_memory.empty()
    for n in range(1, 101):
        sentence = f'Герой совершил свой поступок номер {n}.'
        data = {'world_name': 'Озеро', 'allies': [f'Друг номер {n}'],
                'world_state': {'resolved': [sentence], 'locations': ['Поляна ' + str(n)],
                                'artifacts': ['Мешок ' + str(n)], 'rules': ['Правило ' + str(n)]},
                'series_changes': {'skills': [{'name': 'делиться', 'evidence': sentence}]},
                'parent_note': 'private-only', 'photo': 'private-photo-only',
                'open_threads': ['Прежний вопрос о сосне?']}
        story = SimpleNamespace(episode_number=n, memory=data, recap=[sentence], story_text=sentence,
                                next_hook=f'Кто пришёл к волшебному озеру на {n}-й день?')
        history = series_memory.advance(history, story, 'friendship' if n % 2 else 'brave')
    notes = series_memory.prompt_notes(history, 'friendship')
    rendered = json.loads(notes)
    assert len(notes) <= series_memory.PROMPT_LIMIT
    assert 'Друг номер 1' in notes and 'на 100-й день?' in notes and 'Прежний вопрос о сосне?' in notes
    assert rendered['skills'][0]['episode'] == 99
    assert 'private-only' not in notes and 'private-photo-only' not in notes
    assert all(len(history[group]) <= capacity for group, capacity in series_memory.SLOTS.items())
    assert len(json.dumps(history, ensure_ascii=False)) < 14000
    body = 'Начало. ' + 'слово ' * 4000 + 'Последнюю дверь герой открыл сам.'
    source = series_memory.selected_text({'title': 'Архив', 'story_text': body, 'next_hook': 'Кто позвонил?'})
    assert len(source) < 10000 and 'Начало.' in source and 'Последнюю дверь герой открыл сам.' in source
