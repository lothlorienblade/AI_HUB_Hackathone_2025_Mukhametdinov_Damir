# main.py
import asyncio
import logging
import re
import html
import base64
import httpx
from aiogram.types import BufferedInputFile
from config import (
    OAI_KEY, OPENAI_IMAGE_MODEL, OPENAI_IMAGE_SIZE,
    OPENAI_IMAGE_QUALITY, OPENAI_IMAGE_N,
    OPENAI_IMAGE_READ_TIMEOUT, OPENAI_IMAGE_CONNECT_TIMEOUT, OPENAI_IMAGE_RETRIES
)



from aiogram import Bot, Dispatcher, Router, F
from aiogram.filters import CommandStart
from aiogram.types import (
    Message,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyKeyboardMarkup,
    KeyboardButton,
)
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage

from datetime import datetime

from config import BOT_TOKEN, OAI_KEY, OAI_MODEL, USE_OPENAI, OPENAI_REQUEST_TIMEOUT, DEBUG_AI

from db import (
    init_db, save_user, get_user_name, get_user_setting, save_setting,
    add_task, list_tasks, list_active_tasks, mark_task_completed, list_completed_tasks,
    get_task, set_task_image_file_id, count_completed_today,
    list_completed_titles_today,  # <- добавили
)




# --- OpenAI client (sync) ---
# pip install openai>=1.51
from openai import OpenAI

router = Router()

# ===== FSM =====
class Register(StatesGroup):
    waiting_name = State()

class TaskAdd(StatesGroup):
    waiting_title = State()
    waiting_deadline = State()

# ===== UI builders =====
def make_settings_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="Научная фантастика", callback_data="setting:scifi")],
            [InlineKeyboardButton(text="Фентези",              callback_data="setting:fantasy")],
            [InlineKeyboardButton(text="Стимпанк",             callback_data="setting:steampunk")],
        ]
    )

def make_main_button_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="Главное меню", callback_data="main:open")]
        ]
    )

def make_main_menu_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="Добавить задачу", callback_data="task:add")],
            [InlineKeyboardButton(text="Мои задачи", callback_data="task:list")],
            [InlineKeyboardButton(text="Завершённые задачи", callback_data="task:completed:list")],
            [InlineKeyboardButton(text="Сменить любимый сеттинг", callback_data="setting:change")],
        ]
    )


def make_tasks_list_kb(rows) -> InlineKeyboardMarkup:
    """
    rows: iterable of (id, title, deadline, completed)
    Клавиатура со списком задач: одна кнопка = одна задача.
    Внизу — кнопка в главное меню.
    """
    buttons = []
    for i, (tid, title, deadline, completed) in enumerate(rows, start=1):
        deadline_tag = f"[{deadline}]" if deadline else ""
        text = f"{i}. {deadline_tag} {title}".strip()
        # прибираем лишние пробелы и длинные строки
        text = re.sub(r"\s+", " ", text)
        if len(text) > 64:
            text = text[:61] + "…"
        buttons.append([InlineKeyboardButton(text=text, callback_data=f"task:open:{tid}")])

    buttons.append([InlineKeyboardButton(text="Главное меню", callback_data="main:open")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)

def make_back_to_list_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="назад", callback_data="task:list")]
        ]
    )

def make_persistent_main_button_kb() -> ReplyKeyboardMarkup:
    # persist: закрепляет кнопку внизу чата, пока её явно не уберёшь
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="Главное меню")]],
        resize_keyboard=True,
        is_persistent=True,
        input_field_placeholder="Нажми «Главное меню» или напиши задачу…",
        selective=False,
    )

def make_completed_list_kb(rows) -> InlineKeyboardMarkup:
    """
    Клавиатура со списком завершённых задач (последние сверху).
    """
    buttons = []
    for i, (tid, title, deadline, completed) in enumerate(rows, start=1):
        text = f"{i}. ✅ [{deadline}] {title}"
        if len(text) > 64:
            text = text[:61] + "…"
        buttons.append([InlineKeyboardButton(text=text, callback_data=f"task:open:{tid}")])

    buttons.append([InlineKeyboardButton(text="Главное меню", callback_data="main:open")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def make_back_to_completed_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="назад", callback_data="task:completed:list")]
        ]
    )


