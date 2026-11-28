"""Private, offline review of one Russian manuscript. No provider calls.

python -m backend.app.editorial_review draft.json --output review.json
An independent reader fills the decisions and cites the passage or action.
python -m backend.app.editorial_review draft.json --review review.json
Exit 0 confirms the recorded decisions for these exact words. Exit 1 requests
a revision at the cited location. Exit 2 indicates an invalid or stale record.
"""

import argparse
import hashlib
import json
import sys
from pathlib import Path


REVIEW_SCHEMA = "legendkids.editorial-review/3"

PURPOSES = {
    "brave": "решиться на небольшой смелый шаг",
    "fear": "найти посильный способ справиться с конкретным страхом",
    "creativity": "придумать и испытать собственную идею",
    "friendship": "услышать другого и сделать что-то вместе",
    "confidence": "поверить в своё умение благодаря собственному поступку",
    "bedtime": "успокоиться перед сном",
}

CRITERIA = {
    "opening": "Прочитай только первую сцену, закрыв анкету и рисунки. Кто главный герой, "
               "где он сейчас и чего добивается? Когда появляется ещё кто-то, из встречи "
               "или общего дела должно быть понятно, как этот персонаж связан с героем. "
               "Перескажи начало своими словами и укажи место, где это стало ясно.",
    "speech": "Прочитай вслух. Подбери привычные для русского уха сочетания слов. "
              "Сохрани точные, неожиданные образы, если их легко представить. "
              "Проверь управление, согласование, имена и местоимения.",
    "dialogue": "У каждой реплики есть собеседник и повод. Дай героям говорить "
                "так, как они сказали бы это в данной сцене. Длина фраз и паузы "
                "должны подходить возрасту слушателя.",
    "causality": "Проследи, что герой заметил, чего захотел и что сделал. "
                 "Из его поступка должно вытекать следующее событие. Проверь, "
                 "кто что видел и слышал, где остались предметы.",
    "purpose": "Назови выбранную родителем цель. Как возраст, жанр и интересы ребёнка "
               "отразились в действиях героя? Найди две сцены: с чего герой начал и "
               "какой посильный шаг сделал сам. Для сказки на ночь проверь, как стихает "
               "волнение и в каком состоянии герой остаётся. Эффект для реального ребёнка "
               "можно проверить только чтением с семьёй.",
    "resolution": "До зацепки закрой книгу и перескажи, чего хотел герой, какой выбор сделал, "
                  "кому это помогло и чем всё кончилось. Найди поступок или ответ другого "
                  "персонажа, по которому ребёнок может понять, чему научился герой. "
                  "Помощник поддерживает героя, но решение остаётся за ним.",
    "ending": "После полноценной развязки оставь короткую связанную с ней возможность "
              "нового приключения. Что заинтересовало самого героя и что захотелось узнать "
              "читателю? Для сказки на ночь оставь спокойный, безопасный вопрос на завтра. "
              "Фраза рассказчика о следующей сказке уместна, если обещает конкретное событие.",
    "series": "Для новой истории проверь, что читателю не нужны прежние знакомства или "
              "чужие воспоминания. Для продолжения сверь первую сцену с фактическим финалом "
              "выбранной родителем книги: кто где остался, что сделал, что было обещано. "
              "Укажи место, где прежний вопрос получает ответ. Сверь персонажей, предметы "
              "и новое обещание с тем, что будет передано автору следующей сказки.",
}


def digest(value) -> str:
    content = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def manuscript_words(draft: dict, *, archived: bool = False) -> dict:
    if not isinstance(draft, dict):
        raise ValueError("Нужна рукопись.")
    title = draft.get("title")
    if archived and title is None:
        title = ""
    if not isinstance(title, str) or (not archived and not title.strip()):
        raise ValueError("Нужно название рукописи.")
    hook = draft.get("next_hook", "")
    words = {"title": title, "next_hook": "" if archived and hook is None else hook}
    if not isinstance(words["next_hook"], str):
        raise ValueError("Финал должен быть текстом.")
    if "story_text" in draft:
        if not isinstance(draft["story_text"], str) or not draft["story_text"].strip():
            raise ValueError("Нужен текст эпизода.")
        words["story_text"] = draft["story_text"]
    else:
        chapters = draft.get("chapters")
        if not isinstance(chapters, list) or not chapters:
            raise ValueError("Нужны главы с абзацами или поле story_text.")
        words["chapters"] = []
        for chapter in chapters:
            if (not isinstance(chapter, dict) or not isinstance(chapter.get("title"), str)
                    or not chapter["title"].strip() or not isinstance(chapter.get("paragraphs"), list)
                    or not chapter["paragraphs"]
                    or any(not isinstance(p, str) or not p.strip() for p in chapter["paragraphs"])):
                raise ValueError("Каждой главе нужны заголовок и текст.")
            words["chapters"].append({"title": chapter["title"], "paragraphs": chapter["paragraphs"]})
    return words


