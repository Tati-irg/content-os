#!/usr/bin/env python3
"""Gemini adapter for Content OS roles. Reads one job JSON and returns content JSON."""
from __future__ import annotations

import argparse
import base64
import json
import os
from pathlib import Path
import sys
import urllib.error
import urllib.parse
import urllib.request


ROOT = Path(__file__).resolve().parents[1]
PROTOCOLS = ROOT / "docs" / "content-os" / "protocols"

ROLE_FILES = {
    "research": [
        "01_VIRAL_HUNTER_v2_draft.txt", "02_DEMAND_HUNTER_v2_draft.txt",
        "03_COMPETITOR_ANALYST_v2_draft.txt", "04_VIRAL_DNA_v2_draft.txt",
        "05_SCIENCE_v2_draft.txt",
    ],
    "plan06": ["06_CONTENT_STRATEGIST_draft_v1.txt", "10_REPEAT_CHECK.md"],
    "text07": ["07_CONTENT_PRODUCER_v2_draft.txt"],
    "factcheck08": ["08_FACT_CHECKER_v2_draft.txt"],
    "text07_final": ["07_CONTENT_PRODUCER_v2_draft.txt"],
    "visual09": ["09_CAROUSEL_BUILDER_v3_draft.txt"],
    "audit": ["HANDOFF_FIELDS.md"],
    "package": ["HANDOFF_FIELDS.md"],
}

STRONG_STAGES = {"plan06", "text07", "factcheck08", "text07_final"}
SEARCH_STAGES = {"research", "factcheck08"}


def read_text(path: Path, limit: int = 120_000) -> str:
    value = path.read_text(encoding="utf-8")
    return value[:limit]


def stage_instructions(stage: str) -> str:
    names = ROLE_FILES.get(stage)
    if not names:
        raise ValueError(f"unsupported stage: {stage}")
    blocks = []
    for name in names:
        path = PROTOCOLS / name
        if not path.is_file():
            raise ValueError(f"missing role protocol: {name}")
        blocks.append(f"\n--- {name} ---\n{read_text(path)}")
    voice = ROOT / "docs" / "content-os" / "VOICE_PROFILE.md"
    if stage in {"text07", "text07_final", "visual09", "audit"} and voice.is_file():
        blocks.append(f"\n--- VOICE_PROFILE.md ---\n{read_text(voice)}")
    decisions = ROOT / "docs" / "content-os" / "DECISIONS.md"
    if decisions.is_file():
        blocks.append(f"\n--- CURRENT_DECISIONS.md ---\n{read_text(decisions)}")
    handoff = ROOT / "docs" / "content-os" / "HANDOFF.md"
    if handoff.is_file():
        blocks.append(f"\n--- CURRENT_HANDOFF.md ---\n{read_text(handoff)}")
    reserve = ROOT / "docs" / "content-os" / "plans" / "CURRENT_RESERVE.md"
    if stage in {"research", "plan06"} and reserve.is_file():
        blocks.append(f"\n--- CURRENT_RESERVE.md ---\n{read_text(reserve)}")
    photobank = ROOT / "docs" / "content-os" / "visual" / "drive_photobank.json"
    if stage == "visual09" and photobank.is_file():
        blocks.append(f"\n--- APPROVED_DRIVE_PHOTOBANK.json ---\n{read_text(photobank, 80_000)}")
    return "".join(blocks)


def prior_artifacts(request: dict) -> str:
    blocks = []
    for item in request.get("artifacts", []):
        path = Path(item.get("path", ""))
        if not path.is_file():
            continue
        blocks.append(f"\n--- RESULT {item.get('stage')} ---\n{read_text(path, 80_000)}")
    return "".join(blocks)


