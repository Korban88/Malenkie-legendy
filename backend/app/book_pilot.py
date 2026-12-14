"""Optional bridge to the project's existing, separately funded pilot.

Each immutable authorization covers ONE attempt for one checkout/slot. Limits
are in microdollars. Never open a second ledger or infer approval from payment.
"""
from contextlib import closing
import json
from pathlib import Path

from PIL import Image

from .book_operator import DeskError


def _authorization(ledger, quote, slot):
    # The ledger's reserve() atomically rechecks expiry, total/provider limits
    # and the single attempt before either adapter transmits any request.
    test_id = f'book-{quote}-{slot}'
    provider, cap = ('deepseek', 150_000) if slot == 'text' else ('gemini_image', 270_000)
    with closing(ledger.connect()) as db:
        auth = db.execute(
            'SELECT provider,cap,max_requests FROM pilot_authorizations WHERE test_id=?',
            (test_id,)).fetchone()
    if not auth or auth[0] != provider or not 0 < auth[1] <= cap or auth[2] != 1:
        raise DeskError('Для этого этапа нужно отдельное разовое разрешение в журнале пилота.')
    return test_id


class BookPilot:
    """Only imported for the explicit pilot CLI, never by the web server."""

    def __init__(self):
        from legend_ops import providers, gemini_image

        self.providers = providers
        self.images = gemini_image

    def write(self, prompt, quote):
        test_id = _authorization(self.providers.budget_ledger, quote, 'text')
        client = self.providers.DeepSeekClient()
        if not client.available:
            raise DeskError('Текстовый провайдер пилота недоступен.')
        reply = client.chat([{'role': 'user', 'content': prompt}], max_tokens=8000,
                            temperature=0.8, test_id=test_id)
        if not reply.get('reservation_id'):
            raise DeskError('Отсутствует запись о расходах на текст.')
        return json.loads(reply['text'])

    def draw(self, prompt: str, reference: Path | None, output: Path, quote: str):
        test_id = _authorization(self.providers.budget_ledger, quote, output.stem)
        # Limit the payload used for the character reference. Keep the full
        # resolution cover in the private edition, outside the staging area.
        ref = None
        if reference is not None:
            ref = output.parent / 'reference.png'
            with Image.open(reference) as cover:
                cover.thumbnail((384, 384))
                cover.convert('RGB').save(ref, 'PNG')
        raw = output.parent / 'generated'
        response = self.images.generate(prompt, raw, reference=ref, test_id=test_id)
        if not response.get('ok') or not response.get('reservation_id'):
            raise DeskError('Отсутствует подтверждение расхода на рисунок.')
        if raw.stat().st_size > 15 * 1024 * 1024:
            raise DeskError('Рисунок превышает допустимый размер.')
        with Image.open(raw) as art:
            if art.format not in ('PNG', 'JPEG', 'WEBP') or art.width * art.height > 20_000_000:
                raise DeskError('Проверьте формат и размеры иллюстрации.')
            art.convert('RGB').save(output, 'PNG')
