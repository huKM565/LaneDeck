"""Room creation asks only the questions relevant to the chosen platform."""

import asyncio
import logging
from contextlib import suppress
from html import escape
from urllib.parse import urlsplit

from aiogram import F
from aiogram.exceptions import TelegramAPIError
from aiogram.types import BufferedInputFile, InlineKeyboardMarkup

from .relay import VK_PATH, parse_telemost_url
from .service import clean_name, memory_warning
from .telegram_common import (
    PLATFORMS,
    Action,
    RoomSetup,
    instance_tag,
    button,
    navigation,
    origin_message,
    paginate,
    render,
    short,
)

LOG = logging.getLogger(__name__)

STEPS = (
    RoomSetup.platform,
    RoomSetup.count,
    RoomSetup.vk_auth,
    RoomSetup.vk_qr,
    RoomSetup.vk_token,
    RoomSetup.vk_link,
    RoomSetup.telemost_cookie,
    RoomSetup.telemost_link,
    RoomSetup.name,
    RoomSetup.review,
)


class RoomWizard:
    def __init__(self, ui):
        self.ui = ui
        self.service = ui.service
        self._qr_tasks: dict[int, asyncio.Task] = {}
        self._qr_wake: dict[int, asyncio.Event] = {}
        self.qr_poll_interval = 3.0

    def register(self, router) -> None:
        router.callback_query.register(self.action, Action.filter(F.name.startswith("rw_")))

    def options(self):
        instances = getattr(getattr(self.service, "settings", None), "jitsi", ()) or ()
        return [("jitsi", base) for base in instances] + [("telemost", None), ("vkcalls", None)]

    def _has_telemost_cookie(self) -> bool:
        checker = getattr(self.service, "has_telemost_cookie", None)
        return bool(checker()) if callable(checker) else False

    def _supports_vk_auth(self) -> bool:
        return callable(getattr(self.service, "has_vk_auth", None))

    def _has_vk_auth(self) -> bool:
        checker = getattr(self.service, "has_vk_auth", None)
        return bool(checker()) if callable(checker) else False

    def _can_auto_create_vk(self) -> bool:
        checker = getattr(self.service, "can_auto_create_vk", None)
        return bool(checker()) if callable(checker) else False

    def _vk_auth_info(self) -> dict | None:
        getter = getattr(self.service, "vk_auth_info", None)
        return getter() if callable(getter) else None

    def _cancel_qr_task(self, chat_id: int) -> None:
        self._qr_wake.pop(chat_id, None)
        task = self._qr_tasks.pop(chat_id, None)
        if task is not None and not task.done():
            task.cancel()

    @staticmethod
    def _chat_id(event) -> int:
        return origin_message(event).chat.id

    @staticmethod
    def _format_vk_groups_notice(auth: dict) -> str:
        name = str(auth.get("user_name") or "").strip()
        user_id = int(auth.get("user_id") or 0)
        who = f"{escape(name)} (id {user_id})" if name and user_id else (f"id {user_id}" if user_id else "")
        header = "✅ <b>Вход в VK выполнен</b>" + (f" ({who})." if who else ".")
        created = auth.get("created_groups") or []
        if created:
            items = ", ".join(f"«{escape(str(item['title']))}» (id {int(item['id'])})" for item in created)
            return f"{header}\n\nСозданы закрытые технические сообщества: {items}."
        gid = int(auth.get("server_group_id") or 0)
        title = str(auth.get("server_group_title") or "")
        if gid > 0:
            label = f"«{escape(title)}» (id {gid})" if title else f"id {gid}"
            return f"{header}\n\nИспользуется закрытое техническое сообщество {label}."
        return f"{header}\n\nТокен релея сохранён."

    async def start(self, event, state, key_draft=None, platform_hint: str | None = None) -> None:
        self._cancel_qr_task(self._chat_id(event))
        await self.ui.begin(state, RoomSetup.platform, key_draft=key_draft, name="", count=1, reference=None)
        options = self.options()
        if platform_hint in ("vkcalls", "telemost"):
            await self.after_platform(event, state, platform_hint, None)
        elif platform_hint == "jitsi" and len([o for o in options if o[0] == "jitsi"]) == 1:
            await self.after_platform(event, state, "jitsi", options[0][1])
        else:
            await self.platforms(event, state)

    async def after_platform(self, event, state, platform: str, reference) -> None:
        await state.update_data(platform=platform, count=1, reference=reference)
        if platform == "jitsi":
            await self.count(event, state)
        elif platform == "telemost":
            if self._has_telemost_cookie():
                await self.count(event, state)
            else:
                await self.telemost_cookie(event, state)
        elif platform == "vkcalls" and self._supports_vk_auth():
            if self._can_auto_create_vk():
                await self.count(event, state)
            elif self._has_vk_auth():
                await self.links(event, state, platform)
            else:
                await self.vk_auth(event, state)
        else:
            await self.links(event, state, platform)

    @staticmethod
    def controls(data, step):
        return [[button("← Назад", "rw_back", STEPS.index(step), token=data["token"]),
                 button("Отмена", "rw_cancel", token=data["token"])]]

    async def platforms(self, event, state) -> None:
        await state.set_state(RoomSetup.platform)
        data = await state.get_data()
        options = self.options()
        rows = []
        seen = set()
        for index, (platform, base) in enumerate(options):
            if platform == "jitsi":
                instances = [o[1] for o in options if o[0] == "jitsi"]
                label = instance_tag(base) if len(instances) > 1 else "Jitsi"
                if label in seen:
                    label = f"{label} ({base})"
                seen.add(label)
            else:
                label = PLATFORMS[platform]
            rows.append([button(label, "rw_platform", index, token=data["token"])])
        await render(event, "🎥 <b>Новые комнаты</b>\n\nВыберите площадку.", rows + self.controls(data, RoomSetup.platform))

    async def count(self, event, state) -> None:
        await state.set_state(RoomSetup.count)
        data = await state.get_data()
        rows = [[button(str(count), "rw_count", count, token=data["token"]) for count in choices]
                for choices in ((1, 4, 8), (12, 16, 20))]
        if data.get("platform") == "telemost":
            rows.append([
                button("🍪 Сменить куку", "rw_tm_cookie", token=data["token"]),
                button("🔗 Ссылки вручную", "rw_tm_links", token=data["token"]),
            ])
            text = "🎥 <b>Телемост</b>\n\nСколько комнат сгенерировать? Выберите число или напишите своё — от 1 до 20."
        elif data.get("platform") == "vkcalls":
            rows.append([
                button("👤 Аккаунт VK", "rw_vk_auth", token=data["token"]),
                button("🔗 Ссылки вручную", "rw_vk_links", token=data["token"]),
            ])
            text = "🎥 <b>VK Calls</b>\n\nСколько комнат сгенерировать? Выберите число или напишите своё — от 1 до 20."
        else:
            place = instance_tag(data["reference"]) if data.get("reference") else "Jitsi"
            text = f"🎥 <b>{place}</b>\n\nСколько комнат создать? Выберите число или напишите своё — от 1 до 20."
        await render(event, text, rows + self.controls(data, RoomSetup.count))

    async def count_input(self, event, state) -> None:
        try:
            count = int(event.text.strip())
        except ValueError:
            raise ValueError("Нужно целое число от 1 до 20.") from None
        await self.select_count(event, state, count)

    async def select_count(self, event, state, count: int) -> None:
        if not 1 <= count <= 20:
            raise ValueError("Нужно число от 1 до 20.")
        data = await state.get_data()
        if data.get("platform") == "jitsi" and not data.get("reference"):
            raise ValueError("В настройках сервера нет инстансов Jitsi.")
        if data.get("platform") in ("telemost", "vkcalls"):
            await state.update_data(count=count, reference=None)
        else:
            await state.update_data(count=count)
        await self.name(event, state)

    async def vk_auth(self, event, state) -> None:
        self._cancel_qr_task(self._chat_id(event))
        step = RoomSetup.vk_auth
        await state.set_state(step)
        data = await state.get_data()
        info = self._vk_auth_info()
        status_line = ""
        if info:
            if info.get("server_group_id"):
                who = escape(info["user_name"]) if info.get("user_name") else f"id {info['user_id']}"
                status_line = f"Сейчас подключён: <b>{who}</b> · сообщество id {info['server_group_id']}.\n\n"
            else:
                status_line = "Сейчас сохранён ручной токен сервера.\n\n"
        text = (
            "🎥 <b>VK Calls — вход для сервера</b>\n\n"
            f"{status_line}"
            "Войдите в VK-аккаунт (лучше в отдельный технический, но подойдёт и личный — клиент и сервер не мешают друг другу).\n\n"
            "⚠️ <b>После входа на этом аккаунте будут автоматически созданы 2 закрытые группы VK со случайными названиями</b> — "
            "они видны только вам и нужны, чтобы сервер заходил в звонки и переводил комнаты в серверный режим."
        )
        rows = [
            [button("📱 Войти по QR-коду", "rw_vk_qr", token=data["token"])],
            [button("🔑 Вставить токен вручную", "rw_vk_token", token=data["token"])],
            [button("🔗 Ссылки вручную", "rw_vk_links", token=data["token"])],
        ]
        await render(event, text, rows + self.controls(data, step))

    async def vk_qr(self, event, state) -> None:
        chat_id = self._chat_id(event)
        self._cancel_qr_task(chat_id)
        data = await state.get_data()
        qr = await self.service.start_vk_qr()
        await state.set_state(RoomSetup.vk_qr)
        await state.update_data(vk_qr_hash=qr["auth_hash"], vk_qr_anon=qr["anonymous_token"])
        caption = (
            "📱 <b>Отсканируйте QR-код в приложении VK</b> или откройте ссылку на телефоне и подтвердите вход:\n"
            f"{escape(qr['auth_url'])}\n\n"
            "После подтверждения на аккаунте будут созданы 2 закрытые группы со случайными названиями."
        )
        markup = InlineKeyboardMarkup(inline_keyboard=[
            [button("🔄 Обновить QR", "rw_vk_qr", token=data["token"]), button("Отмена", "rw_cancel", token=data["token"])],
        ])
        bot = origin_message(event).bot
        sent = await origin_message(event).answer_photo(
            BufferedInputFile(qr["qr_png"], "vk-qr.png"),
            caption=caption,
            parse_mode="HTML",
            reply_markup=markup,
        )
        wake = asyncio.Event()
        self._qr_wake[chat_id] = wake
        self._qr_tasks[chat_id] = asyncio.create_task(
            self._poll_vk_qr(bot, sent.chat.id, sent.message_id, state, data["token"], qr, wake),
        )

    async def _poll_vk_qr(self, bot, chat_id: int, message_id: int, state, token: str, qr: dict, wake: asyncio.Event) -> None:
        deadline = asyncio.get_running_loop().time() + min(int(qr.get("expires_in") or 300), 300)
        opened_notified = False
        otp_notified = False
        markup = InlineKeyboardMarkup(inline_keyboard=[
            [button("🔄 Обновить QR", "rw_vk_qr", token=token), button("Отмена", "rw_cancel", token=token)],
        ])
        try:
            while asyncio.get_running_loop().time() < deadline:
                with suppress(TimeoutError):
                    await asyncio.wait_for(wake.wait(), timeout=self.qr_poll_interval)
                wake.clear()
                if await state.get_state() != RoomSetup.vk_qr.state:
                    return
                if (await state.get_data()).get("vk_qr_hash") != qr["auth_hash"]:
                    return
                result = await self.service.poll_vk_qr(qr["anonymous_token"], qr["auth_hash"])
                if await state.get_state() != RoomSetup.vk_qr.state:
                    return
                if (await state.get_data()).get("vk_qr_hash") != qr["auth_hash"]:
                    return
                status = result.get("status")
                if status == "opened" and not opened_notified and not otp_notified:
                    opened_notified = True
                    with suppress(TelegramAPIError):
                        await bot.edit_message_caption(
                            chat_id=chat_id,
                            message_id=message_id,
                            caption="📱 <b>QR отсканирован</b> — подтвердите вход в приложении VK.",
                            parse_mode="HTML",
                            reply_markup=markup,
                        )
                elif status == "need_otp" and not otp_notified:
                    otp_notified = True
                    with suppress(TelegramAPIError):
                        await bot.edit_message_caption(
                            chat_id=chat_id,
                            message_id=message_id,
                            caption="🔢 <b>Введите код подтверждения из приложения VK</b> сообщением в этот чат.",
                            parse_mode="HTML",
                            reply_markup=markup,
                        )
                elif status == "approved":
                    with suppress(TelegramAPIError):
                        await bot.delete_message(chat_id=chat_id, message_id=message_id)
                    await state.update_data(reference=None)
                    confirm = await bot.send_message(
                        chat_id,
                        self._format_vk_groups_notice(result["auth"]),
                        parse_mode="HTML",
                    )
                    self._qr_tasks.pop(chat_id, None)
                    await self.count(confirm, state)
                    return
                elif status in ("declined", "expired"):
                    with suppress(TelegramAPIError):
                        await bot.edit_message_caption(
                            chat_id=chat_id,
                            message_id=message_id,
                            caption="⌛ Срок действия QR-кода истёк или вход отклонён. Запросите новый QR.",
                            parse_mode=None,
                            reply_markup=markup,
                        )
                    return
                elif status == "need_password":
                    retry_markup = InlineKeyboardMarkup(inline_keyboard=[
                        [button("🔑 Вставить токен вручную", "rw_vk_token", token=token), button("Отмена", "rw_cancel", token=token)],
                    ])
                    with suppress(TelegramAPIError):
                        await bot.edit_message_caption(
                            chat_id=chat_id,
                            message_id=message_id,
                            caption="🔐 На аккаунте включён облачный пароль 2FA. Отключите его или вставьте токен vk1.a… вручную.",
                            parse_mode=None,
                            reply_markup=retry_markup,
                        )
                    return
            with suppress(TelegramAPIError):
                await bot.edit_message_caption(
                    chat_id=chat_id,
                    message_id=message_id,
                    caption="⌛ Время ожидания QR-кода истекло. Нажмите «Обновить QR».",
                    parse_mode=None,
                    reply_markup=markup,
                )
        except asyncio.CancelledError:
            return
        except (RuntimeError, ValueError, OSError, TelegramAPIError) as exc:
            LOG.warning("VK QR polling failed (%s)", type(exc).__name__)
            reason = short(str(exc), 240) if isinstance(exc, (RuntimeError, ValueError)) else "Ошибка проверки QR-входа VK."
            with suppress(TelegramAPIError):
                await bot.send_message(chat_id, f"⚠️ {reason}", parse_mode=None)
        finally:
            if self._qr_tasks.get(chat_id) is asyncio.current_task():
                self._qr_tasks.pop(chat_id, None)
            if self._qr_wake.get(chat_id) is wake:
                self._qr_wake.pop(chat_id, None)

    async def vk_qr_code_input(self, event, state) -> None:
        code = "".join(ch for ch in (event.text or "") if ch.isdigit())
        with suppress(TelegramAPIError):
            await event.delete()
        if not 4 <= len(code) <= 8:
            raise ValueError("Пришлите цифровой код подтверждения из приложения VK.")
        data = await state.get_data()
        anon = str(data.get("vk_qr_anon") or "")
        auth_hash = str(data.get("vk_qr_hash") or "")
        if not anon or not auth_hash:
            raise ValueError("Сессия QR истекла. Нажмите «Обновить QR».")
        outcome = await self.service.validate_vk_qr_code(anon, auth_hash, code)
        if outcome == "ok":
            wake = self._qr_wake.get(self._chat_id(event))
            if wake is not None:
                wake.set()
            await origin_message(event).answer("⏳ Код принят, завершаю вход…", parse_mode=None)
        elif outcome == "incorrect":
            raise ValueError("Неверный код. Проверьте цифры в приложении VK и отправьте снова.")
        else:
            raise ValueError("Сессия QR истекла. Нажмите «Обновить QR».")

    async def vk_token(self, event, state) -> None:
        self._cancel_qr_task(self._chat_id(event))
        step = RoomSetup.vk_token
        await state.set_state(step)
        data = await state.get_data()
        text = (
            "🔑 <b>Токен VK Calls</b>\n\n"
            "Пришлите токен <code>vk1.a…</code> (бот создаст на аккаунте 2 закрытые группы со случайными названиями "
            "для работы релея) или готовый токен <code>cuid:&lt;user_id&gt;:$…</code>.\n\n"
            "Сообщение с токеном бот сразу удалит из чата."
        )
        rows = [[button("📱 Войти по QR-коду", "rw_vk_qr", token=data["token"])]]
        await render(event, text, rows + self.controls(data, step))

    async def vk_token_input(self, event, state) -> None:
        raw = event.text
        with suppress(TelegramAPIError):
            await event.delete()
        auth = await self.service.set_vk_token(raw)
        await state.update_data(reference=None)
        await origin_message(event).answer(self._format_vk_groups_notice(auth), parse_mode="HTML")
        if self._can_auto_create_vk():
            await self.count(event, state)
        else:
            await self.links(event, state, "vkcalls")

    async def links(self, event, state, platform: str) -> None:
        step = RoomSetup.vk_link
        await state.set_state(step)
        data = await state.get_data()
        await render(event, f"🎥 <b>{PLATFORMS[platform]}</b>\n\nПришлите ссылки на готовые звонки VK — по одной на строку. Можно добавить от 1 до 20 за раз.", self.controls(data, step))

    async def telemost_cookie(self, event, state) -> None:
        step = RoomSetup.telemost_cookie
        await state.set_state(step)
        data = await state.get_data()
        status = "Кука уже сохранена — можно заменить новой.\n\n" if self._has_telemost_cookie() else ""
        text = (
            "🍪 <b>Кука Яндекс Телемоста</b>\n\n"
            f"{status}"
            "Откройте <code>telemost.yandex.ru</code> под любым Яндекс-аккаунтом → F12 → Application → Cookies → "
            "скопируйте значение <code>Session_id</code> (или всю строку <code>Cookie</code>) и пришлите сообщением.\n\n"
            "Сообщение с кукой бот сразу удалит из чата."
        )
        rows = [[button("🔗 Вставить ссылки вручную", "rw_tm_links", token=data["token"])]]
        await render(event, text, rows + self.controls(data, step))

    async def telemost_cookie_input(self, event, state) -> None:
        raw = event.text
        with suppress(TelegramAPIError):
            await event.delete()
        await self.service.set_telemost_cookie(raw)
        await state.update_data(reference=None)
        await self.count(event, state)

    async def telemost_links(self, event, state) -> None:
        step = RoomSetup.telemost_link
        await state.set_state(step)
        data = await state.get_data()
        text = "🎥 <b>Телемост</b>\n\nПришлите ссылки на готовые встречи вида <code>https://telemost.yandex.ru/j/…</code> — по одной на строку (от 1 до 20)."
        await render(event, text, self.controls(data, step))

    async def telemost_link_input(self, event, state) -> None:
        raw_lines = [line.strip() for line in event.text.splitlines() if line.strip()]
        if not 1 <= len(raw_lines) <= 20:
            raise ValueError("Пришлите от 1 до 20 ссылок — по одной на строку.")
        links = [parse_telemost_url(line) for line in raw_lines]
        if len(set(links)) != len(links):
            raise ValueError("Ссылки повторяются. Оставьте каждую встречу один раз.")
        await state.update_data(reference=links if len(links) > 1 else links[0], count=len(links))
        await self.name(event, state)

    async def vk_input(self, event, state) -> None:
        links = [line.strip() for line in event.text.splitlines() if line.strip()]
        if not 1 <= len(links) <= 20:
            raise ValueError("Пришлите от 1 до 20 ссылок — по одной на строку.")
        for link in links:
            parsed = urlsplit(link)
            if (parsed.scheme != "https" or parsed.netloc not in ("vk.com", "vk.ru") or parsed.query or parsed.fragment
                    or not VK_PATH.fullmatch(parsed.path)):
                raise ValueError("Нужны ссылки вида https://vk.ru/call/join/…")
        if len(set(links)) != len(links):
            raise ValueError("Ссылки повторяются. Оставьте каждую встречу один раз.")
        await state.update_data(reference=links if len(links) > 1 else links[0], count=len(links))
        await self.name(event, state)

    async def name(self, event, state) -> None:
        await state.set_state(RoomSetup.name)
        data = await state.get_data()
        rows = [[button("Имя по умолчанию", "rw_default", token=data["token"])]]
        await render(event, "✏️ <b>Название комнат</b>\n\nПришлите удобное имя или оставьте автоматическое. Для пачки добавятся номера.",
                     rows + self.controls(data, RoomSetup.name))

    async def name_input(self, event, state) -> None:
        name = clean_name(event.text)
        if not name:
            raise ValueError("Введите имя или выберите автоматическое.")
        await state.update_data(name=name)
        await self.review(event, state)

    async def review(self, event, state) -> None:
        await state.set_state(RoomSetup.review)
        data = await state.get_data()
        place = (f"{PLATFORMS[data['platform']]} · {instance_tag(data['reference'])}"
                 if data["platform"] == "jitsi" else PLATFORMS[data["platform"]])
        text = (f"🎥 <b>Создать комнаты?</b>\n\n{place} · <b>{data['count']} шт.</b>\n"
                f"Название: {escape(data['name']) if data['name'] else 'автоматическое'}")
        await render(event, text, [[button("Создать комнаты", "rw_create", token=data["token"])]] + self.controls(data, RoomSetup.review))

    async def leave(self, event, state, data) -> None:
        self._cancel_qr_task(self._chat_id(event))
        await state.clear()
        if data.get("key_draft"):
            await self.ui.key_wizard.resume(event, state, data["key_draft"], created=[])
        else:
            await self.ui.rooms(event, 0, None, state)

    async def create(self, event, state, data) -> None:
        await state.set_state(RoomSetup.creating)
        await render(event, f"⏳ <b>Создаю комнаты</b>\n\n{PLATFORMS[data['platform']]} · {data['count']} шт.", [])
        created = []
        last_update = asyncio.get_running_loop().time()
        try:
            for index in range(data["count"]):
                if index > 0 and data["platform"] == "telemost" and not data.get("reference"):
                    await asyncio.sleep(0.3)
                elif index > 0 and data["platform"] == "vkcalls" and not data.get("reference"):
                    await asyncio.sleep(0.5)
                name = f"{data['name']}-{index + 1}" if data["name"] and data["count"] > 1 else data["name"]
                reference = data["reference"][index] if isinstance(data["reference"], list) else data["reference"]
                created.append(await self.service.create_room(name, data["platform"], reference))
                if asyncio.get_running_loop().time() - last_update >= 1:
                    with suppress(TelegramAPIError):
                        await render(event, f"⏳ <b>Создаю комнаты</b>\n\nГотово: {len(created)} из {data['count']}.", [])
                    last_update = asyncio.get_running_loop().time()
        except Exception as exc:  # noqa: BLE001 -- preserve partial server changes and the parent key draft.
            await state.clear()
            if data.get("key_draft"):
                await self.ui.key_wizard.resume(event, state, data["key_draft"], created=created)
            else:
                await self.ui.rooms(event, 0, data["platform"], state)
            reason = short(str(exc), 240) if isinstance(exc, (RuntimeError, ValueError)) else "Проверьте состояние сервера."
            await origin_message(event).answer(f"⚠️ Создано комнат: {len(created)} из {data['count']}.\n{reason}", parse_mode=None)
            LOG.warning("Room batch stopped (%s), created %s of %s", type(exc).__name__, len(created), data["count"])
            return
        await state.clear()
        warning = memory_warning()
        if warning:
            await origin_message(event).answer(warning, parse_mode=None)
        if data.get("key_draft"):
            await self.ui.key_wizard.resume(event, state, data["key_draft"], created=created)
        elif len(created) == 1:
            await self.ui.room_card(event, created[0])
        else:
            await self.ui.rooms(event, 0, data["platform"], state)

    async def action(self, event, callback_data: Action, state) -> None:
        data = await self.ui.wizard(state, callback_data.token)
        current, action = await state.get_state(), callback_data.name
        required = {"rw_platform": RoomSetup.platform, "rw_count": RoomSetup.count,
                    "rw_default": RoomSetup.name, "rw_create": RoomSetup.review}
        if current == RoomSetup.creating.state or (action in required and current != required[action].state):
            raise ValueError("Кнопка устарела. Продолжите с текущего шага.")
        if action == "rw_cancel":
            await self.leave(event, state, data)
        elif action == "rw_back":
            if not 0 <= callback_data.target < len(STEPS) or current != STEPS[callback_data.target].state:
                raise ValueError("Кнопка устарела.")
            if current == RoomSetup.platform.state:
                await self.leave(event, state, data)
            elif current == RoomSetup.review.state:
                await self.name(event, state)
            elif current == RoomSetup.name.state and data["platform"] == "jitsi":
                await self.count(event, state)
            elif current == RoomSetup.name.state and data["platform"] == "telemost":
                if data.get("reference"):
                    await self.telemost_links(event, state)
                else:
                    await self.count(event, state)
            elif current == RoomSetup.name.state and data["platform"] == "vkcalls":
                if data.get("reference"):
                    await self.links(event, state, data["platform"])
                else:
                    await self.count(event, state)
            elif current == RoomSetup.name.state:
                await self.links(event, state, data["platform"])
            elif current == RoomSetup.telemost_cookie.state and self._has_telemost_cookie():
                await self.count(event, state)
            elif current == RoomSetup.telemost_link.state:
                if self._has_telemost_cookie():
                    await self.count(event, state)
                else:
                    await self.telemost_cookie(event, state)
            elif current in (RoomSetup.vk_qr.state, RoomSetup.vk_token.state):
                await self.vk_auth(event, state)
            elif current == RoomSetup.vk_link.state and self._supports_vk_auth():
                if self._can_auto_create_vk():
                    await self.count(event, state)
                elif self._has_vk_auth():
                    await self.platforms(event, state)
                else:
                    await self.vk_auth(event, state)
            elif current == RoomSetup.vk_auth.state and self._can_auto_create_vk():
                await self.count(event, state)
            else:
                await self.platforms(event, state)
        elif action == "rw_platform":
            options = self.options()
            if not 0 <= callback_data.target < len(options):
                raise ValueError("Площадка недоступна.")
            platform, base = options[callback_data.target]
            await self.after_platform(event, state, platform, base)
        elif action == "rw_tm_cookie":
            if current != RoomSetup.count.state or data.get("platform") != "telemost":
                raise ValueError("Кнопка устарела. Продолжите с текущего шага.")
            await self.telemost_cookie(event, state)
        elif action == "rw_tm_links":
            if current not in (RoomSetup.count.state, RoomSetup.telemost_cookie.state) or data.get("platform") != "telemost":
                raise ValueError("Кнопка устарела. Продолжите с текущего шага.")
            await self.telemost_links(event, state)
        elif action == "rw_vk_auth":
            if current != RoomSetup.count.state or data.get("platform") != "vkcalls":
                raise ValueError("Кнопка устарела. Продолжите с текущего шага.")
            await self.vk_auth(event, state)
        elif action == "rw_vk_qr":
            if current not in (RoomSetup.vk_auth.state, RoomSetup.vk_qr.state, RoomSetup.vk_token.state) or data.get("platform") != "vkcalls":
                raise ValueError("Кнопка устарела. Продолжите с текущего шага.")
            await self.vk_qr(event, state)
        elif action == "rw_vk_token":
            if current not in (RoomSetup.vk_auth.state, RoomSetup.vk_qr.state) or data.get("platform") != "vkcalls":
                raise ValueError("Кнопка устарела. Продолжите с текущего шага.")
            await self.vk_token(event, state)
        elif action == "rw_vk_links":
            if current not in (RoomSetup.vk_auth.state, RoomSetup.count.state) or data.get("platform") != "vkcalls":
                raise ValueError("Кнопка устарела. Продолжите с текущего шага.")
            await self.links(event, state, "vkcalls")
        elif action == "rw_count":
            await self.select_count(event, state, callback_data.target)
        elif action == "rw_default":
            await state.update_data(name="")
            await self.review(event, state)
        elif action == "rw_create":
            await self.create(event, state, data)
