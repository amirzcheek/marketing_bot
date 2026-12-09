"""Машина состояний диалога заявки."""

import asyncio
import logging
import shutil
import tempfile
from datetime import date, datetime, timedelta
from html import escape
from pathlib import Path

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

from .config import Config
from .constants import (
    DEPARTMENTS,
    DEPARTMENTS_BY_CATEGORY,
    NO_DEADLINE,
    PRIORITIES,
    REQUEST_TYPES,
    STAFF_CATEGORIES,
    TASK_TYPE_CATEGORY,
    TELEGRAM_DOWNLOAD_LIMIT,
)
from .db import RequestsDB
from .departments import DepartmentRegistry
from .graph import GraphError, PlannerClient, sanitize_filename
from .llm import LLMClient
from .router import TicketRouter
from .storage import log_fallback, log_request
from .ticket import (
    CORP_EMAIL_FIELDS,
    CORP_EMAIL_KIND,
    Attachment,
    Ticket,
    clean_corp_field,
    corp_email_description,
    new_number,
    notification_html,
    planner_description,
    planner_title,
    request_card_html,
    summary_html,
    task_status,
    valid_phone,
)

log = logging.getLogger(__name__)

(
    MENU,
    TARGET,
    CATEGORY,
    DEPARTMENT,
    DEPARTMENT_OTHER,
    TASK_TYPE,
    TASK_TYPE_OTHER,
    DESCRIPTION,
    ATTACH_ASK,
    ATTACH_COLLECT,
    DEADLINE,
    PRIORITY,
    CONTACT,
    PHONE,
    CONFIRM,
    EDIT_MENU,
) = range(16)

# Учётная запись: подвид (корп. почта / другое) и анкета корп. почты.
# Новые состояния — строго после старых, чтобы номера сохранённых черновиков не сдвинулись.
ACC_KIND, ACC_FIELD = range(16, 18)

# ATTACH_ASK и PRIORITY в диалоге больше не используются (файлы принимаются на шаге
# описания, приоритет выводится из срока). Имена оставлены, чтобы номера состояний
# не сдвинулись: черновики, сохранённые PicklePersistence, хранят состояние числом.

MIN_DESCRIPTION_LEN = 10

# Сколько ждём фоновую обработку описания (LLM) в момент отправки заявки.
LLM_SUBMIT_WAIT = 15.0

MEDIA = filters.PHOTO | filters.Document.ALL | filters.VIDEO | filters.ANIMATION


# --- клавиатуры -------------------------------------------------------------


def _back_row(context: ContextTypes.DEFAULT_TYPE, normal_target: str) -> list[InlineKeyboardButton]:
    """Кнопка возврата. В режиме правки ведёт к сводке, иначе — на предыдущий шаг."""
    if _editing(context):
        return [InlineKeyboardButton("⬅️ К сводке", callback_data="nav:summary")]
    return [InlineKeyboardButton("⬅️ Назад", callback_data=f"nav:{normal_target}")]


def _menu_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("📝 Создать заявку", callback_data="menu:create")],
            [InlineKeyboardButton("📋 Мои заявки", callback_data="my:list:0")],
        ]
    )


def _targets_kb(context: ContextTypes.DEFAULT_TYPE) -> InlineKeyboardMarkup:
    router: TicketRouter = context.bot_data["router"]
    rows = [
        [InlineKeyboardButton(r.name, callback_data=f"tgt:{r.code}")]
        for r in router.targets()
    ]
    rows.append(_back_row(context, "menu"))
    return InlineKeyboardMarkup(rows)


def _category_kb(context: ContextTypes.DEFAULT_TYPE) -> InlineKeyboardMarkup:
    registry: DepartmentRegistry = context.bot_data["registry"]
    # если отдел-исполнитель один, шага выбора получателя не было — «Назад» ведёт в меню
    back = "menu" if registry.single_enabled is not None else "target"
    rows = [
        [InlineKeyboardButton(label, callback_data=f"cat:{key}")]
        for key, (label, _) in STAFF_CATEGORIES.items()
    ]
    rows.append(_back_row(context, back))
    return InlineKeyboardMarkup(rows)


def _req_category(context: ContextTypes.DEFAULT_TYPE) -> str:
    """Выбранная категория персонала заявителя (aup/pps). По умолчанию aup."""
    return context.user_data.get("req_category", "aup")


def _departments_kb(context: ContextTypes.DEFAULT_TYPE) -> InlineKeyboardMarkup:
    # список департаментов зависит от выбранной категории (АУП/ППС)
    depts = DEPARTMENTS_BY_CATEGORY.get(_req_category(context), DEPARTMENTS_BY_CATEGORY["aup"])
    rows = [
        [InlineKeyboardButton(label, callback_data=f"dep:{key}")]
        for key, (label, _) in depts.items()
    ]
    rows.append(_back_row(context, "category"))
    return InlineKeyboardMarkup(rows)


def _task_types_kb(context: ContextTypes.DEFAULT_TYPE) -> InlineKeyboardMarkup:
    """Кнопки типов — только те, что настроены у выбранного отдела-исполнителя."""
    registry: DepartmentRegistry = context.bot_data["registry"]
    ticket = _ticket(context)
    keys = registry.request_types(ticket.target_department) or ("other",)
    rows = [
        [InlineKeyboardButton(REQUEST_TYPES[key][0], callback_data=f"type:{key}")]
        for key in keys
        if key in REQUEST_TYPES
    ]
    rows.append(_back_row(context, _type_back(context)))
    return InlineKeyboardMarkup(rows)


def _type_back(context: ContextTypes.DEFAULT_TYPE) -> str:
    """Куда ведёт «Назад» с шага типа: к подразделению, если его спрашивали, иначе к отделу."""
    if context.user_data.get("asked_requester"):
        return "department"
    registry: DepartmentRegistry = context.bot_data["registry"]
    return "menu" if registry.single_enabled is not None else "target"


