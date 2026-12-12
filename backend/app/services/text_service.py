import json
import logging
import random
import re

import httpx

from ..book_release import PersonalizedTextUnavailable, require_illustration_prompts
from ..config import get_settings
from ..editorial_review import CRITERIA, PURPOSES, manuscript_words, order_brief
from ..series_memory import PROMPT_LIMIT, immediate_notes, selected_text
from ..story_structure import require_four_chapters
from .cost_guard import CostGuardError

settings = get_settings()
log = logging.getLogger(__name__)


STYLE_BY_AGE = {
    range(2, 5): 'tender',
    range(5, 8): 'magical',
    range(8, 11): 'adventure',
    range(11, 13): 'epic',
}

STYLE_NAMES_RU = {
    'tender': 'уютная сказка', 'magical': 'волшебная сказка', 'magic': 'волшебная сказка',
    'adventure': 'приключение', 'nature': 'сказка о природе', 'space': 'космическая сказка',
    'epic': 'эпическая сказка',
}

# Genre sets the rules of the world. Stakes and rhythm follow the child's age and purpose.
_STYLE_LITERARY_GUIDES = {
    'tender': 'Пусть привычный ритуал или вещь вдруг откроется герою с новой стороны.',
    'magical': 'Дай чуду простое правило. Сначала читатель видит его в действии, потом герой им пользуется.',
    'magic': 'Дай чуду простое правило. Сначала читатель видит его в действии, потом герой им пользуется.',
    'adventure': 'Покажи, куда направился герой, какую преграду увидел и как выбрался собственными силами.',
    'nature': 'Возьми наблюдение из жизни природы. Повадки животного или смена погоды влияют на поступки.',
    'space': 'Объясни свойство корабля, планеты или невесомости через понятное ребёнку действие.',
    'epic': 'Дай почувствовать размах мира через одно посильное дело, которое герой доведёт до конца.',
}

_PURPOSE_HINTS = {
    'brave': 'Сначала покажи, почему герой медлит. Он сам решает попробовать один небольшой безопасный '
             'шаг. Покажи, что ему удалось благодаря этому шагу, даже если он всё ещё волнуется.',
    'fear': 'Уточни, что именно тревожит героя. Если родитель назвал страх, возьми этот случай. '
            'Герой может остановиться, попросить близкого побыть рядом и сам выбрать, сколько попробовать. '
            'Покажи, что сделало ситуацию понятнее или спокойнее, и оставь за ним право вернуться к ней.',
    'creativity': 'Дай герою заметить неожиданное свойство знакомой вещи, испытать свою догадку '
                  'и изменить задумку по результату. В развязке читатель увидит, что получилось.',
    'friendship': 'Покажи, чего хочет каждый. Один выслушивает другого или уступает очередь. '
                  'Другой откликается своим поступком. Покажи, что в результате они сделали вместе.',
    'confidence': 'Покажи знакомое умение, в котором герой сомневается. Герой сам предлагает способ '
                  'и испытывает его. В финале он узнаёт результат своей работы и решается применить умение снова.',
    'bedtime': 'Начни с маленькой заботы. Пусть герой выберет знакомое успокаивающее действие и завершит '
               'вечернее дело. Замедли шаг, сократи число событий, оставь героя в тепле и безопасности. '
               'Следующую возможность можно спокойно отложить до утра. Никто не ждёт срочного спасения.',
}


