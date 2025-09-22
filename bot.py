from __future__ import annotations
import asyncio
from aiogram import Bot, Dispatcher, F, Router
from aiogram.types import Message, CallbackQuery
from aiogram.filters import CommandStart, Command
from aiogram.fsm.context import FSMContext
from datetime import date, timedelta
import pytz

from config import load_config
import db
import keyboards as kb
from states import Onboarding, AdminAddMaster, AdminAddSlots
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.utils.keyboard import InlineKeyboardBuilder

cfg = load_config()

bot = Bot(token=cfg.token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()
user_router = Router()
admin_router = Router()

def is_admin(user_id: int) -> bool:
    return user_id in cfg.admin_ids

# ---- Utils

def today_str() -> str:
    tz = pytz.timezone(cfg.tz)
    return date.today().strftime("%Y-%m-%d")  # dates are local calendar days

async def notify_admins(text: str, reply_markup=None):
    for admin_id in cfg.admin_ids:
        try:
            await bot.send_message(admin_id, text, reply_markup=reply_markup)
        except Exception:
            pass

# =====================
# User flow
# =====================
@user_router.message(CommandStart())
async def start(message: Message, state: FSMContext):
    await db.init_db()
    await db.upsert_user(message.from_user.id, message.from_user.username)
    user = await db.get_user_by_tg(message.from_user.id)
    if not user.get("instagram"):
        await state.set_state(Onboarding.instagram)
        await message.answer(
            "Hello! 👋 Glad to see you in the manicure bot.\n\nWrite your own <b>Instagram</b> (nickname or link) to create a profile:",
        )
        return
    # Has instagram -> show menu
    mm = kb.main_menu_kb().as_markup(resize_keyboard=True)
    await message.answer("Choose something from the menu below ⤵️", reply_markup=mm)

@user_router.message(Onboarding.instagram)
async def collect_instagram(message: Message, state: FSMContext):
    insta = message.text.strip()
    if len(insta) < 2:
        await message.answer("It looks like a mistake 😅 Please reset your Instagram again.")
        return
    await db.set_instagram_by_tg(message.from_user.id, insta)
    await state.clear()
    mm = kb.main_menu_kb().as_markup(resize_keyboard=True)
    await message.answer("Thank you! Profile created ✅\nNow you can choose a service ⤵️", reply_markup=mm)

@user_router.message(F.text == "🗓️ Reserve")
async def book_entry(message: Message):
    masters = await db.list_masters(active_only=True)
    if not masters:
        await message.answer("No masters have been added yet. Write to us later. 🙏")
        return
    if len(masters) == 1:
        m = masters[0]
        days = await db.list_days_with_capacity(m["master_id"], today_str())
        if not days:
            await message.answer("This master has no free days yet. 🕰️")
            return
        await message.answer(
            f"Choose a day from the master <b>{m['name']}</b>:",
            reply_markup=kb.days_kb(m["master_id"], days).as_markup(),
        )
    else:
        await message.answer("Choose a master:", reply_markup=kb.masters_kb(masters).as_markup())

@user_router.callback_query(F.data.startswith("pick_master:"))
async def pick_master(cb: CallbackQuery):
    _, mid = cb.data.split(":")
    mid = int(mid)
    days = await db.list_days_with_capacity(mid, today_str())
    if not days:
        await cb.message.edit_text("This master has no free days yet. 🕰️")
        await cb.answer()
        return
    await cb.message.edit_text(
        f"Choose a day:", reply_markup=kb.days_kb(mid, days).as_markup()
    )
    await cb.answer()

@user_router.callback_query(F.data.startswith("pick_day:"))
async def pick_day(cb: CallbackQuery):
    _, mid, d = cb.data.split(":")
    mid = int(mid)
    times = await db.list_times_for_day(mid, d)
    if not times:
        await cb.answer("All the watches have already been disassembled for this day. 🥲", show_alert=True)
        return
    await cb.message.edit_text(
        f"<b>{d}</b> — choose a time:", reply_markup=kb.times_kb(mid, d, times).as_markup()
    )
    await cb.answer()

@user_router.callback_query(F.data.startswith("pick_time:"))
async def pick_time(cb: CallbackQuery):
    _, slot_id = cb.data.split(":")
    slot_id = int(slot_id)
    slot = await db.get_slot(slot_id)
    if not slot or slot["is_booked"] == 1:
        await cb.answer("Oops, this window was just taken away. Choose another one. 🙏", show_alert=True)
        return
    # Ensure user exists
    u = await db.get_user_by_tg(cb.from_user.id)
    if not u:
        uid = await db.upsert_user(cb.from_user.id, cb.from_user.username)
    else:
        uid = u["user_id"]
    booking_id = await db.create_booking(uid, slot_id)
    if not booking_id:
        await cb.answer("Whoever has time, signed up 😅 Choose another time", show_alert=True)
        return
    m = await db.get_master(slot["master_id"]) or {"name": "Майстер"}
    # Notify user
    await cb.message.edit_text(
        f"✅ Booked: <b>{m['name']}</b> — <b>{slot['date']} {slot['time']}</b>\n\nIf plans change, use the \"❌ Cancel reservation\" in the menu."
    )
    # Notify admins and (optionally) master
    user = await db.get_user_by_tg(cb.from_user.id)
    mention = f"<a href=\"tg://user?id={cb.from_user.id}\">{cb.from_user.full_name}</a>"
    insta = user.get("instagram") if user else None
    note = f"🆕 Нове бронювання\n" \
           f"Майстер: <b>{m['name']}</b>\nДата/час: <b>{slot['date']} {slot['time']}</b>\n" \
           f"Клієнт: {mention}\nInstagram: {insta or '—'}\nBooking ID: {booking_id}"
    await notify_admins(note)
    if m and m.get("tg_user_id"):
        try:
            await bot.send_message(m["tg_user_id"], note)
        except Exception:
            pass
    await cb.answer()

@user_router.message(F.text == "📦 My bookings")
async def my_bookings(message: Message):
    u = await db.get_user_by_tg(message.from_user.id)
    if not u:
        await message.answer("Press /start to initialize the profile")
        return
    items = await db.get_user_active_bookings(u["user_id"])
    if not items:
        await message.answer("You have no active reservations. 🫧")
        return
    masters = await db.list_masters(active_only=False)
    m_map = {m["master_id"]: m["name"] for m in masters}
    await message.answer("Your active bookings:", reply_markup=kb.cancel_bookings_kb(items, m_map).as_markup())

@user_router.message(F.text == "❌ Cancel reservation")
async def cancel_entry(message: Message):
    u = await db.get_user_by_tg(message.from_user.id)
    if not u:
        await message.answer("Press /start to initialize the profile")
        return
    items = await db.get_user_active_bookings(u["user_id"])
    if not items:
        await message.answer("There are no active reservations to cancel. ✨")
        return
    masters = await db.list_masters(active_only=False)
    m_map = {m["master_id"]: m["name"] for m in masters}
    await message.answer("Select the reservation to cancel:", reply_markup=kb.cancel_bookings_kb(items, m_map).as_markup())

@user_router.callback_query(F.data.startswith("cancel_booking:"))
async def cancel_booking_cb(cb: CallbackQuery):
    _, bid = cb.data.split(":")
    bid = int(bid)
    ok = await db.cancel_booking(bid)
    if not ok:
        await cb.answer("Unable to cancel - may have already been changed", show_alert=True)
        return
    info = await db.booking_details(bid)
    m = await db.get_master(info["master_id"]) if info else None
    await cb.message.edit_text("Reservation canceled ✅ The window is available again.")
    # Notify admins + master
    if info:
        mention = f"<a href=\"tg://user?id={info['tg_id']}\">{info['tg_username'] or 'Користувач'}\"</a>"
        text = (
            "❌ Скасовано бронювання\n"
            f"Master: <b>{m['name'] if m else '—'}</b>\nDate/time: <b>{info['date']} {info['time']}</b>\n"
            f"Client: {mention}\nInstagram: {info.get('instagram') or '—'}\nBooking ID: {bid}"
        )
        await notify_admins(text)
        if m and m.get("tg_user_id"):
            try:
                await bot.send_message(m["tg_user_id"], text)
            except Exception:
                pass
    await cb.answer()

# ---- Back navigation
@user_router.callback_query(F.data == "back:masters")
async def back_to_masters(cb: CallbackQuery):
    masters = await db.list_masters(active_only=True)
    await cb.message.edit_text("Choose the master:", reply_markup=kb.masters_kb(masters).as_markup())
    await cb.answer()

@user_router.callback_query(F.data.startswith("back:days:"))
async def back_to_days(cb: CallbackQuery):
    _, _, mid = cb.data.split(":")
    mid = int(mid)
    days = await db.list_days_with_capacity(mid, today_str())
    await cb.message.edit_text("Choose the day:", reply_markup=kb.days_kb(mid, days).as_markup())
    await cb.answer()

# =====================
# Admin flow
# =====================

@admin_router.callback_query(F.data == "admin:back")
async def admin_back(cb: CallbackQuery):
    if not is_admin(cb.from_user.id):
        await cb.answer(); return
    await cb.message.edit_text("Адмін-панель:", reply_markup=kb.admin_menu_kb().as_markup())
    await cb.answer()

@admin_router.message(Command("admin"))
async def admin_home(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await message.answer("Адмін-панель:", reply_markup=kb.admin_menu_kb().as_markup())

@admin_router.callback_query(F.data == "admin:add_master")
async def admin_add_master(cb: CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id):
        await cb.answer()
        return
    await state.set_state(AdminAddMaster.name)
    await cb.message.edit_text("Введіть ім'я/псевдонім майстра:")
    await cb.answer()

@admin_router.message(AdminAddMaster.name)
async def admin_add_master_name(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    name = message.text.strip()
    if len(name) < 2:
        await message.answer("Занадто коротко. Введіть ім'я ще раз:")
        return
    mid = await db.create_master(name)
    await state.clear()
    await message.answer(f"Майстра <b>{name}</b> додано (ID: {mid}).", reply_markup=kb.admin_menu_kb().as_markup())

@admin_router.callback_query(F.data == "admin:manage_masters")
async def admin_manage_list(cb: CallbackQuery):
    if not is_admin(cb.from_user.id):
        await cb.answer(); return
    masters = await db.list_masters(active_only=False)
    if not masters:
        await cb.message.edit_text("Немає майстрів. Додайте нового.")
        await cb.answer(); return
    # Show list to pick
    ib = kb.admin_pick_master_kb(masters, action="manage")
    await cb.message.edit_text("Оберіть майстра:", reply_markup=ib.as_markup())
    await cb.answer()

@admin_router.callback_query(F.data.startswith("admin:manage:"))
async def admin_manage_master(cb: CallbackQuery):
    if not is_admin(cb.from_user.id):
        await cb.answer(); return
    _, _, mid = cb.data.split(":")
    mid = int(mid)
    m = await db.get_master(mid)
    if not m:
        await cb.answer("Не знайдено майстра", show_alert=True); return
    await cb.message.edit_text(
        f"Майстер <b>{m['name']}</b> (ID: {mid})",
        reply_markup=kb.admin_master_actions_kb(mid, bool(m['is_active'])).as_markup()
    )
    await cb.answer()

@admin_router.callback_query(F.data.startswith("admin:toggle_master:"))
async def admin_toggle_master(cb: CallbackQuery):
    if not is_admin(cb.from_user.id):
        await cb.answer(); return
    _, _, mid = cb.data.split(":")
    mid = int(mid)
    m = await db.get_master(mid)
    if not m:
        await cb.answer("Не знайдено майстра", show_alert=True); return
    new_state = not bool(m["is_active"])
    await db.toggle_master(mid, new_state)
    m = await db.get_master(mid)
    await cb.message.edit_text(
        f"Майстер <b>{m['name']}</b> (ID: {mid})",
        reply_markup=kb.admin_master_actions_kb(mid, bool(m['is_active'])).as_markup()
    )
    await cb.answer("Оновлено")

# --- Add slots (choose master -> choose date -> enter times)
@admin_router.callback_query(F.data == "admin:add_slots")
async def admin_add_slots_entry(cb: CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id):
        await cb.answer(); return
    await state.set_state(AdminAddSlots.picking_master)
    masters = await db.list_masters(active_only=False)
    await cb.message.edit_text(
        "Оберіть майстра для додавання віконець:",
        reply_markup=kb.admin_pick_master_kb(masters, action="add_slots").as_markup()
    )
    await cb.answer()

@admin_router.callback_query(F.data.startswith("admin:add_slots:"))
async def admin_add_slots_pick_master(cb: CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id):
        await cb.answer(); return
    _, _, mid = cb.data.split(":")
    mid = int(mid)
    await state.update_data(master_id=mid)
    await state.set_state(AdminAddSlots.picking_date)
    # show quick next 14 days
    start = date.today()
    days = [( (start + timedelta(days=i)).strftime("%Y-%m-%d"), 0) for i in range(0, 14)]
    ib = InlineKeyboardBuilder()
    for d, _ in days:
        ib.button(text=d, callback_data=f"admin:add_slots_day:{d}")
    ib.adjust(2)
    ib.button(text="⬅️ Назад", callback_data="admin:add_slots")
    await cb.message.edit_text("Оберіть дату:", reply_markup=ib.as_markup())
    await cb.answer()

@admin_router.callback_query(F.data.startswith("admin:add_slots_day:"))
async def admin_add_slots_pick_day(cb: CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id):
        await cb.answer(); return
    _, _, d = cb.data.split(":")
    await state.update_data(date=d)
    await state.set_state(AdminAddSlots.entering_times)
    await cb.message.edit_text(
        f"Введіть години через кому для <b>{d}</b> у форматі HH:MM\nНапр.: <code>10:00, 12:30, 15:00</code>"
    )
    await cb.answer()

@admin_router.message(AdminAddSlots.entering_times)
async def admin_add_slots_times(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    data = await state.get_data()
    mid = data.get("master_id")
    d = data.get("date")
    times_raw = [t.strip() for t in message.text.replace(";", ",").split(",") if t.strip()]
    good, bad = 0, 0
    for t in times_raw:
        # Basic validation HH:MM
        ok = len(t) == 5 and t[2] == ":" and t[:2].isdigit() and t[3:].isdigit()
        if not ok:
            bad += 1; continue
        added = await db.add_slot(mid, d, t)
        good += 1 if added else 0
    await state.clear()
    await message.answer(
        f"Додано віконець: <b>{good}</b>. Пропущено/дублікати/помилки: <b>{bad}</b>.",
        reply_markup=kb.admin_menu_kb().as_markup()
    )

# --- Remove slots
@admin_router.callback_query(F.data == "admin:remove_slots")
async def admin_remove_slots_entry(cb: CallbackQuery):
    if not is_admin(cb.from_user.id):
        await cb.answer(); return
    masters = await db.list_masters(active_only=False)
    await cb.message.edit_text(
        "Оберіть майстра для видалення віконець:",
        reply_markup=kb.admin_pick_master_kb(masters, action="remove_slots").as_markup()
    )
    await cb.answer()

@admin_router.callback_query(F.data.startswith("admin:remove_slots:"))
async def admin_remove_slots_pick_master(cb: CallbackQuery):
    if not is_admin(cb.from_user.id):
        await cb.answer(); return
    _, _, mid = cb.data.split(":")
    mid = int(mid)
    days = await db.list_days_with_capacity(mid, today_str())
    if not days:
        await cb.message.edit_text("Немає доступних віконець для цього майстра.")
        await cb.answer(); return
    await cb.message.edit_text(
        "Оберіть день (будуть показані години для видалення):",
        reply_markup=kb.admin_days_kb(mid, days, mode="remove").as_markup()
    )
    await cb.answer()

@admin_router.callback_query(F.data.startswith("admin:remove:day:"))
async def admin_remove_slots_pick_day(cb: CallbackQuery):
    if not is_admin(cb.from_user.id):
        await cb.answer(); return
    _, _, _, mid, d = cb.data.split(":")
    mid = int(mid)
    times = await db.list_times_for_day(mid, d)
    if not times:
        await cb.answer("На цей день немає вільних віконець", show_alert=True)
        return
    await cb.message.edit_text(
        f"Оберіть години для видалення ({d}):",
        reply_markup=kb.admin_times_remove_kb(mid, d, times).as_markup()
    )
    await cb.answer()

@admin_router.callback_query(F.data.startswith("admin:remove_slot:"))
async def admin_remove_slot(cb: CallbackQuery):
    if not is_admin(cb.from_user.id):
        await cb.answer(); return
    _, _, slot_id, mid, d = cb.data.split(":")
    slot_id, mid = int(slot_id), int(mid)
    await db.remove_slot(slot_id)
    # Refresh list
    times = await db.list_times_for_day(mid, d)
    text = f"Віконце видалено. {('Немає доступних часу' if not times else 'Оберіть наступні години для видалення')} ({d}):"
    rm = kb.admin_times_remove_kb(mid, d, times).as_markup() if times else kb.admin_days_kb(mid, await db.list_days_with_capacity(mid, today_str()), mode="remove").as_markup()
    await cb.message.edit_text(text, reply_markup=rm)
    await cb.answer("Видалено")

# --- View slots (by day)
@admin_router.callback_query(F.data == "admin:view_slots")
async def admin_view_slots(cb: CallbackQuery):
    if not is_admin(cb.from_user.id):
        await cb.answer(); return
    masters = await db.list_masters(active_only=False)
    await cb.message.edit_text(
        "Оберіть майстра для перегляду:",
        reply_markup=kb.admin_pick_master_kb(masters, action="view_slots").as_markup()
    )
    await cb.answer()

@admin_router.callback_query(F.data.startswith("admin:view_slots:"))
async def admin_view_slots_pick_master(cb: CallbackQuery):
    if not is_admin(cb.from_user.id):
        await cb.answer(); return
    _, _, mid = cb.data.split(":")
    mid = int(mid)
    days = await db.list_days_with_capacity(mid, today_str())
    if not days:
        await cb.message.edit_text("Немає активних віконець у майстра.")
        await cb.answer(); return
    await cb.message.edit_text(
        "Дні з доступними віконцями:",
        reply_markup=kb.admin_days_kb(mid, days, mode="view").as_markup()
    )
    await cb.answer()

# (Optional) you can extend view: admin:view:day:... to print list as text
@admin_router.callback_query(F.data.startswith("admin:view:day:"))
async def admin_view_day(cb: CallbackQuery):
    if not is_admin(cb.from_user.id):
        await cb.answer(); return
    _, _, _, mid, d = cb.data.split(":")
    mid = int(mid)
    times = await db.list_times_for_day(mid, d)
    times_str = ", ".join(t["time"] for t in times) if times else "—"
    await cb.message.edit_text(f"{d}: {times_str}")
    await cb.answer()

# ---- Wiring

dp.include_router(user_router)
dp.include_router(admin_router)

async def main():
    await db.init_db()
    print("Bot started")
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())