"""Editorial instructions and sign-off on a particular manuscript, without paid calls."""
import json
import sys
from types import SimpleNamespace

import pytest
from pypdf import PdfReader

from backend.app import editorial_review
from backend.app.services import cost_guard, pdf_service, text_service


def form(**overrides):
    return {
        "child_name": "Ренэ", "age": 7, "gender": "neutral", "style": "nature",
        "favorite_animal": "сова", "favorite_place": "горы", "hobby": "лепка из глины",
        "episode_number": 1, **overrides,
    }


@pytest.mark.parametrize("direct", [False, True], ids=["openrouter", "direct-fallback"])
def test_providers_get_one_editorial_pass_and_save_the_actual_hook(monkeypatch, direct):
    data = form()
    answer = text_service._template_fallback(data)
    answer["next_hook"] = "На четвёртой дощечке проступили две крошечные лапы."
    answer["memory"]["open_threads"] = ["Где ночует сова?"]
    calls = []
    monkeypatch.setattr(text_service.settings, "text_provider", "openrouter")
    monkeypatch.setattr(text_service.settings, "openrouter_api_key", "" if direct else "synthetic")
    monkeypatch.setattr(text_service.settings, "openai_api_key", "synthetic")
    monkeypatch.setattr(cost_guard, "check", lambda **kwargs: None)

    def router(url, *, json, **kwargs):
        calls.append(json)
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {
            "choices": [{"message": {"content": encoded}}]})

    def completion(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=encoded))])

    encoded = json.dumps(answer, ensure_ascii=False)
    monkeypatch.setattr(text_service.httpx, "post", router)
    monkeypatch.setitem(sys.modules, "openai", SimpleNamespace(OpenAI=lambda **_: SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=completion)))))
    story = text_service.generate_story_payload(data)
    assert len(calls) == 1
    prompt = calls[0]["messages"][0]["content"]
    assert {"opening", "ending"} <= editorial_review.CRITERIA.keys()
    assert all(question in prompt for question in editorial_review.CRITERIA.values())
    assert "ЭМОЦИОНАЛЬНЫЙ ГОЛОД" not in prompt and "Мама, а можно мне ещё" not in prompt
    assert story["memory"]["open_threads"] == ["Где ночует сова?", answer["next_hook"]]
    assert len(story["image_prompts"]) == 5


@pytest.mark.parametrize("episode", [1, 2])
def test_two_offline_plots_resolve_their_problem_and_carry_a_concrete_clue(monkeypatch, episode):
    monkeypatch.setattr(text_service.settings, "text_provider", "template")
    data = form(episode_number=episode, favorite_animal="журавль")
    first = text_service.generate_story_payload(data)
    following = text_service.generate_story_payload({
        **data, "episode_number": episode + 1, "previous_memory": first["memory"],
    })
    assert first["memory"]["world_state"]["resolved"]
    assert first["next_hook"] in first["memory"]["open_threads"]
    assert first["next_hook"] not in first["story_text"]
    assert first["next_hook"] != following["next_hook"]
    assert len(first["image_prompts"]) == len(following["image_prompts"]) == 5
    assert "мордочка" not in first["story_text"]
    assert data["child_name"] in first["story_text"].split("\n\n", 2)[1]
    introduction = following["story_text"].split("\n\n", 2)[1]
    resolution = following["story_text"].split("Глава четвёртая.", 1)[1]
    if "Твоя тень отстала" in first["next_hook"]:
        assert "под доску со стрелкой" in introduction
        assert "я вижу твою тень" in introduction
        assert "у каждого из друзей была своя тень" in resolution
    else:
        assert "мой ключ упал в ручей" in first["next_hook"]
        assert "ключ, упавший в ручей" in introduction
        assert "Он подошёл к дверце каменного домика" in resolution
    assert "лепка из глины" in first["story_text"] and "в горах" in first["story_text"]
    assert "горыа" not in first["story_text"] and "глиныом" not in first["story_text"]