def make_task_card_kb(task_id: int, completed: bool) -> InlineKeyboardMarkup:
    """
    Кнопки под карточкой задачи.
    Если задача не завершена — даём «Завершить задачу» и «назад» в активные.
    Если завершена — только «назад» в завершённые.
    """
    if not completed:
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="Завершить задачу", callback_data=f"task:done:{task_id}")],
                [InlineKeyboardButton(text="назад", callback_data="task:list")],
            ]
        )
    else:
        return make_back_to_completed_kb()

def make_cancel_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="Отмена", callback_data="task:add:cancel")]
        ]
    )


# ===== Helpers =====
def _style_human(code: str) -> str:
    return {
        "scifi": "научная фантастика",
        "fantasy": "фэнтези",
        "steampunk": "стимпанк",
        "russian_folk": "русский фольклор",
        None: "фэнтези"
    }.get(code, "фэнтези")

def _generate_title_and_description(setting_code: str, original_title: str) -> tuple[str, str]:
    """
    Пытается сгенерировать новое название и описание задачи в выбранном стиле.
    На любой ошибке — логируем причину и возвращаем безопасный фолбэк.
    """
    import logging
    if not USE_OPENAI:
        return original_title.strip(), f"Задача: {original_title.strip()}."

    client = OpenAI(api_key=OAI_KEY)
    style = _style_human(setting_code)
    base_title = (original_title or "").strip()
    if not base_title:
        base_title = "Без названия"

    title_prompt = (
        "Перепиши данное название бытовой задачи в стиле «{style}». "
        "Сохрани смысл, сделай формулировку уместной для выбранного сеттинга, немного комично/эпично. "
        "Коротко, без кавычек и эмодзи.\n\n"
        "Задача: \"{title}\""
    ).format(style=style, title=base_title)

    desc_prompt = (
        "На основе бытовой задачи ниже напиши короткое художественное описание (2–3 предложения) "
        "в стиле «{style}». Передай суть того, что предстоит сделать, добавь лёгкий юмор/эпичность, "
        "но оставайся понятным. Без списков, без кавычек, без эмодзи.\n\n"
        "Задача: \"{title}\""
    ).format(style=style, title=base_title)

    new_title = base_title
    description = f"Задача: {base_title}."

    try:
        t = client.chat.completions.create(
            model=OAI_MODEL,
            temperature=0.7,
            timeout=OPENAI_REQUEST_TIMEOUT,
            messages=[
                {"role": "system", "content": "Ты — лаконичный нейминг-редактор."},
                {"role": "user", "content": title_prompt},
            ],
        )
        draft = (t.choices[0].message.content or "").strip()
        if draft:
            new_title = draft.splitlines()[0].strip().strip('«»"')
    except Exception as e:
        logging.exception("OpenAI title generation failed: %s", e)

    try:
        d = client.chat.completions.create(
            model=OAI_MODEL,
            temperature=0.7,
            timeout=OPENAI_REQUEST_TIMEOUT,
            messages=[
                {"role": "system", "content": "Ты — писатель коротких художественных абзацев без лишней воды."},
                {"role": "user", "content": desc_prompt},
            ],
        )
        draft = (d.choices[0].message.content or "").strip()
        if draft:
            description = draft
    except Exception as e:
        logging.exception("OpenAI description generation failed: %s", e)

    return new_title, description

def _generate_day_summary(titles: list[str]) -> str:
    """
    Генерация комичного и эпичного описания дня по списку названий завершённых задач.
    Использует тот же OAI_MODEL; клиент создаём локально.
    """
    if not titles:
        return ""

    from openai import OpenAI
    client = OpenAI(api_key=OAI_KEY)

    joined = "; ".join(t.strip() for t in titles if t and t.strip())
    user_prompt = (
        "Создай описание дня человека, который завершил сегодня задачи со следующими названиями: "
        f"{joined}. Описание дня должно быть комичным и епичным."
    )

    try:
        d = client.chat.completions.create(
            model=OAI_MODEL,
            temperature=0.7,
            timeout=OPENAI_REQUEST_TIMEOUT,
            messages=[
                {"role": "system", "content": "Ты — остроумный летописец, пишешь коротко и увлекательно."},
                {"role": "user", "content": user_prompt},
            ],
        )
        text = (d.choices[0].message.content or "").strip()
        return re.sub(r"\n{3,}", "\n\n", text)
    except Exception as e:
        logging.exception("Day summary generation failed: %s", e)
        return ""