_PLOT_ARCHETYPES = [
    {
        'name': 'Потерянная песня',
        'setup': 'В мире исчезли все звуки. Деревья не шумят, птицы молчат, река течёт беззвучно. Только герой слышит еле уловимую мелодию — где-то далеко.',
        'twist': 'Оказывается, звуки не исчезли — они спрятались внутри одного существа, которое очень боялось быть услышанным.',
        'forbidden': 'Нельзя: Страж, мост с испытаниями, мудрый старик в домике, три испытания подряд.',
    },
    {
        'name': 'Письмо из прошлого',
        'setup': 'Герой находит старое письмо или предмет, который явно кому-то очень нужен — но отправитель давно исчез.',
        'twist': 'Получатель письма — это не тот, кого герой ищет. Послание важно для кого-то совсем другого — кто стоит рядом с самого начала.',
        'forbidden': 'Нельзя: злодей, погоня, волшебное оружие, испытания-загадки.',
    },
    {
        'name': 'Зеркальный двойник',
        'setup': 'Герой встречает кого-то, кто выглядит почти так же, как он сам — но думает, чувствует и действует иначе.',
        'twist': 'Двойник — не враг и не копия. Это отражение той части героя, которую он в себе не замечал.',
        'forbidden': 'Нельзя: волшебный лес как единственная локация, мудрый старик, замок злодея.',
    },
    {
        'name': 'День, который не заканчивается',
        'setup': 'Время остановилось. Один и тот же момент повторяется — но каждый раз чуть-чуть иначе. Никто вокруг не замечает, кроме героя.',
        'twist': 'Время остановил не злодей — его попросил остановить кто-то, кто боялся, что хорошее закончится. Нужно помочь этому существу отпустить момент.',
        'forbidden': 'Нельзя: физический бой, злодей с тёмными силами, три испытания.',
    },
    {
        'name': 'Невидимый помощник',
        'setup': 'Герою кто-то тайно помогает — оставляет подсказки, убирает препятствия, но никогда не показывается.',
        'twist': 'Невидимый помощник — это не волшебное существо. Это кто-то хорошо знакомый, кто не знал, как попросить о помощи иначе.',
        'forbidden': 'Нельзя: злодей с армией, большое сражение, мост с испытаниями.',
    },
    {
        'name': 'Остров воспоминаний',
        'setup': 'Герой попадает в место, где живут забытые вещи — игрушки, которых перестали замечать, слова, которые не досказали, обещания, которые забыли выполнить.',
        'twist': 'Самое ценное в этом месте — не предметы, а то, что они помнят о людях.',
        'forbidden': 'Нельзя: Страж, туман как угроза, погоня, злодей.',
    },
    {
        'name': 'Дерево желаний',
        'setup': 'Есть дерево, которое исполняет одно желание — но исполняет его по-своему. Герой приходит с чётким желанием, но получает не то, что ожидал.',
        'twist': 'Исполненное желание оказывается правильным — просто герой изначально загадывал не то, что ему по-настоящему нужно.',
        'forbidden': 'Нельзя: злодей, охота за сокровищем, бой, три испытания подряд.',
    },
    {
        'name': 'Город снов',
        'setup': 'Герой попадает в город, который существует только ночью. Жители его — персонажи чужих снов, которые не знают, что они снятся.',
        'twist': 'Этот город скоро исчезнет, потому что один человек перестал мечтать. Герой должен найти этого человека — а это неожиданно близкий человек.',
        'forbidden': 'Нельзя: битва добра со злом, Страж, волшебный лес.',
    },
    {
        'name': 'Последний хранитель',
        'setup': 'Есть одно существо, которое помнит что-то очень важное — как выглядит настоящая радость, или как пахнет лето, или как звучит смех. Но оно забывает.',
        'twist': 'Вернуть память невозможно — можно только создать новые воспоминания прямо сейчас. Герой и есть тот, кто это умеет.',
        'forbidden': 'Нельзя: волшебное оружие, злодей, испытания с загадками.',
    },
    {
        'name': 'Карта неизвестного',
        'setup': 'Герой находит карту — но на ней нарисованы места, которых нет нигде вокруг. Или есть?',
        'twist': 'Карта показывает не физические места, а состояния: "место, где не стыдно ошибаться", "место, где всегда рады". Герой должен найти их в реальном мире.',
        'forbidden': 'Нельзя: сокровище в буквальном смысле, злодей-охотник, волшебный замок.',
    },
    {
        'name': 'Обмен голосами',
        'setup': 'Герой и животное-спутник случайно меняются голосами — теперь герой понимает, что чувствует животное, а животное — что думает герой.',
        'twist': 'Оба узнают кое-что важное друг о друге — то, о чём никогда не решались сказать прямо.',
        'forbidden': 'Нельзя: злодей, погоня, три испытания, мост молчания.',
    },
    {
        'name': 'Фестиваль теней',
        'setup': 'Раз в году тени отделяются от своих хозяев и живут самостоятельно. Тень героя убежала — и ведёт себя совершенно неожиданно.',
        'twist': 'Тень делает всё то, чего герой боялся делать сам. Чтобы вернуть её, нужно понять: почему.',
        'forbidden': 'Нельзя: злодей похищает тень, погоня, физическая битва.',
    },
    {
        'name': 'Библиотека несказанного',
        'setup': 'Есть библиотека, где хранятся книги — но не написанные, а несказанные: слова, которые кто-то хотел произнести, но не решился.',
        'twist': 'Одна из книг предназначена именно герою. Кто её написал — полная неожиданность.',
        'forbidden': 'Нельзя: злодей, волшебный меч, Страж равновесия, мост.',
    },
    {
        'name': 'Гость из другого лета',
        'setup': 'К герою приходит кто-то, кто говорит, что знает его — но они никогда не встречались. Или встречались, но в другое время.',
        'twist': 'Гость — это будущая версия животного-спутника или кого-то близкого, который пришёл сказать что-то важное до того, как момент будет упущен.',
        'forbidden': 'Нельзя: битва со злом, три испытания, злодей.',
    },
    {
        'name': 'Ярмарка умений',
        'setup': 'В городе открылась ярмарка, где каждый может показать своё умение — но оказывается, что у некоторых жителей умение спрятано так глубоко, что они сами о нём не знают.',
        'twist': 'Самое нужное умение на ярмарке — то, которое герой считал обычным и незначительным.',
        'forbidden': 'Нельзя: Страж, мост испытаний, злодей, погоня.',
    },
]

_IMG_STYLE_FOR_PROMPT = {
    'watercolor': 'traditional watercolor on cold-press paper — visible paper grain, transparent pigment washes, wet-on-wet bleeds, white paper showing through highlights, Beatrix Potter / Quentin Blake illustration quality',
    'ghibli':     'Studio Ghibli hand-drawn 2D anime — exact style of My Neighbor Totoro and Spirited Away: lush painterly backgrounds, soft rounded characters with large gentle eyes, warm earthy palette, golden dappled light',
    'soviet':     'Soviet Soyuzmultfilm 2D cel animation — exact style of Cheburashka (1966) and Nu Pogodi (1969): bold black outlines, flat color fills, warm muted ochre-terracotta-sage palette, simple rounded shapes, retro USSR aesthetic',
    'disney':     'classic Disney 2D animation — exact style of Beauty and the Beast (1991) and The Little Mermaid (1989): elegant fluid outlines, vibrant jewel-tone colors, sparkling magical light, graceful expressive characters',
    'pixar':      'Pixar 3D CGI animation — exact quality of Up and Coco: polished subsurface rendering, soft volumetric light, expressive large eyes, richly textured environments, warm cinematic color grading',
    'cartoon':    'classic flat cartoon — bold uniform black outlines, solid color fills, minimal shading, high-contrast saturated palette, clean vector-like clarity',
    'storybook':  "classic published picture book illustration — controlled ink linework with watercolor fill, warm earthy palette, rich storytelling composition, Eric Carle / Maurice Sendak quality",
}

# Animal visual descriptions for character consistency in image prompts
_ANIMAL_VISUAL: dict[str, str] = {
    'кот':        'small tabby cat with bright amber eyes and striped grey-orange fur',
    'кошка':      'small tabby cat with bright amber eyes and striped grey-orange fur',
    'котёнок':    'tiny fluffy kitten with wide bright eyes and soft striped tabby pattern',
    'пёс':        'medium friendly dog with floppy ears, warm brown eyes, and golden-tan fur',
    'собака':     'medium friendly dog with floppy ears, warm brown eyes, and golden-tan fur',
    'щенок':      'small fluffy puppy with big soft eyes and golden-tan fur',
    'лиса':       'bright orange fox with a bushy white-tipped tail and sharp green eyes',
    'лисёнок':    'small bright orange fox kit with oversized pointy ears and curious green eyes',
    'заяц':       'fluffy grey rabbit with long upright ears and bright curious eyes',
    'зайчик':     'small fluffy white rabbit with long upright ears and curious bright eyes',
    'кролик':     'fluffy white rabbit with long upright ears and bright curious eyes',
    'медведь':    'large friendly brown bear with a round face and warm dark eyes',
    'медвежонок': 'small plump teddy-bear cub with round ears and warm dark eyes',
    'волк':       'silvery-grey wolf with piercing yellow eyes and a flowing bushy tail',
    'дракон':     'small friendly dragon with emerald-green scales, tiny wings, and a cheerful expression',
    'единорог':   'small white unicorn with a shimmering silver horn, flowing mane, and gentle blue eyes',
    'черепаха':   'small green tortoise with a patterned shell and wise bright eyes',
    'черепашка':  'tiny green tortoise with a patterned shell and wise bright eyes',
    'попугай':    'bright tropical parrot with vivid red-green-blue feathers and a curious tilted head',
    'попугайчик': 'small bright parakeet with vivid green-yellow feathers and curious round eyes',
    'сова':       'round fluffy owl with large amber eyes and spotted brown-cream feathers',
    'белка':      'small rusty-red squirrel with a huge bushy tail and bright black eyes',
    'ёжик':       'tiny hedgehog with soft brown spines, a pink nose, and small curious eyes',
    'лошадь':     'chestnut horse with a flowing dark mane, warm brown eyes, and a graceful build',
    'пони':       'small chestnut pony with a flowing mane, warm eyes, and a friendly expression',
    'слон':       'small friendly elephant with large floppy ears, long trunk, and wise gentle eyes',
    'обезьяна':   'small golden-brown monkey with big bright eyes and a long curling tail',
    'тигр':       'young tiger with bright orange-and-black striped fur and vivid green eyes',
    'хомяк':      'small round hamster with puffy cheeks, tiny paws, and bright curious eyes',
}

