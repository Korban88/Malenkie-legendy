"""Synthetic delivery and parent-facing copy checks; no live bot or providers."""
import ast
import asyncio
import re
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest


BOT_SOURCE = (Path(__file__).resolve().parents[1] / 'bot' / 'bot.py').read_text(encoding='utf-8')
BOT_TREE = ast.parse(BOT_SOURCE)


@pytest.mark.parametrize('name', ['form_name', 'cb_gender', 'cb_style', 'cb_img_style', 'form_animal'])
def test_questionnaire_uses_polite_parent_address(name):
    function = next(n for n in BOT_TREE.body if isinstance(n, ast.AsyncFunctionDef) and n.name == name)
    strings = [n.value for n in ast.walk(function) if isinstance(n, ast.Constant) and isinstance(n.value, str)]
    assert not any(re.search(r'\b(?:напиши|выбери|нажми|введи|расскажи|отправь|укажи|пришли|ответь)\b', s, re.I) for s in strings)
    assert any(re.search(r'\b(?:напишите|выберите)\b', s, re.I) for s in strings)


@pytest.mark.parametrize('episode,preface,count,chapter_count,body,hook,cut', [
    (1, '', 12, 4, 'Тестовая сцена.', 'Тестовый вопрос', False),
    (2, '', 13, 4, 'Тестовая сцена.', 'Тестовый вопрос', False),
    (2, 'Вступление.\n', 14, 4, 'Тестовая сцена.', 'Тестовый вопрос', False),
    (1, '', 14, 4, 'x' * 12000, 'Тестовый вопрос', True),
    (2, 'Вступление.\n', 14, 4, 'x' * 12000, 'Тестовый вопрос', True),
    (2, '', 14, 8, 'Тестовая сцена.', None, True),
    (1, 'x' * 12000 + '\n', 14, 4, 'x' * 12000, None, True),
])
def test_four_chapter_delivery_message_count(episode, preface, count, chapter_count, body, hook, cut):
    events = []

    class Message:
        from_user = SimpleNamespace(id=101)
        chat = SimpleNamespace(type='private', id=101)

        async def answer(self, text, **kwargs):
            events.append(('text', text))

    class State:
        async def get_data(self):
            return {'order_id': 3}

        async def clear(self):
            pass

    async def checkout(path, payload):
        assert path == 'library/9'
        assert payload == {'external_user_id': '101'}
        return {'pdf_url': 'synthetic.pdf', 'pdf_sha256': 'a' * 64, 'episode_number': episode}

    async def send_pdf(target, pdf, ep, **kwargs):
        assert kwargs['automatic_order'] == (3, 9, '101')
        events.append(('pdf', pdf))
        return True

    async def send_image(target, url, caption, *, allowed=None):
        assert allowed is not None and allowed()
        events.append(('image', url))
        return True

    ns = dict(Message=Message, FSMContext=State, re=re, httpx=httpx,
              dp=SimpleNamespace(refund_inbox=None, refund_inbox_required=False),
              TelegramAPIError=RuntimeError, _checkout_request=checkout, _send_pdf=send_pdf,
              _send_image=send_image, _genitive=lambda s: s, kb_after_story=lambda *a: 'menu')
    function = next(n for n in BOT_TREE.body if isinstance(n, ast.AsyncFunctionDef)
                    and n.name == '_deliver_generated_book')
    exec(compile(ast.Module(body=[function], type_ignores=[]), 'bot/bot.py', 'exec'), ns)
    text = preface + '\n'.join(f'Глава {i}.\n{body}' for i in range(1, chapter_count + 1))
    result = dict(status='ready', pdf_url='synthetic.pdf', story_text=text,
                  images_urls=[f'image{i}' for i in range(5)], episode_number=episode,
                  title='Тест', next_hook=hook, story_id=9)
    asyncio.run(ns['_deliver_generated_book'](Message(), State(),
                {'external_user_id': '101', 'order_id': 3}, result))
    assert len(events) == count
    assert events[0][0] == 'pdf'
    assert sum(x[0] == 'image' for x in events) == 5
    assert sum(x[0] == 'pdf' for x in events) == 1
    assert len(events) <= 14
    assert ('Предпросмотр в чате мог быть неполным' in events[-1][1]) == cut