# ===== Handlers =====
@router.message(CommandStart())
async def on_start(message: Message, state: FSMContext) -> None:
    user_id = message.from_user.id
    name = await asyncio.to_thread(get_user_name, user_id)

    if name:
        now_hm = datetime.now().strftime("%H:%M")
        n = await asyncio.to_thread(count_completed_today, user_id)
        # titles за сегодня
        titles_today = await asyncio.to_thread(list_completed_titles_today, user_id)
        summary = await asyncio.to_thread(_generate_day_summary, titles_today) if titles_today else ""
        text = f'Привет, "{name}"!\n\nСейчас "{now_hm}", и за сегодня ты выполнил "{n}" задач!\n\n {summary}'
        await message.answer(text, reply_markup=make_main_menu_kb())
        await state.clear()
        return

    await message.answer(
        "Здравствуй! Ты в приложении Daily adventures!\n"
        "Помогу превратить рутину в маленькие приключения.\n\n"
        "Для начала скажи, как тебя зовут?"
    )
    await state.set_state(Register.waiting_name)

@router.message(Register.waiting_name, F.text.len() > 0)
async def on_name(message: Message, state: FSMContext) -> None:
    name = message.text.strip()
    user_id = message.from_user.id
    username = message.from_user.username
    await asyncio.to_thread(save_user, user_id, name, username)

    await message.answer(
        f"Приятно познакомиться, {name}! Выбери любимый сеттинг:",
        reply_markup=make_settings_kb()
    )
    await state.clear()

@router.message(Register.waiting_name)
async def on_name_invalid(message: Message) -> None:
    await message.answer("Отправь, пожалуйста, имя обычным текстом.")

@router.callback_query(F.data.startswith("setting:"))
async def on_setting(callback: CallbackQuery) -> None:
    await callback.answer()
    code = callback.data.split(":", 1)[1]
    await asyncio.to_thread(save_setting, callback.from_user.id, code)

    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass

    await callback.message.answer(
        "Отлично! Теперь добавляй свои дела, а я переодену их под выбранный мир "
        "(<i>и подскажу, что на самом деле предстоит</i>).",
        parse_mode="HTML",
        reply_markup=make_main_button_kb()
    )

@router.callback_query(F.data == "main:open")
async def on_main_open(callback: CallbackQuery) -> None:
    await callback.answer()
    user_id = callback.from_user.id
    name = await asyncio.to_thread(get_user_name, user_id)
    name = name or "друг"

    now_hm = datetime.now().strftime("%H:%M")
    n = await asyncio.to_thread(count_completed_today, user_id)

    # --- добавлено: берём названия завершённых задач за сегодня и генерим саммари
    titles_today = await asyncio.to_thread(list_completed_titles_today, user_id)
    summary = await asyncio.to_thread(_generate_day_summary, titles_today) if titles_today else ""
    suffix = f"\n\n{summary}" if summary else ""
    # ---

    text = f'Привет, "{name}"!\n\nСейчас "{now_hm}", и за сегодня ты выполнил "{n}" задач!{suffix}'
    await callback.message.answer(text, reply_markup=make_main_menu_kb())



@router.callback_query(F.data == "setting:change")
async def on_setting_change(callback: CallbackQuery) -> None:
    await callback.answer()
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await callback.message.answer("Выбери новый сеттинг:", reply_markup=make_settings_kb())

@router.callback_query(F.data == "task:add")
async def on_task_add_start(callback: CallbackQuery, state: FSMContext) -> None:
    await callback.answer()
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass

    await state.set_state(TaskAdd.waiting_title)
    await callback.message.answer("Введи исходное (обычное) название задачи")

@router.message(TaskAdd.waiting_title, F.text.len() > 0)
async def on_task_title(message: Message, state: FSMContext) -> None:
    title = message.text.strip()
    await state.update_data(title=title)
    await state.set_state(TaskAdd.waiting_deadline)
    await message.answer("Введи дедлайн задачи в формате hh:mm")

@router.message(TaskAdd.waiting_title)
async def on_task_title_invalid(message: Message) -> None:
    await message.answer("Пожалуйста, отправь название задачи обычным текстом.")