@pytest.mark.parametrize("as_chapters", [False, True], ids=["backend", "chapter-manuscript"])
def test_review_refuses_a_different_version_and_requires_observations(as_chapters):
    story = {"title": "Два следа", "age": 7, "purpose": "confidence", "story_mode": "new",
             "next_hook": "За дверью показалась ещё одна лапка."}
    if as_chapters:
        story["chapters"] = [{"title": "Дверь", "paragraphs": ["Друзья открыли дверь."]}]
    else:
        story["story_text"] = "Глава первая. Дверь\n\nДрузья открыли дверь."
    card = editorial_review.review_form(story)
    with pytest.raises(ValueError):
        editorial_review.reviewed(story, card)
    card["reviewer"] = "Independent test reader"
    for check in card["checks"].values():
        check.update(decision="pass", location="Конец эпизода", evidence="Тестовый пример.")
    assert editorial_review.reviewed(story, card)
    with pytest.raises(ValueError, match="другую версию"):
        editorial_review.reviewed({**story, "next_hook": "Другой финал."}, card)
    with pytest.raises(ValueError, match="другую версию"):
        editorial_review.reviewed({**story, "age": 4}, card)
    del card["checks"]["speech"]["evidence"]
    with pytest.raises(ValueError, match="наблюдение"):
        editorial_review.reviewed(story, card)
    card["checks"]["speech"].update(decision="revise", evidence="Уточнить, кто открыл дверь.")
    assert not editorial_review.reviewed(story, card)
    del card["checks"]["ending"]
    with pytest.raises(ValueError, match="восьми"):
        editorial_review.reviewed(story, card)


def test_signoff_is_bound_to_the_rubric_as_well_as_the_manuscript():
    draft = {"title": "По следам", "story_text": "Тестовая рукопись.",
             "purpose": "friendship", "story_mode": "new"}
    card = editorial_review.review_form(draft)
    card["reviewer"] = "Independent test reader"
    for item in card["checks"].values():
        item.update(decision="pass", location="Первая сцена", evidence="Наблюдение из рукописи.")
    assert editorial_review.reviewed(draft, card)
    old = {k: v for k, v in card.items() if k != "review_schema"}
    old["checks"] = {k: v for k, v in old["checks"].items() if k != "opening"}
    with pytest.raises(ValueError, match="другим критериям"):
        editorial_review.reviewed(draft, old)
    assert old["manuscript_sha256"] == card["manuscript_sha256"]
    card["checks"]["ending"]["criterion"] = "Достаточно назвать следующую тему."
    with pytest.raises(ValueError, match="формулировка критерия"):
        editorial_review.reviewed(draft, card)


@pytest.mark.parametrize("episode,old_thread,payoff", [
    (2, "А на последней доске моста проступила новая стрелка. Прежде все значки указывали "
        "путь на другой берег. Эта показывала прямо под мост.", "зацепилась за сучок"),
    (3, "Утром на сером камешке зеленели три крошечных следа. "
        "Пока друзья их пересчитывали, появился четвёртый.", "следы сбежали с камешка"),
])
def test_previous_edition_threads_still_start_the_expected_continuation(episode, old_thread, payoff):
    story = text_service._template_fallback(form(episode_number=episode,
                                                   previous_memory={"open_threads": [old_thread]}))
    assert payoff in story["story_text"].split("\n\n", 2)[1]


def test_a_corrected_display_name_keeps_the_saved_adventure():
    first = text_service._template_fallback(form(child_name="Ника"))
    # The second name alone would select another plot at the new episode number.
    changed = form(child_name="Вероника", episode_number=2)
    assert text_service._template_fallback(changed)["next_hook"] == first["next_hook"]
    following = text_service._template_fallback({**changed, "previous_memory": first["memory"]})
    assert "Вероника, я вижу твою тень" in following["story_text"]
    assert following["next_hook"] != first["next_hook"]


def test_renderer_prints_the_story_clue_once_without_a_purchase_prompt(tmp_path, monkeypatch):
    monkeypatch.setattr(text_service.settings, "text_provider", "template")
    story = text_service.generate_story_payload(form())
    monkeypatch.setattr(pdf_service.settings, "stories_dir", str(tmp_path))
    pdf_service.generate_pdf(story["title"], story["story_text"], [],
                             child_name="Ренэ", next_hook=story["next_hook"])
    text = " ".join(" ".join(page.extract_text().split()) for page in PdfReader(
        next(tmp_path.glob("*.pdf"))).pages)
    assert text.count(story["next_hook"]) == 1
    assert "Хочешь ещё одну сказку" not in text


@pytest.mark.parametrize("purpose", editorial_review.PURPOSES)
def test_order_drives_the_action_and_keeps_narrative_and_illustration_distinct(purpose):
    params = form(purpose=purpose, image_style="ink", favorite_color="малахитовый",
                  parent_note="В начале тихо звенит колокольчик.")
    prompt = text_service._prompt(params)
    assert editorial_review.PURPOSES[purpose] in prompt
    assert text_service._PURPOSE_HINTS[purpose] in prompt
    assert not any(hint in prompt for key, hint in text_service._PURPOSE_HINTS.items() if key != purpose)
    assert "Литературный жанр: сказка о природе" in prompt
    assert "Изобразительный стиль для художника: ink" in prompt
    for key in ("child_name", "favorite_animal", "favorite_color", "favorite_place", "hobby", "parent_note"):
        assert params[key] in prompt
    assert prompt.index("4. Развязка") < prompt.index("Только затем напиши отдельный next_hook")