# Reflexive verb grammar fixes: "лася" → "лась", "лося" → "лось"
# Catches: "остановилася" → "остановилась", "вернулася" → "вернулась", etc.
_REFLEXIVE_LASIA = re.compile(r'(\w+)лася\b', re.IGNORECASE)
_REFLEXIVE_LOSIA = re.compile(r'(\w+)лося\b', re.IGNORECASE)
# Special character cleanup
_SPECIAL_CHAR = re.compile(r'✦')

# "Глава первый/второй/..." → correct feminine agreement ("глава" is feminine)
_CHAPTER_ORDINALS = [
    (re.compile(r'\bГлава первый\b'),     'Глава первая'),
    (re.compile(r'\bГлава второй\b'),     'Глава вторая'),
    (re.compile(r'\bГлава третий\b'),     'Глава третья'),
    (re.compile(r'\bГлава четвёртый\b'),  'Глава четвёртая'),
    (re.compile(r'\bГлава четвертый\b'),  'Глава четвёртая'),
    (re.compile(r'\bГлава пятый\b'),      'Глава пятая'),
    (re.compile(r'\bГлава шестой\b'),     'Глава шестая'),
    (re.compile(r'\bГлава седьмой\b'),    'Глава седьмая'),
    (re.compile(r'\bГлава восьмой\b'),    'Глава восьмая'),
    (re.compile(r'\bГлава девятый\b'),    'Глава девятая'),
    (re.compile(r'\bГлава десятый\b'),    'Глава десятая'),
]


def _fix_common_grammar(text: str) -> str:
    """Auto-correct the most common LLM grammar errors in Russian text."""
    # "остановилася" → "остановилась", "улыбнулася" → "улыбнулась"
    text = _REFLEXIVE_LASIA.sub(lambda m: m.group(0)[:-4] + 'лась', text)
    # "вернулося" → "вернулось"
    text = _REFLEXIVE_LOSIA.sub(lambda m: m.group(0)[:-4] + 'лось', text)
    # "Глава первый" → "Глава первая" (глава — feminine noun)
    for pattern, replacement in _CHAPTER_ORDINALS:
        text = pattern.sub(replacement, text)
    # Replace ✦ (not in DejaVu fonts, shows as box in PDF) with ◆
    text = _SPECIAL_CHAR.sub('◆', text)
    return text