@router.message(TaskAdd.waiting_deadline, F.text.len() > 0)
async def on_task_deadline(message: Message, state: FSMContext) -> None:
    raw = message.text.strip()
    if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", raw):
        await message.answer("Неверный формат времени. Пример: 18:45\nПопробуй ещё раз в формате hh:mm")
        return

    data = await state.get_data()
    original_title = data.get("title", "").strip()
    if not original_title:
        await state.clear()
        await message.answer("Что-то пошло не так, начнём заново. Нажми «Добавить задачу».", reply_markup=make_main_menu_kb())
        return

    user_id = message.from_user.id
    setting_code = await asyncio.to_thread(get_user_setting, user_id)

    # Генерация AI-названия и описания — вне event loop
    ai_title, ai_desc = await asyncio.to_thread(_generate_title_and_description, setting_code, original_title)

    # Сохраняем (AI-название — основное)
    await asyncio.to_thread(add_task, user_id, ai_title, raw, ai_desc)

    # рисуем обложку
    await message.answer("Рисую обложку для задачи…")

    img_bytes = await generate_task_image(ai_title, ai_desc)
    if img_bytes:
        file = BufferedInputFile(img_bytes, filename=f"task_{user_id}_{raw.replace(':','')}.png")
        await message.answer_photo(photo=file, caption=f"«{ai_title}»\n\n{ai_desc}")
    else:
        await message.answer("Не вышло сгенерировать картинку сейчас. Задача сохранена без обложки.")


    await state.clear()
    await message.answer(
        "Готово! Задача добавлена:\n"
        f"• [{raw}] {ai_title}",
        reply_markup=make_main_menu_kb()
    )

@router.message(TaskAdd.waiting_deadline)
async def on_task_deadline_invalid(message: Message) -> None:
    await message.answer("Нужно время в формате hh:mm. Например: 09:30")

@router.callback_query(F.data == "task:list")
async def on_task_list(callback: CallbackQuery) -> None:
    await callback.answer()
    user_id = callback.from_user.id
    rows = await asyncio.to_thread(list_active_tasks, user_id)

    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass

    if not rows:
        txt = "Пока нет активных задач. Нажми «Добавить задачу», чтобы создать первую."
        await callback.message.answer(txt, reply_markup=make_main_menu_kb())
        return

    await callback.message.answer("Мои задачи (нажми, чтобы открыть карточку):", reply_markup=make_tasks_list_kb(rows))

@router.callback_query(F.data.startswith("task:open:"))
async def on_task_open(callback: CallbackQuery) -> None:
    await callback.answer()
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass

    user_id = callback.from_user.id
    try:
        tid = int(callback.data.split(":", 2)[2])
    except Exception:
        await callback.message.answer("Не удалось распознать задачу.", reply_markup=make_main_menu_kb())
        return

    row = await asyncio.to_thread(get_task, user_id, tid)
    if not row:
        await callback.message.answer("Задача не найдена или уже удалена.", reply_markup=make_main_menu_kb())
        return

    _id, title, description, deadline, _completed = row
    title = html.escape(title or "Без названия")
    description = html.escape(description or "—")
    deadline = html.escape(deadline or "—")

    text = f"<b>{title}</b>\n\n{description}\n\n<b>Дедлайн:</b> {deadline}"
    kb = make_task_card_kb(tid, bool(_completed))
    await callback.message.answer(text, parse_mode="HTML", reply_markup=kb)

@router.message(F.text.casefold() == "главное меню")
async def on_main_menu_button(message: Message, state: FSMContext) -> None:
    # Полностью повторяем /start: очищаем состояние и запускаем стартовый сценарий
    await state.clear()
    await on_start(message, state)


@router.message(F.text == "/diag_ai")
async def on_diag_ai(message: Message) -> None:
    """
    Быстрый тест генерации с текущим сеттингом пользователя.
    """
    import logging
    user_id = message.from_user.id
    setting_code = await asyncio.to_thread(get_user_setting, user_id)
    test_title = "Помыть посуду"

    try:
        ai_title, ai_desc = await asyncio.to_thread(_generate_title_and_description, setting_code, test_title)
        out = [
            f"Сеттинг: {_style_human(setting_code)}",
            f"Вход: {test_title}",
            f"AI-title: {ai_title}",
            f"AI-desc: {ai_desc}",
        ]
        if DEBUG_AI is True:
            out.append("\nПосмотри логи приложения, если что-то пошло не так (там будет traceback).")
        await message.answer("\n".join(out))
    except Exception as e:
        logging.exception("Diagnostics failed: %s", e)
        text = "Диагностика упала исключением."
        if DEBUG_AI is True:
            text += f"\nОшибка: {type(e).__name__}: {e}"
        await message.answer(text)