def _asks_deadline(context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Спрашивает ли выбранный отдел-исполнитель срок (ask_deadline в departments.yaml)."""
    registry: DepartmentRegistry = context.bot_data["registry"]
    dep = registry.get(_ticket(context).target_department)
    return dep.ask_deadline if dep else True


def _deadline_kb(context: ContextTypes.DEFAULT_TYPE) -> InlineKeyboardMarkup:
    today = date.today()

    def preset(text: str, days: int) -> InlineKeyboardButton:
        d = today + timedelta(days=days)
        return InlineKeyboardButton(f"{text} · {d:%d.%m}", callback_data=f"deadline:d:{days}")

    return InlineKeyboardMarkup(
        [
            [preset("🔴 Сегодня", 0), preset("Завтра", 1)],
            [preset("🗓 +3 дня", 3), preset("Неделя", 7)],
            [InlineKeyboardButton("✏️ Своя дата", callback_data="deadline:manual")],
            [InlineKeyboardButton("♾ Без срока", callback_data="deadline:none")],
            _back_row(context, "description"),
        ]
    )


def _attach_done_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("✅ Готово", callback_data="attach:done")]])


def _back_only_kb(context: ContextTypes.DEFAULT_TYPE, normal_target: str) -> InlineKeyboardMarkup:
    """Для шагов с вводом текста — на сообщении-подсказке только кнопка «Назад»."""
    return InlineKeyboardMarkup([_back_row(context, normal_target)])


def _confirm_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("✅ Отправить", callback_data="final:send")],
            [InlineKeyboardButton("👤 Изменить заявителя", callback_data="final:requester")],
            [InlineKeyboardButton("✏️ Исправить заявку", callback_data="final:edit")],
            [InlineKeyboardButton("❌ Отмена", callback_data="final:cancel")],
        ]
    )


def _edit_kb(ticket: Ticket) -> InlineKeyboardMarkup:
    desc_label = "Данные для почты" if ticket.is_corp_email else "Описание"
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("Тип обращения", callback_data="edit:type")],
            [InlineKeyboardButton(desc_label, callback_data="edit:description")],
            [InlineKeyboardButton("Материалы", callback_data="edit:attachments")],
            [InlineKeyboardButton("Срок", callback_data="edit:deadline")],
            [InlineKeyboardButton("⬅️ Назад к сводке", callback_data="edit:back")],
        ]
    )


def _requester_kb() -> InlineKeyboardMarkup:
    """Данные заявителя: подставляются из прошлой заявки, здесь их можно поменять."""
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("Подразделение", callback_data="edit:department")],
            [InlineKeyboardButton("Имя и контакт", callback_data="edit:contact")],
            [InlineKeyboardButton("Телефон", callback_data="edit:phone")],
            [InlineKeyboardButton("⬅️ Назад к сводке", callback_data="edit:back")],
        ]
    )


# --- утилиты ----------------------------------------------------------------


def _ticket(context: ContextTypes.DEFAULT_TYPE) -> Ticket:
    ticket = context.user_data.get("ticket")
    if ticket is None:
        ticket = Ticket()
        context.user_data["ticket"] = ticket
    return ticket


def _editing(context: ContextTypes.DEFAULT_TYPE) -> bool:
    return bool(context.user_data.get("editing"))


async def _send(update: Update, text: str, kb: InlineKeyboardMarkup | None) -> None:
    """Редактируем сообщение, если пришли по кнопке; иначе шлём новое (после ввода текста)."""
    if update.callback_query:
        await update.callback_query.edit_message_text(
            text, reply_markup=kb, parse_mode=ParseMode.HTML
        )
    else:
        await update.effective_message.reply_text(
            text, reply_markup=kb, parse_mode=ParseMode.HTML
        )


# --- показ шагов (одна функция на шаг — для движения и вперёд, и назад) ------


async def show_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data["editing"] = False
    context.user_data.setdefault("ticket", Ticket())
    await _send(
        update,
        f"👋 Здравствуйте, {escape(update.effective_user.first_name or 'коллега')}!\n\n"
        "Это бот приёма заявок <b>KNUS Service Desk</b>.\n\n"
        "Что хотите сделать?",
        _menu_kb(),
    )
    return MENU


async def show_target(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await _send(
        update,
        "<b>Шаг: отдел-исполнитель.</b> Кому адресована заявка?",
        _targets_kb(context),
    )
    return TARGET


async def show_category(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await _send(
        update,
        "<b>Шаг: категория.</b> Вы из АУП или ППС?\n"
        "<i>АУП — административно-управленческий персонал, ППС — профессорско-преподавательский состав.</i>",
        _category_kb(context),
    )
    return CATEGORY


async def show_department(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await _send(
        update,
        "<b>Шаг: ваше подразделение.</b> Откуда вы подаёте заявку?",
        _departments_kb(context),
    )
    return DEPARTMENT


async def show_task_type(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await _send(update, "<b>Шаг: тип обращения.</b> Что нужно?", _task_types_kb(context))
    return TASK_TYPE


async def show_description(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if _ticket(context).is_corp_email:
        # у заявки на почту вместо описания анкета — «Назад» со следующих шагов ведёт в её конец
        return await show_corp_field(update, context, len(CORP_EMAIL_FIELDS) - 1)
    await _send(
        update,
        "<b>Шаг: описание.</b> Опишите задачу: что нужно, для чего, пожелания по формату.\n\n"
        "📎 Фото, видео и документы можно прислать прямо сюда — с подписью-описанием "
        "или отдельными сообщениями, в любой момент до отправки заявки.",
        _back_only_kb(context, "type"),
    )
    return DESCRIPTION


# Типы обращения, у которых сначала выбирается подвид: новая корпоративная почта (анкета вместо описания)
# или другое (обычное описание). Текст шага и вторая кнопка свои у каждого типа.
ACCOUNT_KIND_TYPES: dict[str, tuple[str, str]] = {
    "account": ("учётная запись", "🔑 Другое: доступы, пароль, права"),
    "email": ("электронная почта", "✉️ Другое: вход, письма, настройка"),
}


async def show_account_kind(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    step, other = ACCOUNT_KIND_TYPES.get(_ticket(context).request_type, ACCOUNT_KIND_TYPES["account"])
    kb = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("📧 Новая корпоративная почта", callback_data=f"acc:{CORP_EMAIL_KIND}")],
            [InlineKeyboardButton(other, callback_data="acc:other")],
            _back_row(context, "type"),
        ]
    )
    await _send(
        update,
        f"<b>Шаг: {step}.</b> Что нужно?\n"
        "<i>Для новой корпоративной почты (@knus.edu.kz) бот попросит данные сотрудника "
        "как в удостоверении.</i>",
        kb,
    )
    return ACC_KIND


async def show_corp_field(update: Update, context: ContextTypes.DEFAULT_TYPE, index: int) -> int:
    """Шаг анкеты корпоративной почты: по одному полю за раз."""
    index = max(0, min(index, len(CORP_EMAIL_FIELDS) - 1))
    context.user_data["corp_step"] = index
    ticket = _ticket(context)
    data = ticket.extra.setdefault("corp_email", {})
    key, _, question, example = CORP_EMAIL_FIELDS[index]

    text = (
        f"<b>Корпоративная почта · {index + 1}/{len(CORP_EMAIL_FIELDS)}.</b> {question}\n"
        f"Например: <code>{escape(example)}</code>"
    )
    rows: list[list[InlineKeyboardButton]] = []
    if key == "dept" and ticket.department and not data.get("dept"):
        # чаще всего почту просят себе или коллеге из своего подразделения
        rows.append([InlineKeyboardButton(f"Как у меня: {_short(ticket.department, 40)}", callback_data="corp:same_dept")])
    if data.get(key):
        text += f"\n\nСейчас: <b>{escape(data[key])}</b>"
        rows.append([InlineKeyboardButton("✅ Оставить как есть", callback_data="corp:keep")])
    rows.append(_back_row(context, f"corp:{index - 1}" if index else "acc_kind"))
    await _send(update, text, InlineKeyboardMarkup(rows))
    return ACC_FIELD


async def show_deadline(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await _send(
        update,
        "<b>Шаг: срок.</b> К какому сроку нужно?\n"
        "<i>«Сегодня» — заявка уйдёт как срочная.</i>",
        _deadline_kb(context),
    )
    return DEADLINE


async def show_contact(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await _send(
        update,
        "<b>Имя и контакт.</b> Имя (и почта по желанию) для уточнений.\n"
        "Например: <code>Айгуль Смагулова, a.smagulova@knus.edu.kz</code>",
        _back_only_kb(context, "summary"),
    )
    return CONTACT


async def show_phone(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    back = "deadline" if _asks_deadline(context) else "description"
    await _send(
        update,
        "<b>Шаг: телефон.</b> Укажите номер телефона для связи (обязательно).\n"
        "Например: <code>+7 701 123 45 67</code>\n\n"
        "<i>Бот запомнит номер и в следующих заявках подставит его сам.</i>",
        _back_only_kb(context, back),
    )
    return PHONE


async def show_summary(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data["editing"] = False
    await _send(update, summary_html(_ticket(context)), _confirm_kb())
    return CONFIRM


# --- точки входа и навигация ------------------------------------------------


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data.clear()
    context.user_data["ticket"] = Ticket()
    return await show_menu(update, context)


async def open_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Возврат в главное меню из «Мои заявки» (точка входа — работает из любого состояния)."""
    await update.callback_query.answer()
    context.user_data.setdefault("ticket", Ticket())
    return await show_menu(update, context)


def _apply_target(context: ContextTypes.DEFAULT_TYPE, code: str) -> bool:
    """Записывает в заявку отдел-исполнителя из реестра. False — если отдела нет."""
    router: TicketRouter = context.bot_data["router"]
    route = router.route(code)
    if route is None:
        return False
    ticket = _ticket(context)
    ticket.target_department = route.code
    ticket.target_department_name = route.name
    ticket.planner_plan_id = route.plan_id
    ticket.assignees = list(route.assignees)
    ticket.route_key = route.code
    return True


async def _apply_profile(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Подставляет в новую заявку данные заявителя из его прошлой заявки.

    Чего в прошлой заявке нет (или заявка первая) — спросим по ходу диалога;
    имя по умолчанию берём из профиля Telegram. Поменять всё это можно в сводке.
    """
    ticket = _ticket(context)
    user = update.effective_user
    db: RequestsDB = context.bot_data["db"]
    last = await db.last_requester(user.id) or {}

    ticket.department = (last.get("department") or "").strip()
    ticket.requester_category = (last.get("requester_category") or "").strip()
    ticket.contact = (last.get("contact") or "").strip() or (user.full_name or "").strip()
    phone = (last.get("phone") or "").strip()
    ticket.phone = phone if valid_phone(phone) else ""


async def _after_target(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """После выбора отдела-исполнителя: подразделение спрашиваем, только если не знаем его."""
    if _ticket(context).department:
        return await show_task_type(update, context)
    context.user_data["asked_requester"] = True
    return await show_category(update, context)


async def menu_create(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.callback_query.answer()
    context.user_data["editing"] = False
    context.user_data["asked_requester"] = False
    # «Создать заявку» — всегда новая заявка: остатки брошенного черновика не тянем
    context.user_data["ticket"] = Ticket()
    await _apply_profile(update, context)
    registry: DepartmentRegistry = context.bot_data["registry"]

    # один включённый отдел — шаг выбора получателя незачем показывать
    single = registry.single_enabled
    if single is not None:
        _apply_target(context, single.code)
        return await _after_target(update, context)
    return await show_target(update, context)


async def target_chosen(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    code = query.data.split(":", 1)[1]
    if not _apply_target(context, code):
        await query.answer("Отдел недоступен", show_alert=True)
        return await show_target(update, context)

    if _editing(context):
        return await show_summary(update, context)
    return await _after_target(update, context)


async def category_chosen(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    code = query.data.split(":", 1)[1]
    if code not in STAFF_CATEGORIES:
        return await show_category(update, context)
    context.user_data["req_category"] = code
    # человекочитаемая метка категории для заявки (напр. «АУП»)
    label = STAFF_CATEGORIES[code][0].split(" ", 1)[-1] if " " in STAFF_CATEGORIES[code][0] else STAFF_CATEGORIES[code][0]
    _ticket(context).requester_category = label
    return await show_department(update, context)


_NAV = {
    "menu": show_menu,
    "target": show_target,
    "category": show_category,
    "department": show_department,
    "type": show_task_type,
    "acc_kind": show_account_kind,
    "description": show_description,
    "deadline": show_deadline,
    "summary": show_summary,
}


async def nav_back(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Кнопки «Назад»/«К сводке» — единый обработчик во всех состояниях."""
    query = update.callback_query
    await query.answer()
    target = query.data.split(":", 1)[1]
    if target.startswith("corp:"):
        try:
            index = int(target.split(":", 1)[1])
        except ValueError:
            index = 0
        return await show_corp_field(update, context, index)
    handler = _NAV.get(target, show_menu)
    return await handler(update, context)


# --- обработка выбора/ввода на шагах ----------------------------------------


async def department_chosen(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    key = query.data.split(":", 1)[1]
    depts = DEPARTMENTS_BY_CATEGORY.get(_req_category(context), DEPARTMENTS)
    _, full_name = depts.get(key) or DEPARTMENTS.get(key, ("", ""))

    if key == "other":
        await query.edit_message_text(
            "✏️ Введите название вашего департамента текстом:",
            reply_markup=_back_only_kb(context, "department"),
        )
        return DEPARTMENT_OTHER

    ticket = _ticket(context)
    ticket.department = full_name

    if _editing(context):
        return await show_summary(update, context)
    return await show_task_type(update, context)


async def department_other(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    text = (update.effective_message.text or "").strip()
    if not text:
        await update.effective_message.reply_text("Название не может быть пустым. Введите ещё раз:")
        return DEPARTMENT_OTHER

    ticket = _ticket(context)
    ticket.department = text[:200]

    if _editing(context):
        return await show_summary(update, context)
    return await show_task_type(update, context)


async def task_type_chosen(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    key = query.data.split(":", 1)[1]
    label, name = REQUEST_TYPES.get(key, ("", ""))

    if key == "other":
        await query.edit_message_text(
            "✏️ Опишите тип обращения одним-двумя словами:",
            reply_markup=_back_only_kb(context, "type"),
        )
        return TASK_TYPE_OTHER

    ticket = _ticket(context)
    ticket.request_type = key
    ticket.task_type = name
    ticket.category = TASK_TYPE_CATEGORY.get(key, "")  # метка применится только к плану маркетинга

    if key in ACCOUNT_KIND_TYPES:
        # подвид спрашиваем всегда, даже при правке: от него зависит, какие данные нужны
        return await show_account_kind(update, context)
    _drop_corp_email(ticket)

    if _editing(context) and ticket.description:
        return await show_summary(update, context)
    return await show_description(update, context)


def _drop_corp_email(ticket: Ticket) -> None:
    """Заявка перестала быть заявкой на почту: анкету и собранное из неё описание убираем."""
    if ticket.is_corp_email:
        ticket.description = ""
        ticket.description_normalized = ""
    ticket.extra.pop("account_kind", None)
    ticket.extra.pop("corp_email", None)


async def account_kind_chosen(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    kind = query.data.split(":", 1)[1]
    ticket = _ticket(context)

    if kind == CORP_EMAIL_KIND:
        return await show_corp_field(update, context, 0)

    _drop_corp_email(ticket)
    if _editing(context) and ticket.description:
        return await show_summary(update, context)
    return await show_description(update, context)


async def _corp_next(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Следующее поле анкеты; после последнего — заявка собрана, идём к сроку/телефону."""
    index = context.user_data.get("corp_step", 0) + 1
    if index < len(CORP_EMAIL_FIELDS):
        return await show_corp_field(update, context, index)

    ticket = _ticket(context)
    data = ticket.extra.get("corp_email") or {}
    missing = next((i for i, f in enumerate(CORP_EMAIL_FIELDS) if not data.get(f[0])), None)
    if missing is not None:
        return await show_corp_field(update, context, missing)

    ticket.extra["account_kind"] = CORP_EMAIL_KIND
    ticket.description = corp_email_description(data)
    # ФИО и латиница должны дойти до ДИТ буква в букву — LLM здесь не нужен
    _cancel_llm(context, update.effective_user.id)
    ticket.description_normalized = ""
    ticket.suggested_type = ""
    return await _after_description(update, context)


async def corp_field_entered(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    index = context.user_data.get("corp_step", 0)
    key = CORP_EMAIL_FIELDS[index][0]
    value, error = clean_corp_field(key, update.effective_message.text or "")
    if error:
        await update.effective_message.reply_text(error, parse_mode=ParseMode.HTML)
        return ACC_FIELD
    _ticket(context).extra.setdefault("corp_email", {})[key] = value
    return await _corp_next(update, context)


async def corp_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Кнопки анкеты: «Как у меня» (департамент заявителя) и «Оставить как есть»."""
    query = update.callback_query
    await query.answer()
    action = query.data.split(":", 1)[1]
    ticket = _ticket(context)
    index = context.user_data.get("corp_step", 0)
    key = CORP_EMAIL_FIELDS[index][0]
    if action == "same_dept" and key == "dept" and ticket.department:
        ticket.extra.setdefault("corp_email", {})["dept"] = ticket.department
    return await _corp_next(update, context)


async def task_type_other(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    text = (update.effective_message.text or "").strip()
    if not text:
        await update.effective_message.reply_text("Тип не может быть пустым. Введите ещё раз:")
        return TASK_TYPE_OTHER

    ticket = _ticket(context)
    ticket.request_type = "other"
    ticket.task_type = text[:100]
    ticket.category = ""  # произвольный тип метке не соответствует
    _drop_corp_email(ticket)

    if _editing(context) and ticket.description:
        return await show_summary(update, context)
    return await show_description(update, context)


async def description_entered(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    text = (update.effective_message.text or "").strip()
    if len(text) < MIN_DESCRIPTION_LEN:
        await update.effective_message.reply_text(
            "Слишком коротко — опишите задачу подробнее (что нужно, для чего, формат):"
        )
        return DESCRIPTION

    return await _description_done(update, context, text)


async def description_media(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Файл на шаге описания: сохраняем его, а подпись к нему считаем описанием."""
    message = update.effective_message
    note = _add_attachment(context, message)
    caption = (message.caption or "").strip()

    if len(caption) < MIN_DESCRIPTION_LEN:
        await message.reply_text(
            f"{note}\n\nТеперь опишите задачу текстом: что нужно, для чего, формат.",
            parse_mode=ParseMode.HTML,
        )
        return DESCRIPTION

    await message.reply_text(note, parse_mode=ParseMode.HTML)
    return await _description_done(update, context, caption)


async def _description_done(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str) -> int:
    ticket = _ticket(context)
    ticket.description = text[:4000]
    # LLM работает в фоне — человек идёт дальше, результат подставится при отправке
    _start_llm(context, update.effective_user.id, ticket)
    return await _after_description(update, context)


async def _after_description(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Описание (или анкета почты) готово: дальше срок, если отдел его спрашивает, иначе телефон/сводка."""
    ticket = _ticket(context)
    if _editing(context):
        return await show_summary(update, context)
    if _asks_deadline(context):
        return await show_deadline(update, context)
    _set_deadline(ticket, None)
    return await _after_deadline(update, context)


# --- обработка описания LLM (в фоне) ----------------------------------------


def _start_llm(context: ContextTypes.DEFAULT_TYPE, user_id: int, ticket: Ticket) -> None:
    """Запускает нормализацию описания и подсказку типа, не задерживая диалог.

    Задачи лежат в bot_data (он не сохраняется на диск): asyncio.Task не пиклится,
    в user_data ему нельзя.
    """
    _cancel_llm(context, user_id)  # описание переписали — прежний результат не нужен
    tasks: dict = context.bot_data.setdefault("llm_tasks", {})

    ticket.description_normalized = ""
    ticket.suggested_type = ""

    llm: LLMClient = context.bot_data["llm"]
    if not llm.enabled:
        return

    # подсказку типа ищем среди типов ВЫБРАННОГО отдела
    registry: DepartmentRegistry = context.bot_data["registry"]
    known = [
        REQUEST_TYPES[k][1]
        for k in registry.request_types(ticket.target_department)
        if k in REQUEST_TYPES and REQUEST_TYPES[k][1]
    ]
    description = ticket.description

    async def run() -> None:
        # оба запроса к LLM — параллельно, чтобы не ждать их по очереди
        normalized, suggested = await asyncio.gather(
            llm.normalize(description),
            llm.suggest_type(description, known),
        )
        if ticket.description != description:
            return  # пока считали, описание изменили
        if normalized:
            ticket.description_normalized = normalized
        if suggested:
            ticket.suggested_type = suggested

    tasks[user_id] = context.application.create_task(run())


def _cancel_llm(context: ContextTypes.DEFAULT_TYPE, user_id: int) -> None:
    previous = context.bot_data.setdefault("llm_tasks", {}).pop(user_id, None)
    if previous is not None and not previous.done():
        previous.cancel()


async def _await_llm(context: ContextTypes.DEFAULT_TYPE, user_id: int, number: str) -> None:
    """Перед отправкой даём фоновой обработке закончиться, но долго не ждём."""
    task = context.bot_data.get("llm_tasks", {}).pop(user_id, None)
    if task is None or task.done():
        return
    try:
        await asyncio.wait_for(asyncio.shield(task), timeout=LLM_SUBMIT_WAIT)
    except asyncio.TimeoutError:
        task.cancel()
        log.warning("Заявка %s: LLM не успел за %.0f с — отправляю исходное описание", number, LLM_SUBMIT_WAIT)
    except Exception:  # сбой LLM заявку не блокирует
        log.exception("Заявка %s: ошибка фоновой обработки описания", number)


# --- вложения ---------------------------------------------------------------


def _extract_attachment(message, index: int) -> Attachment | None:
    """Достаёт file_id/имя/размер из сообщения. Скачивания здесь нет."""
    if message.photo:
        photo = message.photo[-1]  # последний размер — самый крупный
        return Attachment(
            file_id=photo.file_id, kind="photo", file_name=f"photo_{index}.jpg", size=photo.file_size or 0
        )
    if message.document:
        doc = message.document
        return Attachment(
            file_id=doc.file_id,
            kind="document",
            file_name=doc.file_name or f"document_{index}",
            size=doc.file_size or 0,
        )
    if message.video:
        video = message.video
        return Attachment(
            file_id=video.file_id,
            kind="video",
            file_name=video.file_name or f"video_{index}.mp4",
            size=video.file_size or 0,
        )
    if message.animation:
        anim = message.animation
        return Attachment(
            file_id=anim.file_id,
            kind="animation",
            file_name=anim.file_name or f"animation_{index}.mp4",
            size=anim.file_size or 0,
        )
    return None


def _add_attachment(context: ContextTypes.DEFAULT_TYPE, message) -> str:
    """Добавляет файл из сообщения к заявке. Возвращает текст ответа (HTML)."""
    cfg: Config = context.bot_data["config"]
    ticket = _ticket(context)

    if len(ticket.attachments) >= cfg.max_attachments:
        return f"⚠️ Файл не добавлен: достигнут лимит в {cfg.max_attachments} файлов."

    attachment = _extract_attachment(message, len(ticket.attachments) + 1)
    if attachment is None:
        return "Это не файл. Пришлите фото, видео или документ."

    # Файл больше лимита getFile: переслать в чат по file_id сможем, скачать — нет.
    attachment.too_large = attachment.size > TELEGRAM_DOWNLOAD_LIMIT
    ticket.attachments.append(attachment)

    text = f"📎 Принято: <b>{escape(attachment.file_name)}</b> ({len(ticket.attachments)}/{cfg.max_attachments})"
    if attachment.too_large:
        text += (
            f"\n⚠️ Файл большой ({attachment.size_mb}) — он уйдёт в чат отдела, "
            "но не сохранится в общей папке. Если он важен, пришлите ссылкой в описании."
        )
    return text


async def extra_media(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Файл, присланный после описания или пока бот занят предыдущим сообщением
    (альбом приходит пачкой): добавляем к заявке, шаг диалога не меняем."""
    if _ticket(context).number:
        return  # заявка уже отправляется — к ней файл не попадёт
    await update.effective_message.reply_text(
        _add_attachment(context, update.effective_message), parse_mode=ParseMode.HTML
    )


async def attach_collect(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Пересбор материалов из сводки («Исправить заявку» → «Материалы»)."""
    await update.effective_message.reply_text(
        _add_attachment(context, update.effective_message),
        reply_markup=_attach_done_kb(),
        parse_mode=ParseMode.HTML,
    )
    return ATTACH_COLLECT


async def attach_done(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.callback_query.answer()
    return await show_summary(update, context)


# --- срок и приоритет -------------------------------------------------------


def _set_deadline(ticket: Ticket, day: date | None) -> None:
    """Срок и приоритет задаются вместе: «сегодня» — срочно, остальное — обычный."""
    ticket.deadline = day.strftime("%d.%m.%Y") if day else NO_DEADLINE
    key = "urgent" if day is not None and day <= date.today() else "normal"
    _, ticket.priority, ticket.priority_value = PRIORITIES[key]


async def _after_deadline(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """После срока — сразу сводка; телефон спрашиваем, только если ещё не знаем его."""
    if _editing(context) or valid_phone(_ticket(context).phone):
        return await show_summary(update, context)
    return await show_phone(update, context)


async def deadline_entered(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    text = (update.effective_message.text or "").strip()
    try:
        parsed = datetime.strptime(text, "%d.%m.%Y").date()
    except ValueError:
        await update.effective_message.reply_text(
            "❌ Не похоже на дату. Нужен формат <code>ДД.ММ.ГГГГ</code>, например <code>25.08.2026</code>.\n"
            "Или нажмите «Без срока».",
            reply_markup=_deadline_kb(context),
            parse_mode=ParseMode.HTML,
        )
        return DEADLINE

    if parsed < date.today():
        await update.effective_message.reply_text(
            "❌ Эта дата уже прошла. Введите дату не раньше сегодняшней:",
            reply_markup=_deadline_kb(context),
        )
        return DEADLINE

    _set_deadline(_ticket(context), parsed)
    return await _after_deadline(update, context)


async def deadline_manual(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Кнопка «Своя дата»: просим ввести дату вручную (с примером)."""
    query = update.callback_query
    await query.answer()
    await _send(
        update,
        "✏️ <b>Своя дата.</b> Введите дату в формате <code>ДД.ММ.ГГГГ</code>.\n"
        "Например: <code>30.11.2026</code>",
        _back_only_kb(context, "deadline"),
    )
    return DEADLINE


async def deadline_preset(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Быстрый выбор срока кнопкой: сегодня/завтра/+N дней."""
    query = update.callback_query
    await query.answer()
    try:
        days = int(query.data.split(":")[2])
    except (IndexError, ValueError):
        days = 0
    _set_deadline(_ticket(context), date.today() + timedelta(days=days))
    return await _after_deadline(update, context)


async def deadline_skipped(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    _set_deadline(_ticket(context), None)
    return await _after_deadline(update, context)


async def contact_entered(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    text = (update.effective_message.text or "").strip()
    if len(text) < 3:
        await update.effective_message.reply_text(
            "Контакт не может быть пустым. Укажите имя и телефон или почту:"
        )
        return CONTACT

    _ticket(context).contact = text[:300]
    return await _after_deadline(update, context)


async def phone_entered(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    text = (update.effective_message.text or "").strip()
    if not valid_phone(text):
        await update.effective_message.reply_text(
            "Нужен корректный номер телефона (не меньше 10 цифр). Введите ещё раз:\n"
            "Например: +7 701 123 45 67"
        )
        return PHONE

    _ticket(context).phone = text[:50]
    return await show_summary(update, context)


# --- сводка / правка / отправка --------------------------------------------


async def final_action(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    action = query.data.split(":", 1)[1]

    if action == "cancel":
        await query.edit_message_text("❌ Заявка отменена. Нажмите /start, чтобы начать заново.")
        context.user_data.clear()
        return ConversationHandler.END

    if action == "edit":
        await query.edit_message_text("Что исправить?", reply_markup=_edit_kb(_ticket(context)))
        return EDIT_MENU

    if action == "requester":
        await query.edit_message_text(
            "Что изменить в данных заявителя?\n"
            "Новые данные бот запомнит и подставит в следующих заявках.",
            reply_markup=_requester_kb(),
        )
        return EDIT_MENU

    return await _submit(update, context)


async def edit_choice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    field = query.data.split(":", 1)[1]

    if field == "back":
        return await show_summary(update, context)

    # editing=True → у всех шагов кнопка «Назад» превращается в «К сводке»
    context.user_data["editing"] = True

    if field == "department":
        return await show_category(update, context)
    if field == "type":
        return await show_task_type(update, context)
    if field == "description":
        if _ticket(context).is_corp_email:
            return await show_corp_field(update, context, 0)
        return await show_description(update, context)
    if field == "attachments":
        _ticket(context).attachments.clear()  # проще пересобрать список, чем удалять по одному
        await query.edit_message_text(
            "Прежние материалы убраны. Пришлите файлы заново и нажмите «Готово».\n"
            "Если материалы не нужны — сразу «Готово».",
            reply_markup=_attach_done_kb(),
        )
        return ATTACH_COLLECT
    if field == "deadline":
        return await show_deadline(update, context)
    if field == "contact":
        return await show_contact(update, context)
    if field == "phone":
        return await show_phone(update, context)

    return CONFIRM


async def _submit(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    cfg: Config = context.bot_data["config"]
    planner: PlannerClient | None = context.bot_data.get("planner")
    router: TicketRouter = context.bot_data["router"]

    ticket = _ticket(context)
    route = router.route(ticket.target_department)
    if route is not None:
        # на случай, если план не проставился раньше
        ticket.planner_plan_id = route.plan_id
        ticket.assignees = list(route.assignees)
        ticket.target_department_name = route.name
    if route is not None:
        notify_chats = route.notification_chat_ids
    else:
        notify_chats = (cfg.marketing_chat_id,) if cfg.marketing_chat_id else ()

    ticket.number = new_number(ticket.target_department)
    now = datetime.now()
    ticket.created_at = now.strftime("%d.%m.%Y %H:%M")
    user = update.effective_user
    ticket.tg_username = f"@{user.username}" if user.username else (user.full_name or "")
    ticket.tg_user_id = user.id

    await query.edit_message_text("⏳ Отправляю заявку…")

    if not ticket.deadline or not ticket.priority:
        _set_deadline(ticket, None)  # черновик старого сценария без срока/приоритета
    # краткое описание от LLM нужно для заголовка задачи — дожидаемся (недолго)
    await _await_llm(context, user.id, ticket.number)

    error: str | None = None
    if planner is None:
        error = "Planner отключён (PLANNER_ENABLED=false)"
        log.info("Заявка %s: Planner отключён, только локальный лог", ticket.number)
    elif not ticket.planner_plan_id:
        error = f"нет плана для отдела {ticket.target_department!r}"
        log.error("Заявка %s: %s", ticket.number, error)
    else:
        # сегмент: отдельный по типу обращения (напр. EDMS), иначе общий отдела
        bkt_id, bkt_name = route.bucket_for(ticket.request_type) if route else ("", "")
        try:
            created = await planner.create_task(
                plan_id=ticket.planner_plan_id,
                bucket_id=bkt_id,
                bucket_name=bkt_name,
                title=planner_title(ticket),
                due_date_iso=ticket.deadline_iso(),
                priority=ticket.priority_value,
                applied_categories=ticket.applied_categories(),
                assignees=ticket.assignees,
            )
            ticket.planner_task_id = created["id"]
            ticket.planner_task_url = created["url"]
            # связь юзер→заявка нужна для «Мои заявки»; пишем только при успехе в Planner
            db: RequestsDB = context.bot_data["db"]
            await db.add(ticket, now.isoformat(timespec="seconds"))
        except GraphError as exc:
            error = str(exc)
        except Exception as exc:  # неожиданная ошибка не должна ронять диалог
            log.exception("Неожиданная ошибка при создании задачи в Planner")
            error = repr(exc)

    # Отвечаем заявителю сразу — загрузка файлов в SharePoint его ждать не должна.
    if error and planner is not None:
        await query.message.reply_text(
            f"⚠️ Заявка <b>{escape(ticket.number)}</b> временно не сохранена — "
            "попробуйте позже или свяжитесь с отделом напрямую.\n"
            "Мы записали её у себя, она не потеряется.",
            parse_mode=ParseMode.HTML,
        )
    else:
        text = (
            f"✅ Заявка <b>{escape(ticket.number)}</b> принята!\n\n"
            f"<b>{escape(ticket.target_department_name or ticket.target_department)}</b> "
            f"получил уведомление и свяжется по контакту:\n"
            f"{escape(ticket.contact)}\n\n"
            f"Номер заявки пригодится, если будете уточнять статус."
        )
        if ticket.planner_task_url:
            text += (
                f'\n\n🔗 <a href="{escape(ticket.planner_task_url)}">'
                "Задача в Planner — отслеживать статус</a>"
            )
        await query.message.reply_text(text, parse_mode=ParseMode.HTML)

    # Быстрый путь: карточка и файлы по file_id — байты через бота не идут.
    await _notify_target(context, ticket, notify_chats)
    await _forward_attachments(context, ticket, notify_chats)

    # Медленный путь: каждый файл скачивается РОВНО ОДИН раз — ради SharePoint.
    if ticket.planner_task_id and ticket.uploadable:
        await _upload_attachments(context, ticket)

    # details пишем один раз — когда уже известен результат загрузки файлов.
    if ticket.planner_task_id:
        try:
            await planner.set_details(
                ticket.planner_task_id,
                planner_description(ticket),
                [(a.sharepoint_url, a.file_name) for a in ticket.uploaded],
            )
        except GraphError as exc:
            log.error(
                "Задача %s создана, но описание/вложения не записаны: %s", ticket.planner_task_id, exc
            )

    status = "planner_ok" if ticket.planner_task_id else ("local_only" if planner is None else "planner_failed")
    await log_request(cfg.requests_log_path, ticket, status)
    if error and planner is not None:
        await log_fallback(cfg.fallback_log_path, ticket, error)

    await query.message.reply_text(
        "Что дальше?",
        reply_markup=InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("📝 Отправить ещё одну заявку", callback_data="menu:create")],
                [InlineKeyboardButton("📋 Мои заявки", callback_data="my:list:0")],
            ]
        ),
    )
    # Пока грузились файлы, пользователь мог начать новую заявку — чужой ticket не трогаем.
    if context.user_data.get("ticket") is ticket:
        context.user_data.clear()
    return ConversationHandler.END


async def _forward_attachments(
    context: ContextTypes.DEFAULT_TYPE, ticket: Ticket, chat_ids: tuple[str, ...]
) -> None:
    """Пересылает файлы во все чаты отдела по file_id — без скачивания, мгновенно."""
    if not chat_ids or not ticket.attachments:
        return

    senders = {
        "photo": context.bot.send_photo,
        "document": context.bot.send_document,
        "video": context.bot.send_video,
        "animation": context.bot.send_animation,
    }
    for chat_id in chat_ids:
        for attachment in ticket.attachments:
            send = senders.get(attachment.kind, context.bot.send_document)
            caption = f"📎 Заявка {ticket.number} — {attachment.file_name}"
            try:
                await send(chat_id=chat_id, **{attachment.kind: attachment.file_id}, caption=caption)
            except TelegramError as exc:
                log.error(
                    "Заявка %s: не удалось переслать %s в чат %s: %s",
                    ticket.number,
                    attachment.file_name,
                    chat_id,
                    exc,
                )


async def _upload_attachments(context: ContextTypes.DEFAULT_TYPE, ticket: Ticket) -> None:
    """Скачивает файлы из Telegram (по разу) и грузит в библиотеку группы плана отдела."""
    planner: PlannerClient = context.bot_data["planner"]
    tmp_dir = Path(tempfile.mkdtemp(prefix=f"{ticket.number}_"))
    try:
        for attachment in ticket.uploadable:
            local_path = tmp_dir / sanitize_filename(attachment.file_name)
            try:
                tg_file = await context.bot.get_file(attachment.file_id)
                await tg_file.download_to_drive(local_path)
                attachment.sharepoint_url = await planner.upload_file(
                    local_path,
                    plan_id=ticket.planner_plan_id,
                    ticket_number=ticket.number,
                    file_name=attachment.file_name,
                )
                log.info("Заявка %s: %s загружен в SharePoint", ticket.number, attachment.file_name)
            except (GraphError, TelegramError, OSError) as exc:
                # Файл уже в чате отдела — заявку из-за этого не роняем.
                attachment.upload_error = str(exc)
                log.error(
                    "Заявка %s: не удалось загрузить %s в SharePoint: %s",
                    ticket.number,
                    attachment.file_name,
                    exc,
                )
            finally:
                local_path.unlink(missing_ok=True)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def build_actions_kb(actions: tuple[dict, ...], number: str) -> InlineKeyboardMarkup | None:
    """Кнопки смены статуса под уведомлением: act:<номер>:<индекс действия>."""
    if not actions:
        return None
    rows = [
        [InlineKeyboardButton(a["label"], callback_data=f"act:{number}:{i}")]
        for i, a in enumerate(actions)
    ]
    return InlineKeyboardMarkup(rows)


async def _notify_target(
    context: ContextTypes.DEFAULT_TYPE, ticket: Ticket, chat_ids: tuple[str, ...]
) -> None:
    if not chat_ids:
        log.warning(
            "Для отдела %r не задан notification_chat_id — уведомление о заявке %s не отправлено. "
            "Впиши chat_id в departments.yaml или <КОД>_CHAT_ID в .env.",
            ticket.target_department,
            ticket.number,
        )
        return
    # кнопки-действия исполнителя (если у отдела настроены actions и задача в Planner)
    registry: DepartmentRegistry = context.bot_data["registry"]
    dep = registry.get(ticket.target_department)
    kb = build_actions_kb(dep.actions, ticket.number) if (dep and ticket.planner_task_id) else None

    for chat_id in chat_ids:
        try:
            await context.bot.send_message(
                chat_id=chat_id,
                text=notification_html(ticket),
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
                reply_markup=kb,
            )
        except TelegramError as exc:
            log.error(
                "Не удалось отправить уведомление в чат %s отдела %r: %s. "
                "Убедись, что чат существует и получатель/группа начали диалог с ботом.",
                chat_id,
                ticket.target_department,
                exc,
            )


# --- действия исполнителя (смена статуса из уведомления) --------------------


async def _do_action(
    context: ContextTypes.DEFAULT_TYPE, number: str, idx, from_user
) -> tuple[bool, str]:
    """Общая логика смены статуса (из уведомления и из /queue).

    idx — индекс действия отдела, или None → берём завершающее действие (done).
    Возвращает (успех, текст для тоста/журнала).
    """
    db: RequestsDB = context.bot_data["db"]
    registry: DepartmentRegistry = context.bot_data["registry"]
    planner: PlannerClient | None = context.bot_data.get("planner")

    row = await db.get_by_id(number)
    if row is None:
        return False, "Заявка не найдена"
    dep = registry.get(row.get("target_department") or "marketing")
    if dep is None:
        return False, "Отдел не найден"

    uid = str(from_user.id)
    if uid not in dep.staff:
        return False, "У вас нет прав менять статус этой заявки"
    actor = dep.staff[uid]

    if idx is None:
        idx = next((i for i, a in enumerate(dep.actions) if a.get("done")), 0)
    try:
        action = dep.actions[int(idx)]
    except (ValueError, IndexError):
        return False, "Действие недоступно"

    task_id = row.get("planner_task_id")
    plan_id = row.get("planner_plan_id")
    if planner is None or not task_id or not plan_id:
        return False, "Задача недоступна в Planner"

    now = datetime.now().strftime("%d.%m.%Y %H:%M")
    try:
        names = await planner.bucket_names(plan_id)
        bucket_id = next((bid for bid, name in names.items() if name == action["bucket"]), None)
        if not bucket_id:
            return False, f"Сегмент «{action['bucket']}» не найден в плане"
        await planner.move_task(task_id, bucket_id, action.get("done", False))
        # автор фиксируется в Planner — журнал в описании задачи
        await planner.append_status_note(task_id, f"{action['label']} — {actor}, {now}")
    except GraphError:
        return False, "Не удалось обновить в Planner, попробуйте позже"
    except Exception:
        log.exception("Ошибка смены статуса заявки %s", number)
        return False, "Ошибка при обновлении"

    await db.record_action(number, "done" if action.get("done") else "in_progress", actor, now)
    return True, f"{action['label']} · {actor}, {now}"


async def action_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Кнопка «Выполнено» под уведомлением: закрывает заявку, фиксирует исполнителя."""
    query = update.callback_query
    parts = query.data.split(":", 2)
    if len(parts) != 3:
        await query.answer()
        return
    _, number, idx = parts

    ok, toast = await _do_action(context, number, idx, query.from_user)
    if not ok:
        await query.answer(toast, show_alert=True)
        return

    # карточка выполнена — дописываем строку и убираем кнопки
    try:
        base = query.message.text_html if query.message and query.message.text else ""
        await query.edit_message_text(
            f"{base}\n\n<b>{escape(toast)}</b>", parse_mode=ParseMode.HTML
        )
    except TelegramError:
        pass
    await query.answer("Готово")


# --- очередь заявок исполнителя (/queue) ------------------------------------

QUEUE_MAX = 25  # максимум отдельных сообщений на один /queue


def _staff_departments(context: ContextTypes.DEFAULT_TYPE, user_id: int) -> list[str]:
    """Коды отделов, где пользователь — исполнитель."""
    registry: DepartmentRegistry = context.bot_data["registry"]
    uid = str(user_id)
    return [d.code for d in registry.enabled() if uid in d.staff]


_PRIORITY_DOT = {"Срочно": "🔴", "Обычный": "🟡", "Не срочно": "🟢"}


def _queue_item_text(r: dict) -> str:
    """Читаемая карточка заявки для очереди (удобно смотреть с телефона)."""
    e = escape
    dot = _PRIORITY_DOT.get(r.get("priority") or "", "•")
    lines = [
        f"{dot} <b>№{e(r['id'])}</b> · {e(r.get('priority') or '—')}",
        f"🏷 {e(r.get('task_type') or '—')} — {e(r.get('department') or '—')}",
        f"📝 {e(_short(r.get('summary') or '', 160))}",
    ]
    tail = f"📞 {e(r.get('phone') or '—')}"
    if r.get("deadline"):
        tail += f"   ⏳ {e(r['deadline'])}"
    if r.get("created_at"):
        tail += f"   🕒 {e(r['created_at'])}"
    lines.append(tail)
    return "\n".join(lines)


def _queue_item_kb(number: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("✅ Выполнено", callback_data=f"qdone:{number}")]]
    )


async def queue_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Показывает открытые заявки отдела: каждая — отдельным сообщением со своей кнопкой."""
    msg = update.effective_message
    depts = _staff_departments(context, update.effective_user.id)
    if not depts:
        await msg.reply_text("Вы не назначены исполнителем ни в одном отделе.")
        return

    db: RequestsDB = context.bot_data["db"]
    rows = await db.open_tickets_for(depts)
    if not rows:
        await msg.reply_text("✅ Открытых заявок нет.")
        return

    head = f"🗂 <b>Открытые заявки: {len(rows)}</b>"
    if len(rows) > QUEUE_MAX:
        head += f"\nПоказаны первые {QUEUE_MAX} — закройте часть и вызовите /queue снова."
    await msg.reply_text(head, parse_mode=ParseMode.HTML)

    # каждая заявка — своим сообщением: текст + кнопка сразу под ней
    for r in rows[:QUEUE_MAX]:
        await msg.reply_text(
            _queue_item_text(r),
            reply_markup=_queue_item_kb(r["id"]),
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )


async def queue_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Кнопка «✅ Выполнено» у заявки в /queue: закрывает её и правит это же сообщение."""
    query = update.callback_query
    number = query.data.split(":", 1)[1]
    ok, toast = await _do_action(context, number, None, query.from_user)
    if not ok:
        await query.answer(toast, show_alert=True)
        return
    try:
        base = query.message.text_html if query.message and query.message.text else ""
        await query.edit_message_text(
            f"{base}\n\n<b>{escape(toast)}</b>", parse_mode=ParseMode.HTML
        )
    except TelegramError:
        pass
    await query.answer("Готово")


# --- мои заявки -------------------------------------------------------------

PAGE_SIZE = 8
STATUS_UNAVAILABLE = "❔ Статус недоступен — уточните у отдела маркетинга"


def _short(text: str, limit: int = 30) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _my_list_kb(rows: list[dict], page: int) -> InlineKeyboardMarkup:
    start = page * PAGE_SIZE
    chunk = rows[start : start + PAGE_SIZE]

    keyboard = [
        [
            InlineKeyboardButton(
                f"№{r['id']} · {r['task_type']} · {_short(r['summary'])}",
                callback_data=f"my:open:{r['id']}",
            )
        ]
        for r in chunk
    ]

    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("⬅️", callback_data=f"my:list:{page - 1}"))
    if start + PAGE_SIZE < len(rows):
        nav.append(InlineKeyboardButton("➡️", callback_data=f"my:list:{page + 1}"))
    if nav:
        keyboard.append(nav)

    keyboard.append([InlineKeyboardButton("⬅️ Назад в меню", callback_data="menu:open")])
    return InlineKeyboardMarkup(keyboard)


async def _render_list(update: Update, context: ContextTypes.DEFAULT_TYPE, page: int) -> None:
    db: RequestsDB = context.bot_data["db"]
    rows = await db.list_for_user(update.effective_user.id)
    query = update.callback_query

    if not rows:
        text = "У вас пока нет заявок.\n\nПодайте первую — это пара минут."
        kb = InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("📝 Подать заявку", callback_data="menu:create")],
                [InlineKeyboardButton("⬅️ В меню", callback_data="menu:open")],
            ]
        )
        if query:
            await query.edit_message_text(text, reply_markup=kb)
        else:
            await update.effective_message.reply_text(text, reply_markup=kb)
        return

    pages = (len(rows) + PAGE_SIZE - 1) // PAGE_SIZE
    page = max(0, min(page, pages - 1))
    header = f"📋 <b>Ваши заявки: {len(rows)}</b>"
    if pages > 1:
        header += f"\nСтраница {page + 1} из {pages}"
    header += "\n\nВыберите заявку, чтобы посмотреть статус:"

    if query:
        await query.edit_message_text(
            header, reply_markup=_my_list_kb(rows, page), parse_mode=ParseMode.HTML
        )
    else:
        await update.effective_message.reply_text(
            header, reply_markup=_my_list_kb(rows, page), parse_mode=ParseMode.HTML
        )


def _row_route(context: ContextTypes.DEFAULT_TYPE, row: dict):
    """Маршрут заявки из строки БД: по target_department; план — из строки или маршрута."""
    router: TicketRouter = context.bot_data["router"]
    return router.route(row.get("target_department") or "marketing")


async def _resolve_status(context: ContextTypes.DEFAULT_TYPE, row: dict) -> str:
    """Статус читаем из Planner в момент просмотра — исполнитель мог его поменять.

    План берём по отделу-исполнителю заявки (у ДИТ — план ДИТ), сегмент→статус — тоже
    из маршрута отдела.
    """
    planner: PlannerClient | None = context.bot_data.get("planner")
    if planner is None or not row.get("planner_task_id"):
        return STATUS_UNAVAILABLE

    route = _row_route(context, row)
    plan_id = row.get("planner_plan_id") or (route.plan_id if route else "")
    if not plan_id:
        return STATUS_UNAVAILABLE
    try:
        task = await planner.get_task(row["planner_task_id"])
        if task is None:  # задачу удалили из плана
            return STATUS_UNAVAILABLE
        bucket_status = route.bucket_status if route else None
        return task_status(task, await planner.bucket_names(plan_id), bucket_status)
    except GraphError:
        return STATUS_UNAVAILABLE
    except Exception:
        log.exception("Неожиданная ошибка при чтении статуса задачи %s", row["planner_task_id"])
        return STATUS_UNAVAILABLE


async def my_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _render_list(update, context, 0)


async def my_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    _, action, value = query.data.split(":", 2)

    if action == "list":
        await _render_list(update, context, int(value))
        return

    db: RequestsDB = context.bot_data["db"]
    row = await db.get(value, update.effective_user.id)
    if row is None:
        await query.edit_message_text("Заявка не найдена. Нажмите /my, чтобы обновить список.")
        return

    status = await _resolve_status(context, row)
    route = _row_route(context, row)
    await query.edit_message_text(
        request_card_html(row, status, route.name if route else ""),
        reply_markup=InlineKeyboardMarkup(
            [[InlineKeyboardButton("⬅️ К списку", callback_data="my:list:0")]]
        ),
        parse_mode=ParseMode.HTML,
    )


# --- служебные команды ------------------------------------------------------


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data.clear()
    await update.effective_message.reply_text(
        "❌ Диалог сброшен. Нажмите /start, чтобы подать заявку заново."
    )
    return ConversationHandler.END


async def myid(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat = update.effective_chat
    await update.effective_message.reply_text(
        f"chat_id: <code>{chat.id}</code>\nтип чата: {chat.type}\n\n"
        "Это значение можно указать в MARKETING_CHAT_ID.",
        parse_mode=ParseMode.HTML,
    )


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(
        "Бот приёма заявок в отдел маркетинга КНУС.\n\n"
        "/start — главное меню (создать заявку / мои заявки)\n"
        "/my — мои заявки и их статус\n"
        "/queue — очередь заявок отдела (для исполнителей)\n"
        "/cancel — сбросить текущий диалог\n"
        "/myid — показать chat_id этого чата"
    )


async def fallback_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(
        "Не понял. Нажмите /start, чтобы подать заявку."
    )


async def stale_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Кнопка на старом сообщении, не относящаяся к текущему шагу, — не молчим, а поясняем.

    Ловит любые callback'и, не разобранные диалогом и разделом «Мои заявки»
    (регистрируется последним). Всплывающее окно вместо «ничего не произошло».
    """
    await update.callback_query.answer(
        "Эта кнопка устарела. Нажмите /start, чтобы открыть меню.", show_alert=True
    )


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    log.exception("Ошибка при обработке апдейта", exc_info=context.error)


def build_conversation() -> ConversationHandler:
    nav = CallbackQueryHandler(nav_back, pattern=r"^nav:")
    # файл после шага описания — просто добавляется к заявке
    media = MessageHandler(MEDIA, extra_media)
    return ConversationHandler(
        entry_points=[
            CommandHandler("start", start),
            # обе кнопки работают из любого состояния (в т.ч. после END) — это точки входа
            CallbackQueryHandler(open_menu, pattern=r"^menu:open$"),
            CallbackQueryHandler(menu_create, pattern=r"^menu:create$"),
        ],
        states={
            MENU: [CallbackQueryHandler(menu_create, pattern=r"^menu:create$")],
            TARGET: [CallbackQueryHandler(target_chosen, pattern=r"^tgt:"), nav],
            CATEGORY: [CallbackQueryHandler(category_chosen, pattern=r"^cat:"), nav],
            DEPARTMENT: [CallbackQueryHandler(department_chosen, pattern=r"^dep:"), nav],
            DEPARTMENT_OTHER: [
                nav,
                MessageHandler(filters.TEXT & ~filters.COMMAND, department_other),
            ],
            TASK_TYPE: [CallbackQueryHandler(task_type_chosen, pattern=r"^type:"), nav],
            TASK_TYPE_OTHER: [
                nav,
                MessageHandler(filters.TEXT & ~filters.COMMAND, task_type_other),
            ],
            ACC_KIND: [CallbackQueryHandler(account_kind_chosen, pattern=r"^acc:"), nav, media],
            ACC_FIELD: [
                CallbackQueryHandler(corp_button, pattern=r"^corp:"),
                nav,
                MessageHandler(filters.TEXT & ~filters.COMMAND, corp_field_entered),
                media,
            ],
            DESCRIPTION: [
                nav,
                MessageHandler(filters.TEXT & ~filters.COMMAND, description_entered),
                # файл с подписью — это описание с вложением
                MessageHandler(MEDIA, description_media),
            ],
            # пересбор материалов из сводки
            ATTACH_COLLECT: [
                CallbackQueryHandler(attach_done, pattern=r"^attach:done$"),
                MessageHandler(MEDIA, attach_collect),
                # текст на этом шаге — подскажем, что ждём файл или «Готово»
                MessageHandler(filters.TEXT & ~filters.COMMAND, attach_collect),
            ],
            DEADLINE: [
                CallbackQueryHandler(deadline_skipped, pattern=r"^deadline:none$"),
                CallbackQueryHandler(deadline_manual, pattern=r"^deadline:manual$"),
                CallbackQueryHandler(deadline_preset, pattern=r"^deadline:d:\d+$"),
                nav,
                MessageHandler(filters.TEXT & ~filters.COMMAND, deadline_entered),
                media,
            ],
            CONTACT: [
                nav,
                MessageHandler(filters.TEXT & ~filters.COMMAND, contact_entered),
                media,
            ],
            PHONE: [nav, MessageHandler(filters.TEXT & ~filters.COMMAND, phone_entered), media],
            CONFIRM: [CallbackQueryHandler(final_action, pattern=r"^final:"), media],
            EDIT_MENU: [CallbackQueryHandler(edit_choice, pattern=r"^edit:"), media],
            # Пока обрабатывается предыдущее сообщение, остальные апдейты диалог пропускает.
            # Файлы альбома приходят пачкой — без этого все, кроме первого, терялись бы.
            ConversationHandler.WAITING: [media],
        },
        fallbacks=[
            CommandHandler("cancel", cancel),
            CommandHandler("start", start),
        ],
        allow_reentry=True,
        name="request_flow",
        persistent=True,  # состояние переживает перезапуск контейнера (см. PicklePersistence)
    )


def register(app: Application) -> None:
    app.add_handler(build_conversation())
    # «Мои заявки» живёт вне диалога: ConversationHandler эти апдейты не разбирает,
    # поэтому они долетают сюда даже посреди заполнения заявки
    app.add_handler(CommandHandler("my", my_command))
    app.add_handler(CallbackQueryHandler(my_callback, pattern=r"^my:"))
    # действия исполнителя из уведомления (вне диалога) — до catch-all
    app.add_handler(CallbackQueryHandler(action_callback, pattern=r"^act:"))
    # очередь заявок исполнителя
    app.add_handler(CommandHandler("queue", queue_command))
    app.add_handler(CallbackQueryHandler(queue_callback, pattern=r"^qdone:"))
    app.add_handler(CommandHandler("myid", myid))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("cancel", cancel))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, fallback_text))
    # Последним: любой callback, не пойманный диалогом и «Моими заявками», —
    # это устаревшая кнопка. Отвечаем всплывающим окном, а не молчим.
    app.add_handler(CallbackQueryHandler(stale_callback))
    app.add_error_handler(on_error)