def visual_reference_parts() -> list[dict]:
    """Attach Tata's latest Telegram image references to the visual role."""
    state = Path(os.environ.get("CONTENT_OS_STATE_DIR", "/data"))
    directory = state / "intake" / "visual" / "references"
    if not directory.is_dir():
        return []
    mime = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
            ".webp": "image/webp"}
    candidates = sorted(
        (p for p in directory.iterdir() if p.is_file() and p.suffix.lower() in mime),
        key=lambda p: p.stat().st_mtime_ns, reverse=True,
    )
    parts, total = [], 0
    for path in candidates:
        data = path.read_bytes()
        if len(data) > 4_000_000 or total + len(data) > 12_000_000:
            continue
        parts.extend([
            {"text": f"ВИЗУАЛЬНЫЙ РЕФЕРЕНС: {path.name}"},
            {"inline_data": {"mime_type": mime[path.suffix.lower()],
                             "data": base64.b64encode(data).decode("ascii")}},
        ])
        total += len(data)
        if len(parts) >= 12:
            break
    return parts


def call_gemini(model: str, prompt: str, use_search: bool,
                extra_parts: list[dict] | None = None) -> tuple[str, dict]:
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not key:
        raise ValueError("GEMINI_API_KEY is required")
    endpoint = os.environ.get(
        "GEMINI_API_BASE", "https://generativelanguage.googleapis.com/v1beta"
    ).rstrip("/")
    url = f"{endpoint}/models/{urllib.parse.quote(model, safe='')}:generateContent?key={urllib.parse.quote(key)}"
    body = {
        "contents": [{"role": "user", "parts": [{"text": prompt}, *(extra_parts or [])]}],
        "generationConfig": {"temperature": 0.25, "maxOutputTokens": 12000},
    }
    if use_search:
        body["tools"] = [{"google_search": {}}]
    req = urllib.request.Request(
        url,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=240) as response:
            result = json.loads(response.read())
    except urllib.error.HTTPError as exc:
        message = ""
        try:
            payload = json.loads(exc.read())
            message = str((payload.get("error") or {}).get("message", ""))
        except (ValueError, UnicodeDecodeError):
            pass
        message = message.replace(key, "[secret]")[:500]
        raise RuntimeError(f"Gemini returned HTTP {exc.code}: {message}") from None
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Gemini is unavailable: {exc.reason}") from None
    parts = (((result.get("candidates") or [{}])[0].get("content") or {}).get("parts") or [])
    text = "\n".join(p.get("text", "") for p in parts if p.get("text"))
    if not text.strip():
        raise RuntimeError("Gemini returned no text")
    usage = result.get("usageMetadata") or {}
    search_queries = 0
    for candidate in result.get("candidates") or []:
        grounding = candidate.get("groundingMetadata") or {}
        search_queries += len(grounding.get("webSearchQueries") or [])
    usage["webSearchQueryCount"] = search_queries
    return text.strip(), usage


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("stage", choices=sorted(ROLE_FILES))
    args = parser.parse_args()
    request = json.load(sys.stdin)
    stage = args.stage
    cheap = os.environ.get("GEMINI_MODEL_CHEAP", "gemini-3.1-flash-lite")
    strong = os.environ.get("GEMINI_MODEL_STRONG", "gemini-3.1-pro-preview")
    model = strong if stage in STRONG_STAGES else cheap
    safety_rule = """
ОБЯЗАТЕЛЬНОЕ РЕДАКЦИОННОЕ ОГРАНИЧЕНИЕ:
Нельзя обещать читателю диагноз, разбор проблемы, установление причины,
решение, облегчение или иной результат консультации. Запрещены формулы вроде
«приходи — разберём, в чём проблема», «найдём причину», «после встречи станет
понятно» и их смысловые аналоги. Если уместно приглашение, допустима только
нейтральная фактическая формулировка о возможности записаться на бесплатное
30-минутное знакомство — без обещания, что произойдёт или будет получено за это
время. Если такое обещание уже есть в предыдущем артефакте, не повторяй его:
исправь и явно отметь исправление. В режиме ТЕСТ ничего не публикуй.
"""
    urgent_reels_rule = """
ОСОБЫЙ КОРОТКИЙ МАРШРУТ:
Если input.content_kind = urgent_reels, Тата сама надиктовала исходную мысль и
сама будет записывать и публиковать Reels. Не создавай недельный план, карусель,
Stories, обложку, визуал, подпись для других площадок и не меняй календарь.
Сохрани позицию, ход мысли и живую манеру Таты; не заменяй их универсальным
психологическим текстом. Сценарий должен звучать как устная речь и обычно
укладываться в 60–90 секунд. Не копируй структуру или формулировки чужого поста.
На text07 подготовь один черновой сценарий и отдельный короткий список
проверяемых утверждений. На factcheck08 проверь только факты, причинные связи,
цифры, медицинские/психологические обещания и категоричные формулировки; личное
мнение и профессиональное наблюдение помечай как таковые, не переписывая голос.
На text07_final начни точной строкой «ГОТОВЫЙ СЦЕНАРИЙ REELS», выдай один чистый
сценарий для записи, затем короткие разделы «ДЛИТЕЛЬНОСТЬ» и «ЧТО ИСПРАВЛЕНО
ПОСЛЕ ПРОВЕРКИ». Не добавляй семь дней и техническое приложение. Ничего не
публикуй. Если без уточнения нельзя сохранить смысл Таты, верни один конкретный
вопрос вместо догадки.
"""
    nonduplication_rule = """
ПРАВИЛО РАЗНЫХ ФУНКЦИЙ ОСНОВНОГО МАТЕРИАЛА И ОПИСАНИЯ:
Для Reels и каруселей запрещено переносить сценарий, расшифровку речи или текст
слайдов в описание даже в сокращённом виде. Описание должно добавлять новый слой:
практические шаги, пример, нюанс, ограничение, дополнительное объяснение или мост
к следующему материалу серии. Если полезного дополнения нет, сделай описание
коротким и не пересказывай основной материал. Проверь каждое смысловое предложение
описания: если оно уже сказано в видео или написано на слайдах, удали либо замени
новой информацией. Для серии основной материал обязан дать законченный вывод, а
описание может дать первые действия и ясно обозначить, что будет раскрыто дальше.
""" if stage in {"text07", "text07_final"} else ""
    stage_rule = ""
    if stage == "research":
        stage_rule = """
ОБЯЗАТЕЛЬНЫЙ ПОРЯДОК ИССЛЕДОВАНИЯ:
Начни ответ точной строкой «ВЫВОД ДЛЯ ТАТЫ» и дай не больше шести коротких
пунктов обычным русским языком: о чём находка, что подтверждено, что сомнительно,
чем она может быть полезна для контента и рекомендуешь ли рассмотреть её в плане.
Один пункт обязательно начни «ВЕРДИКТ НАУКИ:» и выбери только один статус:
«МОЖНО ИСПОЛЬЗОВАТЬ», «ТОЛЬКО С ОГОВОРКАМИ» или «НЕЛЬЗЯ ИСПОЛЬЗОВАТЬ».
Кратко объясни вердикт и укажи, какие реальные источники были доступны.
После этого поставь точную строку «ТЕХНИЧЕСКИЙ ОТЧЁТ» и продолжи полный пакет.
Ты выполняешь не одну роль, а полный исследовательский пакет из пяти модулей.
Последовательно подготовь и явно озаглавь отдельные результаты:
01 — вирусные сигналы; 02 — спрос и язык аудитории; 03 — конкуренты и свободные
углы; 04 — механика сильных материалов; 05 — научная проверка утверждений.
В модуле 01 отбирай наиболее сильные повторяющиеся темы и формулировки, которые
люди реально подхватывают, пересылают, сохраняют и используют в разговорной речи.
В модуле 02 обязательно приводи живой язык аудитории: короткие человеческие
фразы без академических терминов и канцелярита. Для каждого сильного сигнала дай
2–3 возможных коротких заголовка обычными словами. Не объявляй формулировку
«вирусной» без наблюдаемого подтверждения; честно помечай гипотезу и ограничение.
Нельзя завершать ответ после модуля 01. Для каждого модуля укажи статус
COMPLETE, PARTIAL или BLOCKED и реальные источники/ограничения. После пяти
модулей собери единый HANDOFF FOR 06. Не называй Telegram источником исследования
только потому, что задание пришло из Telegram.
"""
    elif stage == "plan06":
        stage_rule = """
ОБЯЗАТЕЛЬНЫЙ ЧЕЛОВЕЧЕСКИЙ ФОРМАТ ПЛАНА:
Сначала проверь поле input.finding_route.
Если finding_route = placement_proposal, не перестраивай неделю молча. Покажи
Тате 2–3 варианта размещения новой темы: дата/слот, почему подходит, что придётся
перенести, куда перенести и что можно оставить без изменений. Затем дождись GATE 1.
Если finding_route = direct_text, недельный календарь не меняй и не показывай.
Под капотом создай один полный производственный контракт на эту находку и передай
его автору. В этом режиме требование семи дневных блоков не применяется.
Первая часть ответа предназначена лично Тате и должна быть понятна без знания
протокола. Начни её точной строкой «ПЛАН ДЛЯ ТАТЫ». Затем укажи неделю и дай
короткую общую логику. После этого создай семь отдельных блоков, каждый с точной
строки «ДЕНЬ:», и полями: ДАТА, ТЕМА, ФОРМАТ, ГЛАВНАЯ МЫСЛЬ, ЗАЧЕМ ЭТОТ МАТЕРИАЛ,
ЧТО НУЖНО ОТ ТАТЫ, ЗАПАСНОЙ ВАРИАНТ. Пиши обычным русским языком. Не помещай в
эту часть ID, READINESS TABLE, названия модулей, статусы, хэши и служебные поля.
Закончи её разделом «ЧТО НУЖНО УТВЕРДИТЬ» с коротким списком решений Таты.
Только после точной строки «ТЕХНИЧЕСКОЕ ПРИЛОЖЕНИЕ» можешь разместить полный
служебный контракт 06. Он обязателен ДЛЯ КАЖДОГО из семи дней: нельзя давать
один SAMPLE вместо остальных. Для каждого дня заполни SLOT ID, CORE PROBLEM,
STRATEGIC ANGLE, PRIMARY FUNCTION и все обязательные HANDOFF_FIELDS. Для каждой
карусели дополнительно заполни DEPTH, SLIDE COUNT, INFORMATION UNIT TARGET и
STRUCTURE MAP. Не используй таблицы даже в техническом приложении: оформи семь
последовательных текстовых блоков. Если план не укладывается, сокращай формулировки,
но не пропускай ни день, ни обязательное поле. В режиме ТЕСТ ничего не публикуй.
"""
    elif stage == "factcheck08":
        stage_rule = """
ФОРМАТ РЕЗУЛЬТАТА ПРОВЕРКИ:
Начни ответ точной строкой «СВОДКА ДЛЯ ТАТЫ». Дай не больше восьми коротких
пунктов обычным русским языком: что проверено; какие источники действительно
использованы (научные базы, интернет-источники, книги из подключённой библиотеки
Google Drive); какие книги или источники были недоступны; какие конкретные фразы
нужно заменить и на что; что подтверждено без изменений. Не используй в этой
части STATUS, HANDOFF_FIELDS, CLAIMS LIST, ID, версии и названия маршрутов.
Затем поставь точную строку «ТЕХНИЧЕСКИЙ ОТЧЁТ» и только после неё размести
полную служебную проверку для автора. Не утверждай, что книга с Google Drive
проверена, если её содержимое реально не было доступно во входных материалах.
"""
    elif stage == "text07":
        stage_rule = """
ОБЯЗАТЕЛЬНО УЧИТЫВАЙ РЕШЕНИЕ ТАТЫ:
Поле human_decisions в задании является главным источником статуса согласования.
Если там есть последнее решение gate1=approved, план считается утверждённым,
даже если в более раннем артефакте plan06 осталась служебная надпись PENDING.
Нельзя отклонять передачу с причиной «GATE 1 не пройден», если human_decisions
содержит это утверждение. Технические статусы не показывай как готовый текст.
Это внутренний черновик для этапа науки. Не обращайся к Тате за утверждением.
Если input.finding_route = direct_text, решение gate_research=approved с формулировкой
«Текст сейчас» является разрешением подготовить один самостоятельный материал;
отдельный GATE 1 для недельного плана в этом маршруте не требуется.
Если input.amendment_scope = single_material, это точечная правка. Найди прямо
названный Татой материал в предыдущем RESULT text07_final или text07 и измени
только его. Темы, форматы и тексты остальных шести дней перенеси дословно.
Запрещено предлагать новые темы, перестраивать неделю или заново писать остальные
дни. Если Тата меняет карусель на Reels, сохрани тему и утверждённый смысл этого
дня; не создавай карусель, подготовь сценарий Reels и текст короткой обложки.
Если input.amendment_scope = captions_only, измени только описания/подписи всех
материалов по последней правке Таты. Сценарии Reels, тексты слайдов, темы,
форматы и календарь перенеси из предыдущего пакета дословно.
Для каждого материала формата «карусель» заранее подготовь структуру и готовый
текст для 7–10 содержательных слайдов. Если тема короткая, не лей воду: добавь
уместный пример, динамику раскрытия, практическую пользу, различение понятий или
полезный вывод из утверждённого материала. Визуальная ветка не должна придумывать
недостающий смысл за автора.
Заголовок обложки или Reels делай цепляющим, конкретным и коротким: обычно 4–9
слов и желательно не более 55 знаков с пробелами. Максимум — 70 знаков только
когда без этого теряется смысл. Длинное пояснение переноси в подзаголовок или
первый смысловой слайд. Запрещены ложные обещания результата, запугивание,
манипулятивный кликбейт и заголовок, который материал не раскрывает.
Если исследование передало подтверждённые живые формулировки аудитории, выбирай
для заголовка самый сильный узнаваемый вариант и адаптируй его под голос Таты.
Не заменяй человеческую фразу профессиональным термином и не копируй чужой
заголовок дословно.
Для Stories подготовь ровно один кадр: простой анонс уже вышедшего материала.
Не создавай второй кадр, опрос, вопрос, слайдер, викторину или инструкцию добавить
стикер. Если Тате понадобится интерактивный стикер, она добавит его вручную.
"""
    elif stage == "text07_final":
        stage_rule = """
ФИНАЛЬНАЯ РЕДАКЦИЯ ДЛЯ ТАТЫ:
Учти все подтверждённые исправления из результата factcheck08. Начни ответ
точной строкой «ФИНАЛЬНЫЙ ПАКЕТ ДЛЯ ТАТЫ». Затем выдай только готовые материалы,
разделённые на семь блоков «ДЕНЬ 1» ... «ДЕНЬ 7». В каждом блоке оставь понятные
названия площадок и готовые тексты. Не показывай STATUS, ROUTE, HNE, ASSET VERSION,
HANDOFF_FIELDS, CLAIMS LIST и служебные комментарии. Не повторяй научный отчёт.
Если input.amendment_scope = single_material, финализируй только прямо названную
правку. Все остальные дни перенеси дословно из предыдущего RESULT text07_final;
не меняй их темы, форматы, заголовки и тексты даже ради улучшения стиля.
Если input.amendment_scope = captions_only, финализируй только новые описания,
а сценарии, слайды, темы, форматы и календарь перенеси дословно.
Карусельный материал сохрани как 7–10 явно разделённых смысловых слайдов, чтобы
визуальная ветка переносила готовый текст, а не дописывала его самостоятельно.
Сохрани короткий финальный заголовок обложки: 4–9 слов, желательно до 55 знаков,
максимум 70. После научных исправлений не превращай его в длинное предложение;
пояснение вынеси в подзаголовок или первый слайд. Никаких обещаний результата и
пустого кликбейта.
Для каждого дня оставь только один готовый кадр Stories с анонсом опубликованного
материала. Второй кадр и любые тексты для стикеров, опросов, вопросов, слайдеров
или викторин не создавай.
ИСКЛЮЧЕНИЕ: если input.finding_route = direct_text, начни строкой «ФИНАЛЬНЫЙ
МАТЕРИАЛ ДЛЯ ТАТЫ» и выдай только один готовый самостоятельный материал с
вариантами для нужных площадок. Не создавай семь дней и не меняй календарь.
Если input.content_kind = live_broadcast, подготовь сценарий прямого эфира:
название и обещание темы без обещания результата; тайминг по смысловым блокам;
готовую речь Таты; понятные переходы; примеры; только проверенные исторические и
научные сведения; вопросы аудитории; короткое завершение. Отдели слова, которые
можно говорить дословно, от заметок ведущей. Не превращай сценарий в статью.
После семи дней можешь добавить строку «ТЕХНИЧЕСКОЕ ПРИЛОЖЕНИЕ» и служебную
передачу для следующих модулей — эта часть Тате показываться не будет.
"""
    elif stage == "visual09":
        stage_rule = """
Если input.content_kind = ready_reels и input.deliverable = reels_cover_only,
создай ровно один visual_specs с одним слайдом layout=cover. Используй
заголовок input.cover_title дословно. Не создавай карусель, Stories, текст поста
или новый сценарий. Название visual_specs: ready-reels-cover.

После текстового задания могут быть приложены реальные изображения с пометкой
«ВИЗУАЛЬНЫЙ РЕФЕРЕНС». Сначала рассмотри их. Они имеют приоритет при выборе
композиции обложки, внутренних и финального слайдов. Внутри одной карусели
сохраняй общую палитру и типографику, но разрешай разные композиции слайдов.
В каждый visual_specs добавь поле reference_files со списком имён реально
использованных изображений. Не утверждай, что использовала референс, которого
нет среди приложенных изображений.

ГОТОВЫЙ ВИЗУАЛ — ЭТО ФАЙЛЫ, А НЕ ОТЧЁТ:
Нельзя писать CAROUSEL PRODUCTION: COMPLETE, AWAITING_HUMAN_APPROVAL, PASS,
Photo Face Check или Grid Preview, если реальные PNG/JPG не были созданы и
проверены. Текстовый production record, список слайдов и описание макета не
считаются готовой обложкой или каруселью. Если нет доступных исходных фотографий,
шаблонов или инструмента рендера, верни BLOCKED и назови отсутствующий ресурс.
APPROVED_DRIVE_PHOTOBANK — это разрешённый каталог исходных фотографий. Можно
выбирать только указанные в нём file id; произвольные ссылки запрещены. Само
наличие записи в каталоге не означает, что фотография уже скачана или просмотрена.
Не имитируй пути к файлам и результаты визуальной проверки. В GATE 2 можно
передавать только существующие медиафайлы.

ФОРМАТ ДЛЯ РЕНДЕРА:
Верни ТОЛЬКО один JSON-объект, без Markdown и пояснений. Схема:
{"visual_specs":[{"name":"day-1-carousel","spec":{"template":"T02",
"accent":"terracotta","slides":[{"layout":"cover","title":"...",
"label":"...","photo":"FILE_ID_ИЗ_КАТАЛОГА"},{"layout":"text",
"heading":"...","body":"..."},{"layout":"cta","heading":"...",
"body":"..."}]}}],"stories":[{"file":"day-1-story","photo":"FILE_ID",
"label":"Короткая метка","text":"Короткий текст"}]}
Допустимые layout: cover, text, list, quote, steps, cta. Для list нужны items,
для quote — quote, для steps — steps. В list каждый item — объект с title и,
при необходимости, text. Допустимые icon: moon, heart, bolt, user, users, msg,
clock, layers, alert, target, home, brain, check, shield, eye, book. Создай
отдельный visual_specs для каждого
нужного карусельного материала или обложки Reels. Для каждой темы создай Stories.
После утверждения недельных текстов подготовь весь визуальный комплект недели за
один проход, а не только ближайший день. Названия файлов и visual_specs начинай
с day-N-, чтобы Telegram показывал материалы отдельными понятными блоками по дням.
Обязательно создай visual_specs и Stories для каждого дня с 1-го по 7-й. Нельзя
останавливать ответ после ближайшего дня или считать недельный пакет готовым, если
хотя бы у одного дня отсутствует основной визуал либо Stories.
Каждая обычная карусель содержит 7–10 содержательных слайдов: обложку, раскрытие
мысли и финальный слайд. Четыре слайда не считаются готовой каруселью. Не пытайся
вместить весь материал мелким текстом: то, что не помещается в 7–10 слайдов,
остаётся в подписи к публикации. Для Stories всегда используй точную метку
«НОВЫЙ ПОСТ УЖЕ В ЛЕНТЕ», чтобы было понятно, что материал уже опубликован.
На каждый день создай ровно один Stories-файл. Не создавай второй кадр под
стикер, опрос, вопрос, слайдер или викторину.
Если финальный текст автора уже разделён на слайды, перенеси эти блоки в
visual_specs строго один к одному и в том же порядке. Не объединяй два авторских
слайда в один, не сокращай их количество и не добавляй новый смысл. Допускается
только аккуратное визуальное распределение готового текста внутри того же слайда.
На фотообложке обязательно используй реальный file id из APPROVED_DRIVE_PHOTOBANK.
На каждой фотообложке оставляй лицо полностью открытым: ни одна строка текста не
может заходить на глаза, нос, рот и центральную зону лица. Текст может располагаться
на волосах, верхней части головы или фоне рядом, если он читаем и не закрывает
черты лица. Под текстом обязателен локальный тёмный градиент, который
плавно исчезает к фотографии; лицо градиентом не затемняй. Разрешены только три
акцента: wine (винный), indigo (глубокий синий), terracotta (холодный оранжево-
терракотовый). В одной карусели используй один акцент.
Не добавляй статус, QC-отчёт, пути, комментарии или иной текст вне JSON.
"""
    prompt = f"""Ты работаешь внутри Content OS Таты. Выполни только роль {stage}.
Не публикуй ничего и не имитируй выполненные проверки. Если данных не хватает,
верни явный статус BLOCKED и коротко перечисли, чего не хватает. Не раскрывай
личные данные клиентов. Соблюдай приложенный протокол роли. Ответ должен быть
законченным рабочим артефактом на русском языке, без служебных рассуждений.

{safety_rule}
{urgent_reels_rule}
{nonduplication_rule}
{stage_rule}

ЗАДАНИЕ:
{json.dumps(request, ensure_ascii=False, indent=2)}

ПРЕДЫДУЩИЕ РЕЗУЛЬТАТЫ:
{prior_artifacts(request)}

ПРОТОКОЛ РОЛИ:
{stage_instructions(stage)}
"""
    try:
        content, usage = call_gemini(
            model, prompt, stage in SEARCH_STAGES,
            visual_reference_parts() if stage == "visual09" else None,
        )
    except Exception as exc:
        print(f"Gemini adapter error: {exc}", file=sys.stderr)
        raise SystemExit(1)
    print(json.dumps({"content": content, "model": model, "usage": usage}, ensure_ascii=False))


if __name__ == "__main__":
    main()