@pytest.mark.parametrize("age,technique", [(3, "повтор с вариацией"), (6, "две посильные попытки"),
                                             (10, "две разумные возможности")])
def test_age_changes_the_storytelling_task(age, technique):
    assert technique in text_service._prompt(form(age=age))


def test_bedtime_uses_a_safe_morning_hook_and_no_compulsory_plot_twist():
    arc = {"name": "Неподходящая погоня", "setup": "Погоня", "twist": "Срочно беги"}
    prompt = text_service._prompt(form(purpose="bedtime"), archetype=arc)
    assert "спокойно отложить до утра" in prompt and "Неподходящая погоня" not in prompt


def test_selected_book_is_the_only_canon_and_preserves_the_saved_appearance(monkeypatch):
    selected = {"title": "Мост из лучинок", "story_text": "Миша обвязал лучинки ниткой.",
                "next_hook": "За мостом ветер перевернул белый листок."}
    memory = {"char_desc": "approved appearance of the child and the owl",
              "open_threads": ["Кому принадлежит нитка?"],
              "editorial_brief": {"parent_note_sha256": "old-private-fingerprint"}}
    note = "Родитель просит показать, как герой пробует ещё раз."
    data = form(story_mode="continue", episode_number=3, previous_story=selected,
                previous_memory=memory, previous_recap=["Факт выбранной книги."],
                purpose="confidence", parent_note=note, image_style="ink", require_personalized_text=True)
    calls = []

    def author(payload, *, archetype):
        assert archetype is None
        calls.append(text_service._prompt(payload, archetype=archetype))
        return text_service._template_fallback(form())

    monkeypatch.setattr(text_service.settings, "text_provider", "openrouter")
    monkeypatch.setattr(text_service, "_call_openrouter", author)
    story = text_service.generate_story_payload(data)
    assert len(calls) == 1
    assert all(value in calls[0] for value in selected.values())
    assert "Факт выбранной книги." in calls[0]
    assert "old-private-fingerprint" not in calls[0] and "Возможный сюжетный ход" not in calls[0]
    assert memory == data["previous_memory"] and selected == data["previous_story"]
    assert story["char_desc"] == story["memory"]["char_desc"] == memory["char_desc"]
    brief = story["memory"]["editorial_brief"]
    assert brief["parent_note_sha256"] == editorial_review.digest(note)
    assert note not in json.dumps(brief, ensure_ascii=False)
    assert brief["previous_sha256"] == editorial_review.digest(selected)
    assert editorial_review.review_form(story, previous=selected)["editorial_brief"] == brief


def test_new_order_discards_foreign_story_and_starts_at_episode_one(monkeypatch):
    archive = {"title": "Чужая книга", "story_text": "Тайное место.", "next_hook": "Тайное письмо."}
    data = form(story_mode="new", purpose="creativity", episode_number=5, style="auto",
                previous_story=archive, previous_recap=["Чужая запись."],
                previous_memory={"char_desc": "another person's appearance",
                                 "world_name": "Чужая страна."}, require_personalized_text=True)

    def author(payload, *, archetype):
        assert payload["episode_number"] == 1 and payload["style"] == "magical"
        assert payload["previous_memory"] == {} and payload["previous_story"] is None
        assert payload["previous_recap"] == []
        prompt = text_service._prompt(payload, archetype)
        assert not any(fragment in prompt for fragment in (*archive.values(), "Чужая запись.", "Чужая страна."))
        return text_service._template_fallback(form())

    monkeypatch.setattr(text_service.settings, "text_provider", "openrouter")
    monkeypatch.setattr(text_service, "_call_openrouter", author)
    result = text_service.generate_story_payload(data)
    assert result["memory"]["char_desc"] != "another person's appearance"
    assert "previous_sha256" not in result["memory"]["editorial_brief"]
    assert result["memory"]["editorial_brief"]["style"] == "auto"
    assert data["episode_number"] == 5 and data["previous_story"] == archive


@pytest.mark.parametrize("provider", ["template", "openrouter"])
def test_paid_order_never_receives_the_archived_examples(monkeypatch, provider):
    monkeypatch.setattr(text_service.settings, "text_provider", provider)
    monkeypatch.setattr(text_service.settings, "backup_text_provider", "template")
    calls = []

    def unavailable(*args, **kwargs):
        calls.append("failure")
        raise RuntimeError("simulated outage")

    monkeypatch.setattr(text_service, "_call_openrouter", unavailable)
    monkeypatch.setattr(text_service, "_call_openai_direct", unavailable)
    with pytest.raises(text_service.PersonalizedTextUnavailable):
        text_service.generate_story_payload(form(story_mode="new", purpose="confidence",
                                                require_personalized_text=True))
    assert len(calls) == (0 if provider == "template" else 2)