@router.callback_query(F.data == "task:completed:list")
async def on_task_completed_list(callback: CallbackQuery) -> None:
    await callback.answer()
    user_id = callback.from_user.id
    rows = await asyncio.to_thread(list_completed_tasks, user_id)

    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass

    if not rows:
        txt = "Завершённых задач пока нет."
        await callback.message.answer(txt, reply_markup=make_main_menu_kb())
        return

    await callback.message.answer("Завершённые задачи (последние сверху):", reply_markup=make_completed_list_kb(rows))

@router.callback_query(F.data.startswith("task:done:"))
async def on_task_done(callback: CallbackQuery) -> None:
    await callback.answer()
    user_id = callback.from_user.id
    try:
        tid = int(callback.data.split(":", 2)[2])
    except Exception:
        await callback.message.answer("Не удалось распознать задачу.", reply_markup=make_main_menu_kb())
        return

    ok = await asyncio.to_thread(mark_task_completed, user_id, tid)
    if not ok:
        await callback.message.answer("Похоже, задача уже завершена или не найдена.", reply_markup=make_main_menu_kb())
        return

    # обновлённый счётчик «сегодня выполнено»
    n_today = await asyncio.to_thread(count_completed_today, user_id)

    await callback.message.answer(
        f"Готово! Задача перенесена в «Завершённые задачи».\nСегодняшний счётчик: {n_today}",
        reply_markup=make_main_menu_kb()
    )

async def generate_task_image(title: str, description: str) -> bytes | None:
    """
    Делает запрос к OpenAI Images API.
    На первом проходе: 1024/high. На таймауте деградируем до 512/standard и ретраим.
    """
    prompt = (
        "Создай красочное и епичное изображение олицетворяющее данную задачу:\n\n"
        f"{title.strip()}\n\n{description.strip()}"
    )

    base_payload = {
        "model": OPENAI_IMAGE_MODEL,
        "prompt": prompt,
        "size": OPENAI_IMAGE_SIZE,
        "quality": OPENAI_IMAGE_QUALITY,
        "n": OPENAI_IMAGE_N,
    }
    headers = {
        "Authorization": f"Bearer {OAI_KEY}",
        "Content-Type": "application/json",
    }

    timeout = httpx.Timeout(
        connect=OPENAI_IMAGE_CONNECT_TIMEOUT,
        read=OPENAI_IMAGE_READ_TIMEOUT,
        write=OPENAI_IMAGE_CONNECT_TIMEOUT,
        pool=None,
    )

    async with httpx.AsyncClient(timeout=timeout) as client:
        # Пытаемся (1 + ретраи) раз, на таймауте снижаем качество/размер
        payload = dict(base_payload)
        for attempt in range(OPENAI_IMAGE_RETRIES + 1):
            try:
                r = await client.post(
                    "https://api.openai.com/v1/images/generations",
                    json=payload,
                    headers=headers,
                )
                r.raise_for_status()
                data = r.json()
                b64 = data["data"][0]["b64_json"]
                return base64.b64decode(b64)

            except (httpx.ReadTimeout, httpx.ConnectTimeout) as e:
                # если это не последняя попытка — деградируем и пробуем снова
                if attempt < OPENAI_IMAGE_RETRIES:
                    logging.warning(
                        "Images API timeout (%s). Downgrade params and retry (%d/%d)…",
                        type(e).__name__, attempt + 1, OPENAI_IMAGE_RETRIES
                    )
                    payload["size"] = "512x512"
                    payload["quality"] = "standard"
                    await asyncio.sleep(1.5 * (attempt + 1))
                    continue
                logging.exception("Image generation timed out after retries: %s", e)
                return None

            except httpx.HTTPStatusError as e:
                # полезно видеть тело ответа от OpenAI
                text = e.response.text
                logging.exception("Images API HTTP error %s: %s", e.response.status_code, text)
                return None

            except Exception as e:
                logging.exception("Image generation failed: %s", e)
                return None



async def main() -> None:
    logging.basicConfig(level=logging.INFO)
    init_db()

    bot = Bot(BOT_TOKEN)
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)

    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