def _build_char_desc(name: str, age: int, gender: str, animal: str = 'кот') -> str:
    """
    Build a SPECIFIC, DETERMINISTIC character description including the animal companion.
    Same name → always same hair/eyes/clothes → DALL-E draws the same child.
    """
    seed = sum(ord(c) for c in name)

    if gender == 'female':
        hair_styles = [
            'long dark brown hair in two braids',
            'short wavy light brown hair with a hairband',
            'long straight black hair tied in a ponytail',
            'curly chestnut hair with a small braid on one side',
        ]
        clothes = [
            'a bright teal jacket and dark blue leggings with white trainers',
            'a red-and-white striped sweater and dark jeans with yellow boots',
            'a cozy orange hoodie and gray skirt with white sneakers',
            'a purple vest over white shirt and dark trousers with pink shoes',
        ]
    else:
        hair_styles = [
            'short neat dark brown hair slightly tousled',
            'short curly black hair',
            'short straight sandy blond hair',
            'short reddish-brown hair with a slight wave',
        ]
        clothes = [
            'a green hooded jacket and dark jeans with white trainers',
            'a red-and-blue plaid shirt and khaki trousers with brown boots',
            'a navy blue sweater and gray cargo pants with orange sneakers',
            'a yellow rain jacket and dark jeans with dark sneakers',
        ]

    eye_colors = ['warm brown', 'hazel', 'bright blue-gray', 'deep green']

    hair = hair_styles[seed % len(hair_styles)]
    eyes = eye_colors[(seed // 3) % len(eye_colors)]
    outfit = clothes[(seed // 7) % len(clothes)]
    gender_word = 'girl' if gender == 'female' else ('boy' if gender == 'male' else 'child')

    animal_key = animal.lower().strip()
    animal_visual = _ANIMAL_VISUAL.get(
        animal_key,
        f'small friendly {animal_key} with bright expressive eyes',
    )

    return (
        f'{age}-year-old {gender_word} with fair pale light skin complexion (European), '
        f'{hair}, {eyes} eyes, wearing {outfit}. '
        f'Constant animal companion: {animal_visual} — always beside the hero, same in every illustration'
    )


def choose_style(age: int, preferred_style: str) -> str:
    if preferred_style and preferred_style != 'auto':
        return preferred_style
    for age_range, style in STYLE_BY_AGE.items():
        if age in age_range:
            return style
    return 'magical'


def _prompt(payload: dict, archetype: dict | None = None) -> str:
    age = payload['age']
    genre = choose_style(age, payload.get('style', 'auto'))
    purpose = payload.get('purpose') or 'bedtime'
    if purpose not in _PURPOSE_HINTS:
        raise ValueError('Неизвестная цель сказки.')
    gender_hint = {
        'male': 'мальчик, согласуй слова в мужском роде',
        'female': 'девочка, согласуй слова в женском роде',
    }.get(payload.get('gender'), 'пол не указан; подойдут реплики от первого лица и рассказ в настоящем времени')
    if age < 5:
        age_guide = ('Немного событий, повтор с вариацией, одно видимое препятствие, короткие реплики. '
                     'Ориентир 1800–3500 знаков на четыре небольшие главы.')
    elif age < 8:
        age_guide = ('Свяжи сцены одним желанием, дай заметить причину и предугадать последствие. '
                     'Подойдут две посильные попытки и один ясный поворот. Ориентир 3500–6500 знаков.')
    else:
        age_guide = ('Разреши герою сомнение, две разумные возможности или ошибочную догадку. '
                     'Из поступков должно быть ясно, почему изменился исход. Ориентир 5000–8500 знаков.')

    episode = payload.get('episode_number', 1)
    mode = payload.get('story_mode')
    previous = payload.get('previous_story')
    memory = payload.get('previous_memory') or {}
    recap = payload.get('previous_recap') or []
    continuing = mode == 'continue' or (mode is None and episode > 1 and bool(previous or memory or recap))
    if continuing:
        # The book is authoritative. The writing notes contain only its branch.
        canon, recap_note = immediate_notes(memory, recap)
        if previous is not None:
            selected = selected_text(manuscript_words(previous, archived=True))
        elif mode == 'continue':
            raise ValueError('Для продолжения нужна выбранная предыдущая книга.')
        else:
            selected = 'Текст прежнего заказа не сохранился. Используй сохранённые события.'
        premise = (
            f'ПРОДОЛЖЕНИЕ, эпизод {episode}. Выбрана одна конкретная книга:\n{selected}\n'
            f'Краткий пересказ: {recap_note}\n'
            f'Сведения об этом мире: {canon}\n'
            'Возьми точный финал выбранной книги. Где остался герой и чего ждал? Начни с первого '
            'следствия этой находки или решения и напомни одной деталью, почему оно важно. '
            'В этом эпизоде герой получает ответ на прежний вопрос. Если явной зацепки в старой '
            'книге нет, выведи новое событие из действительного последнего поступка героя. '
            'При расхождении пересказа, заметок и напечатанного финала следуй книге. '
            'Сохраняй характеры, отношения, узнаваемый облик и правила мира. Если поменялись интересы, '
            'введи новый мотив через знакомого героя, сохрани роль прежнего спутника.'
        )
        notes = payload.get('series_notes')
        if isinstance(notes, str) and 0 < len(notes) <= PROMPT_LIMIT:
            premise += ('\nХроника выбранной ветви, в том числе ранних книг. episode — номер выпуска.\n'
                        + notes +
                        '\nСначала ответь на вопрос напечатанного финала. Если для нынешнего дела пригодится '
                        'давний друг, верни его через знакомый поступок и коротко напомни, откуда герои '
                        'знают друг друга. Герой может применить уже показанное умение по-новому, выбрать '
                        'сам или помочь другому. Не заставляй его всякий раз учиться тому же с нуля. '
                        'Открытое обещание можно исполнить, когда это вытекает из нынешних событий. '
                        'На закрытый вопрос уже дан ответ. Достаточно одной уместной связи. При partial=true '
                        'ранние события известны лишь частично. Опирайся на записанные факты. '
                        'В requested может находиться результат поиска по пожеланию родителя. Используй '
                        'подтверждённое имя и эпизод. При possible или ambiguous проверь приведённый '
                        'отрывок и возьми лишь то, что в нём действительно есть. При partial или not_found '
                        'можно встретить нового героя в нынешней сцене. Прошлое знакомство и прежние '
                        'подвиги приписывай ему только при наличии свидетельства.')
    else:
        premise = ('НОВАЯ самостоятельная сказка. Представь мир и знакомства с самого начала. '
                   'Дай герою его собственное первое желание.')
        if archetype and purpose != 'bedtime' and age >= 5:
            premise += (f'\nВозможный сюжетный ход «{archetype["name"]}»: {archetype["setup"]} '
                        f'{archetype["twist"]} Выбери только то, что подходит возрасту, жанру и цели.')

    preferences = {label: payload[field] for field, label in (
        ('favorite_animal', 'Любимое животное'), ('favorite_color', 'Любимый цвет'),
        ('hobby', 'Любимое занятие'), ('favorite_place', 'Любимое место'),
        ('parent_note', 'Пожелание родителя'),
    ) if payload.get(field)}
    return (
        'Напиши оригинальную персональную сказку для семейного чтения вслух на русском языке.\n'
        'Верни СТРОГО JSON без markdown-обёртки:\n'
        '{"title":"...","story_text":"...",'
        '"image_prompts":["cover","chapter 1 scene","chapter 2 scene","chapter 3 scene","chapter 4 scene"],'
        '"recap":["..."],'
        '"memory":{"world_name":"...","world_state":{"locations":[],"artifacts":[],"resolved":[]},'
        '"character_traits":{},"character_level":1,"allies":[],"open_threads":[],'
        '"series_changes":{"skills":[],"closed":[]}},'
        '"next_hook":"..."}\n\n'
        f'Главный герой: {payload["child_name"]}, {age} лет; {gender_hint}. {age_guide}\n'
        f'Литературный жанр: {STYLE_NAMES_RU.get(genre, genre)}. {_STYLE_LITERARY_GUIDES.get(genre, "")}\n'
        f'Изобразительный стиль для художника: {payload.get("image_style") or "watercolor"}. '
        'Он определяет рисунки. Жанр определяет место действия и способ рассказать историю.\n'
        f'Цель родителя: {PURPOSES[purpose]}. {_PURPOSE_HINTS[purpose]}\n'
        'Покажи изменения в пределах истории. Избегай диагнозов, обещаний избавления от страха '
        'и оценок самого ребёнка.\n'
        f'Поля анкеты как исходные данные: {json.dumps(preferences, ensure_ascii=False)}\n'
        'Сохрани вид животного, склоняй слова по смыслу. Дай детали поработать: цвет может помочь '
        'заметить вещь, увлечение — придумать способ, любимое место — узнать дорогу. '
        'Вплети пожелание взрослого в событие бережно, без пересказа частной анкеты ребёнку.\n\n'
        f'{premise}\n\n'
        'Структура: ровно четыре главы, каждая начинается с отдельного заголовка '
        '«Глава первая. Название», затем вторая, третья, четвёртая. Отделяй абзацы пустой строкой.\n'
        '1. Знакомство. Дай услышать и увидеть, где герой, что он сейчас делает и чего хочет. '
        'Когда входит друг, объясни их связь через встречу, жест или общее дело. '
        'Взгляд ребёнка остаётся у главного героя.\n'
        '2. Препятствие. Дай читателю понять, что мешает и почему. Пусть герой попробует '
        'посильный способ. Помощник может поделиться инструментом или побыть рядом.\n'
        '3. Выбор. Герой замечает результат первой попытки, сам выбирает следующий шаг '
        'и действует. Преграда или соперник имеют понятную причину. Новые участники нужны для дела.\n'
        '4. Развязка. Заверши исходное дело, покажи, что получилось у героя и кому помог его выбор. '
        'Зримая деталь, поступок или ответ близкого даст понять ценность этой перемены. '
        'Если короткая мысль героя или сказочника здесь естественна, пусть она назовёт его открытие. '
        'К концу story_text ребёнок может пересказать, чего герой хотел, что сделал и чем всё кончилось.\n'
        'Только затем напиши отдельный next_hook в одном-трёх предложениях. Назови конкретную '
        'находку, адресата или выбор, который важен герою после развязки. Подскажи, за чем пойдёт '
        'герой дальше. Фраза о следующей сказке уместна, если у неё уже есть такое обещание. '
        'Для сна подходит тихая загадка на завтра. Не повторяй зацепку в story_text и не проси о покупке.\n'
        'В recap сохрани факты этого эпизода. В memory.world_state.resolved запиши выполненное дело '
        'и его последствие для героя, в allies — действующих друзей, в artifacts — предметы, '
        'в open_threads — вопросы, действительно оставшиеся открытыми. Старое обещание '
        'после исполнения перенеси в resolved. Следующий заказ получит ровно напечатанный next_hook. '
        'Для series_changes.skills укажи только действительно показанное умение героя '
        'в виде {"name":"умение","evidence":"короткая дословная фраза об этом поступке"}. '
        'Для series_changes.closed перечисли ID вопросов из open, на которые герои здесь ответили, '
        'в виде {"id":"ID из хроники","evidence":"короткая дословная фраза с ответом"}. '
        'Выбирай цитаты из текста нынешней сказки в пределах 150 знаков. Когда такого события не было, '
        'оставь соответствующий список пустым.\n\n'
        'Иллюстратору дай ровно пять сцен на английском, по 45–65 слов: обложку и по одному '
        'различимому действию на каждую главу. Для обложки выбери выразительный момент самой сказки. '
        'Первая сцена знакомит с местом и героем, вторая показывает препятствие, третья — его '
        'собственный выбор, четвёртая — результат. Проверь каждую по соответствующей главе. '
        'Начни с конкретного действия. Укажи жест, взаимодействие, крупность плана, ракурс, '
        'материал, свет и приметы места. Варьируй композицию, учитывая час дня и заданный '
        'художественный стиль. Рисуй только тех, кто действительно есть в этой сцене. '
        'Если в главе действует спутник, укажи его вид и действие. Облик главного героя добавляется '
        'отдельно. Повторяй одними и теми же словами узнаваемые приметы остальных персонажей. '
        'Для финального рисунка подойдёт тихое возвращение домой, если там заканчивается дело.\n\n'
        'Перед отправкой JSON проведи редактуру в этом же ответе, прочти фразы вслух мысленно. '
        'Проверочные вопросы нужны редактору, не вставляй их в сказку.\n'
        + '\n'.join(CRITERIA.values())
    )


def _call_openai_direct(payload: dict, archetype: dict | None = None) -> dict:
    """Call OpenAI gpt-4o-mini directly (bypass OpenRouter) using the same prompt.

    Used as secondary fallback when OpenRouter is unavailable, so users always
    get a unique LLM-generated story instead of the static template.
    """
    if not settings.openai_api_key:
        raise RuntimeError('OPENAI_API_KEY not configured — cannot use OpenAI direct fallback')
    from openai import OpenAI
    client = OpenAI(api_key=settings.openai_api_key)
    prompt_text = _prompt(payload, archetype=archetype)
    resp = client.chat.completions.create(
        model='gpt-4o-mini',
        messages=[{'role': 'user', 'content': prompt_text}],
        temperature=0.88,
        max_tokens=8000,
        response_format={'type': 'json_object'},
    )
    raw = resp.choices[0].message.content
    return json.loads(raw)


def _call_openrouter(payload: dict, archetype: dict | None = None) -> dict:
    from ..services.cost_guard import check as _guard_check, CostGuardError  # noqa: F401

    if not settings.openrouter_api_key:
        raise RuntimeError('OPENROUTER_API_KEY is not configured')

    prompt_text = _prompt(payload, archetype=archetype)
    messages = [{'role': 'user', 'content': prompt_text}]

    # ── Cost-safety pre-flight ─────────────────────────────────────────────────
    _guard_check(
        model=settings.openrouter_model,
        messages=messages,
        tools=None,          # tools are NEVER used in story generation
        pipeline='story_generation',
    )

    response = httpx.post(
        'https://openrouter.ai/api/v1/chat/completions',
        headers={
            'Authorization': f'Bearer {settings.openrouter_api_key}',
            'Content-Type': 'application/json',
        },
        json={
            'model':           settings.openrouter_model,
            'messages':        messages,
            'temperature':     0.88,
            'max_tokens':      8000,
            'response_format': {'type': 'json_object'},
            # Explicit: no tools, no streaming — single-shot text generation only
        },
        timeout=120,
    )
    response.raise_for_status()
    raw = response.json()['choices'][0]['message']['content']
    return json.loads(raw)


# Use inflected location phrases from the questionnaire. A freely entered place
# or activity can be named verbatim without guessing a Russian case ending.
_PLACES = {
    'лес': 'в лесу', 'море': 'на берегу моря', 'горы': 'в горах',
    'замок': 'в замке', 'космос': 'на космической станции', 'город': 'в городе',
}

_HOBBY_CUES = {
    'рисование': 'Я люблю рисовать. Вот одна линия. Кто продолжит?',
    'спорт': 'На тренировке мы сначала ловим общий ритм. Раз, два! Попробуем вместе?',
    'музыка': 'Я могу напеть два звука. Второй подхватишь ты.',
    'чтение': 'Я читаю по ролям. Давай я начну, а ты ответишь за великана?',
    'игры': 'Знаю игру на двоих. Я придумываю первый ход, а ты следующий.',
    'готовка': 'Тесто я всегда замешиваю в одном ритме. Постучи вместе со мной!',
    'наука': 'Давай поставим опыт. Я тихо стукну по камню, а ты слушай.',
    'садоводство': 'Когда сажаю семена, делаю ямки на ширину пальца друг от друга. Вот так.',
}

_PREVIOUS_BRIDGE_CLUE = (
    'А на последней доске моста проступила новая стрелка. Прежде все значки указывали '
    'путь на другой берег. Эта показывала прямо под мост.'
)
_PREVIOUS_PEBBLE_CLUE = (
    'Утром на сером камешке зеленели три крошечных следа. '
    'Пока друзья их пересчитывали, появился четвёртый.'
)
_BRIDGE_CLUE = (
    'На последней доске проступила стрелка, остриём к воде. '
    '«Твоя тень отстала!» — крикнул спутник. Под мостом серая нитка обвилась '
    'вокруг пятки маленькой тени, и та тянула руки к берегу.'
)
_PEBBLE_CLUE = (
    'Ночью из серого камешка донёсся писк: «Помоги мне выбраться, мой ключ упал в ручей!» '
    'В камешке приоткрылась крошечная ставенка. Из-за неё высунулась зелёная лапка '
    'и ухватилась за протянутый палец.'
)


def _template_fallback(payload: dict) -> dict:
    # These two archived examples exercise PDF layout and the illustration contract.
    # They cannot fulfill a family brief or author a sequel to a different story.
    if (payload.get('require_personalized_text') or payload.get('story_mode')
            or payload.get('purpose') or payload.get('parent_note') or payload.get('favorite_color')
            or payload.get('previous_story')):
        raise PersonalizedTextUnavailable('Двум техническим образцам недоступна персональная генерация.')
    name = payload['child_name']
    episode = payload.get('episode_number', 1)
    animal = (payload.get('favorite_animal') or 'кот').strip() or 'кот'
    hobby = (payload.get('hobby') or 'рисование').strip() or 'рисование'
    place = (payload.get('favorite_place') or 'лес').strip() or 'лес'
    where = _PLACES.get(place.casefold())
    setting = (f'Дело было {where}.' if where else
               f'На карте здесь стояла надпись «{place}».')
    cue = _HOBBY_CUES.get(hobby.casefold(), f'Моё любимое занятие — {hobby}. А во что любишь играть ты?')
    previous_memory = payload.get('previous_memory')
    previous_threads = previous_memory.get('open_threads') if isinstance(previous_memory, dict) else None
    if not isinstance(previous_threads, list):
        previous_threads = []
    ep_suffix = f' (Эпизод {episode})' if episode > 1 else ''

    # Archived examples can follow their four known endings even after a display-name correction.
    seed = sum(ord(c) for c in name) + episode
    use_variant_b = (seed % 2 == 1)
    last_thread = previous_threads[-1] if episode > 1 and previous_threads else None
    if last_thread in (_BRIDGE_CLUE, _PREVIOUS_BRIDGE_CLUE):
        use_variant_b = True
    elif last_thread in (_PEBBLE_CLUE, _PREVIOUS_PEBBLE_CLUE):
        use_variant_b = False
    elif last_thread:
        raise PersonalizedTextUnavailable('Для продолжения этой истории нужен персональный автор.')

    if not use_variant_b:
        title = f'{name} и Мост Молчания{ep_suffix}'
        opening = (f'{setting} По утрам {name} ходит к ручью за водой. '
                   'В тот день вода бежала по камням совсем бесшумно.')
        needs_key = last_thread == _PEBBLE_CLUE
        if needs_key:
            opening += (' Из кармана опять донёсся писк. Там, в каменном домике, '
                        'кто-то ждал, когда же найдётся ключ, упавший в ручей. '
                        'Но как разглядеть такой крошечный ключ на дне?')
        elif last_thread == _PREVIOUS_PEBBLE_CLUE:
            opening += (' За ночь зелёные следы сбежали с камешка на подоконник. '
                        'Оттуда они вели к дереву. Дальше искать не пришлось.')
        text = (
            f"Глава первая. За широким деревом\n\n"
            f"{opening} Из-за широкого дерева раздался оклик:\n\n"
            f"— {name}! Скорее сюда!\n\n"
            f"Знакомый голос! Да это же {animal}. Сколько щепок они вдвоём "
            f"пустили по этому ручью!\n\n"
            f"— Третий день ищу кого-нибудь, кто пойдёт со мной будить Стража. "
            f"Он спит за Мостом Молчания. Пока он спал, у нас всё перепуталось. "
            f"Слышишь? Ручей течёт, а журчать разучился.\n\n"
            f"— Пойдём к Стражу. Может, он знает, как ручью помочь.\n\n"

            f"Глава вторая. Мост Молчания\n\n"
            f"До домика Стража вёл деревянный мост. На перилах кто-то вырезал значки. "
            f"Первый был похож на прижатый к губам палец.\n\n"
            f"— Это что, мы должны молчать? — На первом же слове мост качнулся. "
            f"Друзья отскочили. Доски перестали дрожать.\n\n"
            f"Вот в чём секрет! Теперь друзья разбирали значки по одному. "
            f"Стрелка велела повернуть, две чёрточки — шагнуть через щель. "
            f"А у последнего столба кто-то вырезал широкую ладошку.\n\n"
            f"Они перешли молча. Уже с берега до ладошки можно было дотянуться. "
            f"Хлоп! Мост больше не качался. Тут оба расхохотались.\n\n"

            f"Глава третья. У порога\n\n"
            f"В маленьком домике за мостом у порога сидел седой старичок. "
            f"Друзья хотели его обойти, но дверь за его спиной была закрыта.\n\n"
            f"— Вы как перебрались? — спросил старичок. — По одному?\n\n"
            f"— Вместе. Я показываю знаки, а мой друг первым пробует ногой доску. "
            f"Поодиночке мы бы ни за что не перебрались!\n\n"
            f"— Тогда вы мне и нужны. С этой дверью одному не сладить. "
            f"У неё дело такое: прислушиваться, умеют ли гости друг другу отвечать.\n\n"
            f"За дверью кто-то всхрапнул. Старичок подмигнул и отошёл в сторонку.\n\n"

            f"Глава четвёртая. Два голоса\n\n"
            f"На двери не нашлось ни ручки, ни замочной скважины.\n\n"
            f"— Придумайте игру на двоих, — посоветовал старичок. — Чем вы дома занимаетесь?\n\n"
            f"— {cue}\n\n"
            f"— А я люблю эхо. Стукни разок по двери, а я отвечу!\n\n"
            f"Сначала оба стука прозвучали разом — ничего не вышло. Пришлось "
            f"прислушаться друг к другу. Тук — ответ. Тук-тук — два ответа. "
            f"С последним стуком дверь распахнулась. Спящий великан даже не пошевелился.\n\n"
            f"— Страж, просыпайся! Ты не знаешь, куда делся голос ручья?\n\n"
            f"Страж открыл глаза. Из-под подушки донеслось бульканье. Он приподнял её. "
            f"Там была мокрая ракушка! Страж поднёс её к окну, и ручей подхватил "
            f"свою песенку ровно с того места, где прервался."
        )
        if needs_key:
            text += ('\n\nВ журчании послышался тонкий звон. Зелёный ключик бился '
                     'о камень у берега! Он подошёл к дверце каменного домика. '
                     'Из дверцы на ладонь прыгнул лягушонок, а с ладони — прямо в ручей.')
        text += (f'\n\nНа обратном пути друзья пустили по воде щепку. '
                 f'«{name}, побежали! Кто первый доберётся до моста: мы или наш кораблик?»')
        image_prompts = [
            f'book cover: {animal} and the child beside a sleeping guardian in {place}, '
            f'one quiet moment framed by the wooden bridge, no lettering',
            f'meeting the talking {animal} beside a broad tree in {place} in the morning, '
            f'the child has stopped to listen, warm light filtering through the branches',
            f'crossing a wooden bridge in {place} in total silence, moving carefully, '
            f'{animal} following closely, atmospheric mist below, wide shot',
            f'sitting opposite a wise old man in a cosy small house, {animal} nearby, '
            f'warm lamplight, thoughtful atmosphere, medium wide shot',
            f'the child greeting the waking guardian through the old wooden door in {place}, '
            f'{animal} at the threshold, warm amber light, medium shot',
        ]
        recap_items = [
            f'{name} и спутник разобрались в знаках на Мосту Молчания.',
            'Друзья нашли способ открыть дверь вдвоём и разбудили Стража.',
            'К ручью вернулся голос.',
        ]
        next_hook = _BRIDGE_CLUE
        world_locations = [place, 'Мост Молчания', 'Домик Хранителя']
        world_resolved = ['Страж разбужен']

    else:
        title = f'{name} и пропавшие краски{ep_suffix}'
        opening = (f'{setting} По утрам {name} любит разглядывать облака в луже возле дома. '
                   'В тот день всё вокруг было серым, даже одуванчики у воды. '
                   'Краски будто смыло. Можно ли их вернуть?')
        encounter = (f'С тропинки донёсся знакомый голос. Это же {animal}! '
                     'Сколько раз они вдвоём угадывали, на что похожи облака. '
                     'В глазах спутника ещё теплились два золотых огонька.')
        lost_shadow = last_thread == _BRIDGE_CLUE
        if lost_shadow or last_thread == _PREVIOUS_BRIDGE_CLUE:
            opening = (f'{setting} {name} и {animal} заглянули под доску со стрелкой. '
                       'Вчера друзья перебрались по этому мосту через ручей. ')
            if lost_shadow:
                opening += (f'«{name}, я вижу твою тень!» Та махнула друзьям рукой. '
                            'Вокруг её пятки обвилась серая нитка тумана. Другой конец '
                            'тянулся вдоль тропы.')
            else:
                opening += ('Под доской зацепилась за сучок серая нитка тумана. '
                            'Она тянулась вдоль тропы.')
            encounter = ('По обе стороны тропы даже одуванчики стали серыми. '
                         'Только в глазах спутника ещё теплились два золотых огонька.')
        text = (
            f"Глава первая. Серое утро\n\n"
            f"{opening}\n\n"
            f"{encounter}\n\n"
            f"— {name}, видишь мои глаза?\n\n"
            f"— Твои вижу! А куда подевалась наша зелёная трава?\n\n"
            f"— Её цвет у Серебряной Пещеры. Там живёт Туманный Вор. "
            f"Ночью от его пещеры до самой лужи тянулся зелёный след. "
            f"Теперь его еле видно.\n\n"
            f"— Давай пойдём вместе. Ты посветишь глазами, а я запомню дорогу.\n\n"

            f"Глава вторая. Путь через туман\n\n"
            f"Возле пещеры дорогу перегородил Туманный Страж. Вместо ног у него "
            f"клубился дым. Он так долго стоял на месте, что за спиной намело горку тумана.\n\n"
            f"— Назад. Велено никого не впускать.\n\n"
            f"— Тогда скажи хозяину, что у нас ещё остался жёлтый цвет. "
            f"Загляни моему другу в глаза!\n\n"
            f"Из пещеры донёсся торопливый шёпот: «Впусти! Я такого ещё не видел». "
            f"Страж раздвинул клубы дыма. Теперь друзьям было куда ступить.\n\n"

            f"Глава третья. Туманный Вор\n\n"
            f"В глубине пещеры сидело маленькое существо. Гора серых камней "
            f"заслоняла его от входа. В камнях мерцали тоненькие цветные полоски.\n\n"
            f"— Вот где наши краски! Нам нужен зелёный для листьев, синий для воды. "
            f"А тебе зачем столько?\n\n"
            f"— Я всю жизнь видел только серое. Хотел оставить себе хоть один цвет. "
            f"Схватил красный — за ним потянулись все остальные.\n\n"
            f"Существо раскрыло ладони. Ни одного красного пальца. Краски заперлись в камнях.\n\n"
            f"— А если попробовать по одной? Давай начнём с самого маленького камня.\n\n"

            f"Глава четвёртая. Камешек на ладони\n\n"
            f"— А что ты любишь делать, когда тебе скучно? — спросило существо.\n\n"
            f"— {cue}\n\n"
            f"— А я умею катать камешки! Гляди, какой круглый.\n\n"
            f"Камешек покатился, ударился о порог и раскололся надвое. Из тонкой "
            f"трещинки полетели золотистые искры. Как только одна из них "
            f"коснулась ладони, существо засмеялось. Весь рукав у него стал в золотую крапинку.\n\n"
            f"— Можно ещё разок? Вот с этого камня как раз красный выглядывает!\n\n"
            f"Теперь друзья по очереди катили камни к порогу, а их хозяин ловил пустые "
            f"скорлупки. К вечеру "
            f"у входа зеленели листья. В луже на тропинке лежало синее небо."
        )
        if lost_shadow:
            text += ('\n\nПоследний клочок тумана растаял. Из-за порога скользнула маленькая '
                     'тень, прыгнула к ногам и снова оказалась там, где ей и полагалось. '
                     'Теперь у каждого из друзей была своя тень.')
        text += (f'\n\n— {name}, возьми камешек на память, — предложил хозяин пещеры. '
                 'Всю обратную дорогу маленький серый камешек тихонько постукивал в кармане.')
        image_prompts = [
            f'book cover: the child and {animal} outside the silver cave in {place}, '
            f'one small golden reflection in the grey landscape, no lettering',
            f'walking through a faded grey {place} with warmly glowing {animal} companion, '
            f'striking contrast between colourless world and magical warm light, '
            f'wide establishing shot, sense of mystery and quest',
            f'facing a tall misty guardian figure on a grey path in {place}, '
            f'standing confidently while {animal} stands close, cool silver mist, dramatic wide shot',
            f'discovering a small colourless creature in a silver cave, '
            f'{animal} approaching gently, warm light appearing, medium emotional shot',
            f'rolling a small stone to fill the cave with golden colour and light, '
            f'magical particles swirling, creature watching in wonder, {animal} beside, wide shot',
        ]
        recap_items = [
            f'{name} и спутник нашли пропавшие краски в Серебряной Пещере.',
            'Туманный Вор помог освободить цвета.',
            'От путешествия остался один серый камешек.',
        ]
        next_hook = _PEBBLE_CLUE
        world_locations = [place, 'Серебряная Пещера']
        world_resolved = ['Краски вернулись', 'Хозяин пещеры помог выпустить цвета']

    return {
        'title': title,
        'story_text': text,
        'image_prompts': image_prompts,
        'recap': recap_items,
        'memory': {
            'generation_kind': 'template_preview',
            'world_name': place,
            'world_state': {
                'locations': world_locations,
                'artifacts': [],
                'resolved': world_resolved,
            },
            'character_traits': {
                'courage': 'растёт',
                'kindness': 'главная черта',
                'special_power': hobby,
            },
            'character_level': episode,
            'allies': [animal],
            'open_threads': [next_hook],
        },
        'next_hook': next_hook,
    }


def _finish_manuscript(result: dict, payload: dict, brief: dict | None, *, paid: bool) -> dict:
    if not isinstance(result, dict):
        raise ValueError('Поставщик не вернул рукопись.')
    require_illustration_prompts(result.get('image_prompts'))
    story = result.get('story_text')
    if not isinstance(story, str):
        raise ValueError('В рукописи отсутствует текст.')
    # Preserve the spelling of names from the order, including Latin names.
    story = _fix_common_grammar(story)
    if '\n\n' not in story and '\n' in story:
        story = story.replace('\n', '\n\n')
    require_four_chapters(story)
    result['story_text'] = story
    hook = result.get('next_hook')
    memory = result.setdefault('memory', {})
    if not isinstance(memory, dict):
        raise ValueError('Отсутствуют сведения для следующей книги.')
    threads = memory.get('open_threads', [])
    previous = payload.get('previous_story') or {}
    if paid:
        manuscript_words(result)
        recap = result.get('recap')
        resolved = (memory.get('world_state') or {}).get('resolved')
        if any(not isinstance(items, list) or not items or
               any(not isinstance(item, str) or not item.strip() for item in items)
               for items in (recap, resolved)):
            raise ValueError('Нет пересказа и записанного результата этого эпизода.')
        if not isinstance(threads, list) or any(not isinstance(item, str) for item in threads):
            raise ValueError('Повреждена память о будущих событиях.')
        if not isinstance(hook, str) or not hook.strip():
            raise ValueError('Нет обещания следующего эпизода.')
        if ' '.join(story.split()).endswith(' '.join(hook.split())):
            raise ValueError('Зацепка дважды попала в конец книги.')
        old_hook = previous.get('next_hook')
        if old_hook and (hook.strip() == old_hook.strip() or old_hook in threads):
            raise ValueError('Вместо нового обещания повторён финал предыдущей книги.')
    if isinstance(hook, str) and hook.strip() and isinstance(threads, list):
        memory['open_threads'] = [item for item in threads if item != hook] + [hook]
    if brief is not None:
        memory['editorial_brief'] = brief
    saved_desc = (payload.get('previous_memory') or {}).get('char_desc')
    if isinstance(saved_desc, str) and saved_desc.strip():
        char_desc = saved_desc
    else:
        char_desc = _build_char_desc(payload['child_name'], payload['age'], payload.get('gender', 'neutral'),
                                     payload.get('favorite_animal') or 'кот')
    memory['char_desc'] = char_desc
    result['char_desc'] = char_desc
    return result


def generate_story_payload(payload: dict) -> dict:
    payload = dict(payload)
    mode = payload.get('story_mode')
    paid = bool(payload.get('require_personalized_text'))
    if mode not in (None, 'new', 'continue'):
        raise ValueError('Неизвестный режим истории.')
    if mode == 'new':
        payload.update(episode_number=1, previous_story=None, previous_memory={}, previous_recap=[], series_notes='')
    previous = payload.get('previous_story')
    brief = None
    if mode is not None:
        # Bind the selected order before resolving an "auto" genre.
        brief = order_brief({**payload, 'purpose': payload.get('purpose') or 'bedtime'}, previous)
    payload['style'] = choose_style(payload['age'], payload.get('style', 'auto'))
    provider = settings.text_provider
    continuing = mode == 'continue' or (
        mode is None and payload.get('episode_number', 1) > 1
        and bool(previous or payload.get('previous_memory') or payload.get('previous_recap')))
    if provider == 'openrouter':
        archetype = None
        if not continuing and payload.get('purpose', 'bedtime') != 'bedtime' and payload['age'] >= 5:
            archetype = random.choice(_PLOT_ARCHETYPES)
        try:
            result = _call_openrouter(payload, archetype=archetype)
        except CostGuardError as exc:
            if paid:
                raise PersonalizedTextUnavailable('Проверка бюджета остановила генерацию.') from exc
            raise
        except Exception as exc:
            log.warning('[text] OpenRouter unavailable: %s', type(exc).__name__)
            try:
                result = _call_openai_direct(payload, archetype=archetype)
            except Exception as backup_error:
                log.warning('[text] Secondary provider unavailable: %s', type(backup_error).__name__)
                if paid:
                    raise PersonalizedTextUnavailable('Персональный текст пока недоступен.') from backup_error
                if settings.backup_text_provider != 'template':
                    raise RuntimeError('Both text providers are unavailable.') from backup_error
                result = _template_fallback(payload)
    elif provider == 'template':
        result = _template_fallback(payload)
    else:
        raise ValueError(f'Unsupported text provider: {provider}')

    try:
        return _finish_manuscript(result, payload, brief, paid=paid)
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        if paid:
            raise PersonalizedTextUnavailable('Персональная рукопись требует повторной генерации.') from exc
        raise