def test_budget_stop_never_calls_a_second_provider(monkeypatch):
    monkeypatch.setattr(text_service.settings, "text_provider", "openrouter")

    def stop(*args, **kwargs):
        raise cost_guard.CostGuardError("synthetic control")

    monkeypatch.setattr(text_service, "_call_openrouter", stop)
    monkeypatch.setattr(text_service, "_call_openai_direct", lambda *a, **kw: pytest.fail("budget stop"))
    with pytest.raises(text_service.PersonalizedTextUnavailable):
        text_service.generate_story_payload(form(story_mode="new", purpose="friendship",
                                                require_personalized_text=True))


@pytest.mark.parametrize("defect", ["hook", "duplicate", "old_hook", "memory", "recap", "chapters", "images"])
def test_paid_manuscript_requires_a_complete_episode_and_usable_series_memory(monkeypatch, defect):
    previous = {"title": "Предыдущая история", "story_text": "Предыдущий эпизод.", "next_hook": "Жду ответа."}
    answer = text_service._template_fallback(form())
    if defect == "duplicate":
        answer["story_text"] += "\n\n" + answer["next_hook"]
    elif defect == "old_hook":
        answer["memory"]["open_threads"] = [previous["next_hook"]]
    elif defect == "memory":
        answer["memory"]["world_state"]["resolved"] = []
    elif defect == "chapters":
        answer["story_text"] = "Незавершённый рассказ."
    elif defect == "images":
        answer["image_prompts"] = ["cover"]
    else:
        answer["next_hook" if defect == "hook" else "recap"] = None
    monkeypatch.setattr(text_service.settings, "text_provider", "openrouter")
    monkeypatch.setattr(text_service, "_call_openrouter", lambda *a, **kw: answer)
    with pytest.raises(text_service.PersonalizedTextUnavailable):
        text_service.generate_story_payload(form(story_mode="continue", episode_number=2,
                                                purpose="brave", previous_story=previous,
                                                require_personalized_text=True))


def test_editorial_cli_binds_purpose_selected_parent_and_every_criterion(tmp_path, monkeypatch):
    draft = {"title": "Дальше по тропе", "story_text": "Лена вернулась к старику.", "next_hook": "А кто постучал?"}
    parent = {"title": "Первая встреча", "story_text": "Старик попросил Лену принести книгу.", "next_hook": "До завтра."}
    params = {"purpose": "friendship", "age": 7, "story_mode": "continue", "parent_note": "Прочтём вдвоём."}
    paths = {key: tmp_path / (key + ".json") for key in ("draft", "brief", "prev", "card")}

    def save(key, value):
        paths[key].write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")

    def run(mode):
        monkeypatch.setattr(sys, "argv", ["editorial_review", str(paths["draft"]),
                            "--previous", str(paths["prev"]), "--brief", str(paths["brief"]),
                            mode, str(paths["card"])])
        return editorial_review.main()

    for key, value in (("draft", draft), ("prev", parent), ("brief", params)):
        save(key, value)
    assert run("--output") == 0
    card = json.loads(paths["card"].read_text(encoding="utf-8"))
    assert card["review_schema"] == "legendkids.editorial-review/3" and len(card["checks"]) == 8
    assert "Прочтём вдвоём." not in paths["card"].read_text(encoding="utf-8")
    assert run("--review") == 2
    card["reviewer"] = "Тестовый читатель"
    for item in card["checks"].values():
        item.update(decision="pass", location="Глава 4", evidence="Поступок героя.")
    save("card", card)
    assert run("--review") == 0
    card["checks"]["resolution"]["decision"] = "revise"
    save("card", card)
    assert run("--review") == 1
    save("prev", {**parent, "story_text": "На самом деле Лена осталась дома."})
    assert run("--review") == 2
    save("prev", parent)
    save("brief", {**params, "purpose": "bedtime"})
    assert run("--review") == 2


def test_archived_book_needs_readable_text_but_can_lack_a_title_or_separate_hook():
    old = {"title": None, "story_text": "Герой дошёл до калитки.", "next_hook": None}
    params = form(story_mode="continue", previous_story=old, purpose="brave", episode_number=2)
    assert "Герой дошёл до калитки" in text_service._prompt(params)
    assert editorial_review.order_brief(params, old)["previous_sha256"] == editorial_review.digest(
        {"title": "", "story_text": old["story_text"], "next_hook": ""})
    with pytest.raises(ValueError, match="текст"):
        editorial_review.order_brief(params, {**old, "story_text": ""})
    with pytest.raises(ValueError, match="предыдущ"):
        editorial_review.order_brief(params)