def order_brief(order: dict, previous: dict | None = None) -> dict:
    """Retain the private editorial brief without duplicating freeform notes or a whole book."""
    brief = {key: order[key] for key in (
        "purpose", "story_mode", "age", "child_name", "gender", "style", "image_style",
        "favorite_color", "favorite_animal", "hobby", "favorite_place",
    ) if order.get(key) is not None}
    if brief.get("purpose") not in PURPOSES or brief.get("story_mode") not in ("new", "continue"):
        raise ValueError("Укажите цель purpose из анкеты и режим story_mode (new или continue).")
    if order.get("parent_note"):
        brief["parent_note_sha256"] = digest(order["parent_note"])
    elif order.get("parent_note_sha256"):
        brief["parent_note_sha256"] = order["parent_note_sha256"]
    if brief["story_mode"] == "continue":
        if previous is None:
            raise ValueError("Для продолжения приложите выбранную предыдущую рукопись (--previous).")
        brief["previous_sha256"] = digest(manuscript_words(previous, archived=True))
        if order.get("previous_sha256") not in (None, brief["previous_sha256"]):
            raise ValueError("Указана другая предыдущая книга.")
    elif previous is not None:
        raise ValueError("Для новой истории предыдущая книга не требуется.")
    return brief


def review_form(draft: dict, brief: dict | None = None, previous: dict | None = None) -> dict:
    words = manuscript_words(draft)
    memory = draft.get("memory")
    saved = memory.get("editorial_brief") if isinstance(memory, dict) else None
    if saved is not None and not isinstance(saved, dict):
        raise ValueError("Сохранённая редакторская анкета повреждена.")
    if brief is not None and not isinstance(brief, dict):
        raise ValueError("Анкета должна быть объектом JSON.")
    order = brief if brief is not None else (saved or draft)
    context = order_brief(order, previous)
    if saved and order_brief(saved, previous) != context:
        raise ValueError("Рукопись была создана по другой анкете.")
    return {
        "review_schema": REVIEW_SCHEMA,
        "manuscript_sha256": digest({"words": words, "order": context, "age": draft.get("age")}),
        "editorial_brief": context,
        "reviewer": "",
        "checks": {
            key: {"criterion": criterion, "decision": "", "location": "", "evidence": ""}
            for key, criterion in CRITERIA.items()
        },
    }


def reviewed(draft: dict, receipt: dict, brief: dict | None = None,
             previous: dict | None = None) -> bool:
    if not isinstance(receipt, dict):
        raise ValueError("Нужна редакционная карточка в формате JSON.")
    if receipt.get("review_schema") != REVIEW_SCHEMA:
        raise ValueError("Эта карточка составлена по другим критериям. Создайте новую "
                         "карточку и перечитайте рукопись. Прежняя оценка остаётся в архиве.")
    expected = review_form(draft, brief, previous)
    if (receipt.get("manuscript_sha256") != expected["manuscript_sha256"]
            or receipt.get("editorial_brief") != expected["editorial_brief"]):
        raise ValueError("Редактор читал другую версию текста или заказа.")
    if not isinstance(receipt.get("reviewer"), str) or not receipt["reviewer"].strip():
        raise ValueError("Укажите проверявшего редактора.")
    checks = receipt.get("checks")
    if not isinstance(checks, dict) or set(checks) != set(CRITERIA):
        raise ValueError("Нужны результаты всех восьми проверок.")
    accepted = True
    for key, item in checks.items():
        if not isinstance(item, dict) or item.get("decision") not in ("pass", "revise"):
            raise ValueError(f"{key}: укажите pass или revise.")
        if item.get("criterion") != CRITERIA[key]:
            raise ValueError(f"{key}: формулировка критерия изменилась. Нужна новая оценка.")
        if any(not isinstance(item.get(field), str) or not item[field].strip()
               for field in ("location", "evidence")):
            raise ValueError(f"{key}: укажите место в тексте и наблюдение редактора.")
        if item["decision"] == "revise":
            accepted = False
    return accepted


def main() -> int:
    parser = argparse.ArgumentParser(description="Проверка редакционной карточки одной сказки")
    parser.add_argument("draft", type=Path)
    parser.add_argument("--brief", type=Path, help="Приватные параметры проверяемого заказа")
    parser.add_argument("--previous", type=Path, help="Точная книга, продолжение которой выбрано")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--review", type=Path)
    mode.add_argument("--output", type=Path, help="Новая карточка UTF-8 для независимого редактора")
    args = parser.parse_args()
    try:
        draft = json.loads(args.draft.read_text(encoding="utf-8-sig"))
        brief = json.loads(args.brief.read_text(encoding="utf-8-sig")) if args.brief else None
        previous = json.loads(args.previous.read_text(encoding="utf-8-sig")) if args.previous else None
        if args.review is None:
            form = json.dumps(review_form(draft, brief, previous), ensure_ascii=False, indent=2) + "\n"
            if args.output is None:
                print(form, end="")
            else:
                with args.output.open("x", encoding="utf-8") as output:
                    output.write(form)
            return 0
        receipt = json.loads(args.review.read_text(encoding="utf-8-sig"))
        if reviewed(draft, receipt, brief, previous):
            print("Редактор принял эту версию.")
            return 0
        print("Нужна правка указанных фрагментов.")
        return 1
    except (OSError, KeyError, TypeError, ValueError) as exc:
        print(exc, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
