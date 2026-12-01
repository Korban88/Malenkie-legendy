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


@pytest.mark.parametrize('episode,preface,count', [(1, '', 12), (2, '', 13), (2, 'Вступление.\n', 14)])
def test_four_chapter_delivery_message_count(episode, preface, count):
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

    async def send_image(target, url, caption):
        events.append(('image', url))
        return True

    ns = dict(Message=Message, FSMContext=State, re=re, httpx=httpx,
              TelegramAPIError=RuntimeError, _checkout_request=checkout, _send_pdf=send_pdf,
              _send_image=send_image, _genitive=lambda s: s, kb_after_story=lambda *a: 'menu')
    function = next(n for n in BOT_TREE.body if isinstance(n, ast.AsyncFunctionDef)
                    and n.name == '_deliver_generated_book')
    exec(compile(ast.Module(body=[function], type_ignores=[]), 'bot/bot.py', 'exec'), ns)
    text = preface + '\n'.join(f'Глава {i}.\nТестовая сцена.' for i in range(1, 5))
    result = dict(status='ready', pdf_url='synthetic.pdf', story_text=text,
                  images_urls=[f'image{i}' for i in range(5)], episode_number=episode,
                  title='Тест', next_hook='Тестовый вопрос', story_id=9)
    asyncio.run(ns['_deliver_generated_book'](Message(), State(),
                {'external_user_id': '101', 'order_id': 3}, result))
    assert len(events) == count
    assert events[0][0] == 'pdf'
    assert sum(x[0] == 'image' for x in events) == 5
    assert sum(x[0] == 'pdf' for x in events) == 1
