import asyncio
import io
import json
import logging
import re
import secrets
from contextlib import suppress
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from uuid import uuid4

import aiohttp
import segno

LOG = logging.getLogger(__name__)

VK_APP_ID = "7879029"
VK_API_VERSION = "5.276"
VK_CALLS_API_VERSION = "5.199"
OK_APP_KEY = "CGMMEJLGDIHBABABA"
VK_UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
VK_CALL_PATH = re.compile(r"/call/join/([A-Za-z0-9_-]+)/?")
_GROUP_WORDS = (
    "Заметки",
    "Черновики",
    "Архив",
    "Материалы",
    "Ссылки",
    "Идеи",
    "Документы",
    "Файлы",
    "Записи",
    "Библиотека",
    "Планы",
    "Конспекты",
    "Закладки",
    "Дневник",
)


def random_group_title(exclude: set[str] | None = None) -> str:
    blocked = exclude or set()
    for _ in range(32):
        title = f"{secrets.choice(_GROUP_WORDS)} {secrets.randbelow(900) + 100}"
        if title not in blocked:
            return title
    return f"{secrets.choice(_GROUP_WORDS)} {secrets.token_hex(2)}"


class VkError(RuntimeError):
    pass


class VkApiError(VkError):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


def render_qr_png(url: str) -> bytes:
    qr = segno.make(url)
    buffer = io.BytesIO()
    qr.save(buffer, kind="png", scale=8, border=4)
    return buffer.getvalue()


def parse_vk_call_url(raw: str) -> str:
    value = (raw or "").strip()
    try:
        parsed = urlsplit(value)
    except ValueError:
        raise ValueError("Укажите ссылку VK Calls вида https://vk.ru/call/join/…") from None
    match = VK_CALL_PATH.fullmatch(parsed.path)
    if (
        parsed.scheme == "https"
        and parsed.netloc in {"vk.ru", "vk.com"}
        and "?" not in value
        and "#" not in value
        and not any(char.isspace() for char in value)
        and match
    ):
        return f"https://{parsed.netloc}/call/join/{match[1]}"
    raise ValueError("Укажите ссылку VK Calls вида https://vk.ru/call/join/…")


def _signaling_url(endpoint: str) -> str:
    parsed = urlsplit(endpoint)
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    query.update(
        {
            "platform": "WEB",
            "appVersion": "1.1",
            "version": "5",
            "device": "browser",
            "capabilities": "2F7F",
            "clientType": "VK",
            "tgt": "join",
        }
    )
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(query), parsed.fragment))


def _extract_server_call_token(server_token: str) -> str:
    if server_token.startswith("cuid:"):
        parts = server_token.split(":", 2)
        if len(parts) == 3:
            return parts[2]
    return server_token


def _collect_cookies(session: aiohttp.ClientSession, response: aiohttp.ClientResponse, base: dict[str, str] | None = None) -> dict[str, str]:
    merged = dict(base or {})
    for cookie in session.cookie_jar:
        if cookie.key and cookie.value:
            merged[cookie.key] = cookie.value
    for key, morsel in response.cookies.items():
        if key and morsel.value:
            merged[key] = morsel.value
    return merged


class VkClient:
    def __init__(
        self,
        *,
        api_base: str = "https://api.vk.ru",
        login_base: str = "https://login.vk.ru",
        ok_base: str = "https://calls.okcdn.ru",
        timeout: float = 15.0,
        flip_timeout: float = 8.0,
        retry_delay: float = 1.5,
    ):
        self.api_base = api_base.rstrip("/")
        self.login_base = login_base.rstrip("/")
        self.ok_base = ok_base.rstrip("/")
        self.timeout = timeout
        self.flip_timeout = flip_timeout
        self.retry_delay = retry_delay

    def _client_timeout(self) -> aiohttp.ClientTimeout:
        return aiohttp.ClientTimeout(total=self.timeout)

    async def _api(
        self,
        session: aiohttp.ClientSession,
        method: str,
        params: dict[str, str],
        *,
        version: str = VK_API_VERSION,
    ) -> dict | list:
        payload = {**params, "v": version}
        try:
            async with session.post(
                f"{self.api_base}/method/{method}",
                data=payload,
                headers={"User-Agent": VK_UA},
            ) as response:
                if response.status >= 400:
                    raise VkError(f"VK API {method} вернул HTTP {response.status}.")
                data = await response.json(content_type=None)
        except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
            if isinstance(exc, VkError):
                raise
            raise VkError(f"Не удалось выполнить запрос {method} к VK API.") from None
        if not isinstance(data, dict):
            raise VkError(f"VK API {method} вернул некорректный ответ.")
        if "error" in data:
            error = data["error"] if isinstance(data["error"], dict) else {}
            code = int(error.get("error_code") or 0)
            msg = str(error.get("error_msg") or f"Ошибка VK API ({code})")
            raise VkApiError(code, msg)
        if "response" not in data:
            raise VkError(f"VK API {method} не вернул response.")
        return data["response"]

    async def start_qr_auth(self) -> dict:
        async with aiohttp.ClientSession(timeout=self._client_timeout()) as session:
            anonym = await self._api(
                session,
                "auth.getAnonymToken",
                {"client_id": VK_APP_ID, "device_id": secrets.token_hex(16)},
            )
            anonymous_token = str(anonym.get("token") or "") if isinstance(anonym, dict) else ""
            if not anonymous_token:
                raise VkError("VK не выдал анонимный токен для QR-входа.")
            code = await self._api(
                session,
                "auth.getAuthCode",
                {
                    "anonymous_token": anonymous_token,
                    "client_id": VK_APP_ID,
                    "device_name": "Chrome Linux",
                    "auth_code_flow": "0",
                },
            )
            if not isinstance(code, dict) or not code.get("auth_hash") or not code.get("auth_url"):
                raise VkError("VK не выдал параметры QR-кода.")
            return {
                "anonymous_token": anonymous_token,
                "auth_hash": str(code["auth_hash"]),
                "auth_url": str(code["auth_url"]),
                "auth_id": str(code.get("auth_id") or ""),
                "expires_in": int(code.get("expires_in") or 300),
                "qr_png": render_qr_png(str(code["auth_url"])),
            }

    async def check_qr_auth(self, anonymous_token: str, auth_hash: str) -> dict:
        async with aiohttp.ClientSession(timeout=self._client_timeout()) as session:
            resp = await self._api(
                session,
                "auth.checkAuthCode",
                {
                    "anonymous_token": anonymous_token,
                    "auth_hash": auth_hash,
                    "client_id": VK_APP_ID,
                    "web_auth": "1",
                },
            )
            return resp if isinstance(resp, dict) else {}

    async def validate_qr_code(self, anonymous_token: str, auth_hash: str, validation_code: str) -> int:
        async with aiohttp.ClientSession(timeout=self._client_timeout()) as session:
            resp = await self._api(
                session,
                "auth.validateAuthCode",
                {
                    "auth_hash": auth_hash,
                    "validation_code": validation_code,
                    "access_token": anonymous_token,
                    "anonymous_token": anonymous_token,
                    "client_id": VK_APP_ID,
                },
            )
            return int(resp.get("status", -1)) if isinstance(resp, dict) else -1

    async def exchange_super_app_token(self, super_app_token: str) -> tuple[str, dict[str, str]]:
        jar = aiohttp.CookieJar(unsafe=True)
        async with aiohttp.ClientSession(cookie_jar=jar, timeout=self._client_timeout()) as session:
            try:
                async with session.post(
                    f"{self.login_base}/?act=connect_code_auth",
                    data={
                        "version": "1",
                        "app_id": VK_APP_ID,
                        "token": super_app_token,
                        "uuid": str(uuid4()),
                        "to": "aHR0cHM6Ly92ay5ydS8=",
                        "oauth_force_hash": "0",
                        "is_registration": "0",
                    },
                    headers={
                        "User-Agent": VK_UA,
                        "Origin": "https://id.vk.ru",
                        "Referer": "https://id.vk.ru/",
                    },
                ) as response:
                    payload = await response.json(content_type=None)
                    cookies = _collect_cookies(session, response)
            except (aiohttp.ClientError, TimeoutError, ValueError):
                raise VkError("Не удалось обменять код подтверждения VK.") from None
        data = payload.get("data") if isinstance(payload, dict) else None
        access_token = str(data.get("access_token") or "") if isinstance(data, dict) else ""
        if access_token:
            return access_token, cookies
        return await self.refresh_web_token(cookies)

    async def refresh_web_token(self, cookies: dict[str, str]) -> tuple[str, dict[str, str]]:
        if not cookies:
            raise VkError("Сессия VK истекла. Войдите в VK заново.")
        cookie_header = "; ".join(f"{key}={value}" for key, value in cookies.items())
        jar = aiohttp.CookieJar(unsafe=True)
        async with aiohttp.ClientSession(cookie_jar=jar, timeout=self._client_timeout()) as session:
            try:
                async with session.post(
                    f"{self.login_base}/?act=web_token",
                    data={"version": "1", "app_id": VK_APP_ID},
                    headers={
                        "User-Agent": VK_UA,
                        "Origin": "https://m.vk.ru",
                        "Referer": "https://m.vk.ru/",
                        "Cookie": cookie_header,
                    },
                ) as response:
                    payload = await response.json(content_type=None)
                    merged = _collect_cookies(session, response, cookies)
            except (aiohttp.ClientError, TimeoutError, ValueError):
                raise VkError("Не удалось обновить сессию VK.") from None
        data = payload.get("data") if isinstance(payload, dict) else None
        access_token = str(data.get("access_token") or "") if isinstance(data, dict) else ""
        if not isinstance(payload, dict) or payload.get("type") != "okay" or not access_token:
            raise VkError("VK отклонил сохранённую сессию. Войдите в VK заново.")
        return access_token, merged

    async def setup_account(
        self,
        access_token: str,
        cookies: dict[str, str] | None = None,
        *,
        existing_auth: dict | None = None,
    ) -> dict:
        async with aiohttp.ClientSession(timeout=self._client_timeout()) as session:
            users = await self._api(session, "users.get", {"access_token": access_token})
            if not isinstance(users, list) or not users or not isinstance(users[0], dict):
                raise VkError("VK не вернул профиль пользователя.")
            user_id = int(users[0]["id"])
            user_name = f"{users[0].get('first_name', '')} {users[0].get('last_name', '')}".strip()

            groups_resp = await self._api(
                session,
                "groups.get",
                {"access_token": access_token, "filter": "admin", "extended": "1"},
            )
            items = groups_resp.get("items", []) if isinstance(groups_resp, dict) else []
            admin_by_id = {
                int(item["id"]): str(item.get("name") or "")
                for item in items
                if isinstance(item, dict) and item.get("id")
            }
            used_titles = set(admin_by_id.values())
            same_user = isinstance(existing_auth, dict) and int(existing_auth.get("user_id") or 0) == user_id

            async def reuse_or_create(existing_gid: int, *, required: bool, exclude_id: int = 0) -> tuple[int, str, bool]:
                if same_user and existing_gid > 0 and existing_gid != exclude_id and existing_gid in admin_by_id:
                    return existing_gid, admin_by_id[existing_gid], False
                title = random_group_title(used_titles)
                used_titles.add(title)
                try:
                    created = await self._api(
                        session,
                        "groups.create",
                        {"access_token": access_token, "title": title, "type": "group"},
                    )
                    gid = int(created["id"]) if isinstance(created, dict) else 0
                    if gid <= 0:
                        raise VkError(f"VK не вернул ID группы {title}.")
                    with suppress(VkError):
                        await self._api(
                            session,
                            "groups.edit",
                            {"access_token": access_token, "group_id": str(gid), "access": "2"},
                        )
                    return gid, title, True
                except VkError:
                    if required:
                        raise
                    for gid, name in admin_by_id.items():
                        if gid != exclude_id:
                            return gid, name, False
                    return 0, "", False

            prev_server_gid = int(existing_auth.get("server_group_id") or 0) if same_user else 0
            prev_helper_gid = int(existing_auth.get("helper_group_id") or 0) if same_user else 0
            server_group_id, server_group_title, created_server = await reuse_or_create(
                prev_server_gid,
                required=True,
            )
            helper_group_id, helper_group_title, created_helper = await reuse_or_create(
                prev_helper_gid,
                required=False,
                exclude_id=server_group_id,
            )

            created_groups: list[dict[str, int | str]] = []
            if created_server:
                created_groups.append({"id": server_group_id, "title": server_group_title})
            if created_helper and helper_group_id > 0:
                created_groups.append({"id": helper_group_id, "title": helper_group_title})

            user_call = await self._api(
                session,
                "messages.getCallToken",
                {"access_token": access_token, "env": "production"},
            )
            server_call = await self._api(
                session,
                "messages.getCallToken",
                {"access_token": access_token, "env": "production", "group_id": str(-server_group_id)},
            )
            user_call_token = str(user_call.get("token") or "") if isinstance(user_call, dict) else ""
            server_call_token = str(server_call.get("token") or "") if isinstance(server_call, dict) else ""
            if not user_call_token or not server_call_token:
                raise VkError("VK не выдал токен звонков.")

            helper_call_token = ""
            if helper_group_id > 0:
                helper_call = await self._api(
                    session,
                    "messages.getCallToken",
                    {"access_token": access_token, "env": "production", "group_id": str(-helper_group_id)},
                )
                helper_call_token = str(helper_call.get("token") or "") if isinstance(helper_call, dict) else ""

            return {
                "user_id": user_id,
                "user_name": user_name,
                "access_token": access_token,
                "cookies": dict(cookies or {}),
                "server_group_id": server_group_id,
                "server_group_title": server_group_title,
                "helper_group_id": helper_group_id,
                "helper_group_title": helper_group_title if helper_group_id else "",
                "created_groups": created_groups,
                "server_token": f"cuid:{user_id}:{server_call_token}",
                "user_call_token": user_call_token,
                "helper_call_token": helper_call_token,
            }

    async def parse_manual_token(self, raw: str, *, existing_auth: dict | None = None) -> dict:
        token = (raw or "").strip()
        if not token or any(ord(char) < 32 or ord(char) == 127 or char.isspace() for char in token):
            raise ValueError("Токен должен быть одной строкой без пробелов.")
        if token.startswith(("vk1.", "vk2.")):
            return await self.setup_account(token, {}, existing_auth=existing_auth)
        if token.startswith(("cuid:", "$", "An_")):
            return {
                "user_id": 0,
                "user_name": "",
                "access_token": "",
                "cookies": {},
                "server_group_id": 0,
                "server_group_title": "",
                "helper_group_id": 0,
                "helper_group_title": "",
                "created_groups": [],
                "server_token": token,
                "user_call_token": "",
                "helper_call_token": "",
            }
        raise ValueError("Нужен токен VK (vk1.a… или cuid:…).")

    async def _refresh_auth(self, auth: dict) -> dict:
        access_token, merged_cookies = await self.refresh_web_token(auth.get("cookies") or {})
        updated = dict(auth)
        updated["access_token"] = access_token
        updated["cookies"] = merged_cookies
        user_id = int(updated.get("user_id") or 0)
        server_group_id = int(updated.get("server_group_id") or 0)
        helper_group_id = int(updated.get("helper_group_id") or 0)
        async with aiohttp.ClientSession(timeout=self._client_timeout()) as session:
            user_call = await self._api(
                session,
                "messages.getCallToken",
                {"access_token": access_token, "env": "production"},
            )
            if isinstance(user_call, dict) and user_call.get("token"):
                updated["user_call_token"] = str(user_call["token"])
            if server_group_id > 0 and user_id > 0:
                server_call = await self._api(
                    session,
                    "messages.getCallToken",
                    {"access_token": access_token, "env": "production", "group_id": str(-server_group_id)},
                )
                if isinstance(server_call, dict) and server_call.get("token"):
                    updated["server_token"] = f"cuid:{user_id}:{server_call['token']}"
            if helper_group_id > 0:
                helper_call = await self._api(
                    session,
                    "messages.getCallToken",
                    {"access_token": access_token, "env": "production", "group_id": str(-helper_group_id)},
                )
                if isinstance(helper_call, dict) and helper_call.get("token"):
                    updated["helper_call_token"] = str(helper_call["token"])
        return updated

    async def create_call_and_flip(self, auth: dict) -> tuple[str, dict]:
        current = dict(auth)
        if not current.get("access_token"):
            if current.get("cookies"):
                current = await self._refresh_auth(current)
            else:
                raise VkError("Для автогенерации комнат нужен вход в VK (по QR или через vk1.a-токен).")

        started = None
        refreshed = False
        async with aiohttp.ClientSession(timeout=self._client_timeout()) as session:
            for attempt in range(1, 4):
                try:
                    started = await self._api(
                        session,
                        "calls.start",
                        {"access_token": str(current["access_token"])},
                        version=VK_CALLS_API_VERSION,
                    )
                    break
                except VkApiError as exc:
                    if exc.code == 5 and current.get("cookies") and not refreshed:
                        refreshed = True
                        current = await self._refresh_auth(current)
                        continue
                    if exc.code == 5:
                        raise VkError("Токен VK истёк. Войдите в VK заново.") from None
                    transient = exc.code in (1, 6, 10) or "internal server error" in str(exc).lower()
                    if transient and attempt < 3:
                        await asyncio.sleep(self.retry_delay * attempt)
                        continue
                    raise

        if not isinstance(started, dict) or not started.get("join_link"):
            raise VkError("VK не вернул ссылку на звонок.")
        join_link = parse_vk_call_url(str(started["join_link"]))

        try:
            flipped = await self.flip_to_server(join_link, current)
        except VkError:
            if current.get("cookies"):
                try:
                    current = await self._refresh_auth(current)
                    flipped = await self.flip_to_server(join_link, current)
                except (VkError, TimeoutError, aiohttp.ClientError) as retry_exc:
                    LOG.warning("VK topology flip skipped after refresh: %s", retry_exc)
                    flipped = False
            else:
                LOG.warning("VK topology flip skipped without cookies")
                flipped = False
        except (TimeoutError, aiohttp.ClientError) as exc:
            LOG.warning("VK topology flip failed: %s", exc)
            flipped = False

        if not flipped:
            LOG.warning("VK call %s stayed without confirmed SERVER topology flip", join_link)
        return join_link, current

    async def _ok_post(self, session: aiohttp.ClientSession, method: str, params: dict[str, str]) -> dict:
        form = {"method": method, "format": "JSON", "application_key": OK_APP_KEY, **params}
        try:
            async with session.post(f"{self.ok_base}/fb.do", data=form) as response:
                if response.status >= 400:
                    raise VkError(f"calls.okcdn.ru вернул HTTP {response.status}.")
                data = await response.json(content_type=None)
        except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
            if isinstance(exc, VkError):
                raise
            raise VkError("Не удалось подключиться к calls.okcdn.ru.") from None
        if not isinstance(data, dict):
            raise VkError("calls.okcdn.ru вернул некорректный ответ.")
        if "error_code" in data:
            raise VkError(f"OK error {data.get('error_code')}: {data.get('error_msg', '')}")
        return data

    async def _ok_join_endpoint(
        self,
        session: aiohttp.ClientSession,
        link_id: str,
        call_token: str,
        community_user_id: int | None,
    ) -> str:
        login_resp = await self._ok_post(
            session,
            "auth.anonymLogin",
            {
                "session_data": json.dumps(
                    {
                        "version": 3,
                        "device_id": str(uuid4()),
                        "client_version": "1.0.1",
                        "client_type": "SDK_JS",
                        "auth_token": call_token,
                    }
                )
            },
        )
        session_key = str(login_resp.get("session_key") or "")
        if not session_key:
            raise VkError("calls.okcdn.ru не выдал session_key.")
        join_params = {
            "joinLink": link_id,
            "isVideo": "false",
            "protocolVersion": "5",
            "session_key": session_key,
        }
        if community_user_id is not None:
            join_params["payload"] = json.dumps({"community_user_id": community_user_id})
        join_resp = await self._ok_post(session, "vchat.joinConversationByLink", join_params)
        endpoint = str(join_resp.get("endpoint") or "")
        if not endpoint:
            raise VkError("calls.okcdn.ru не выдал endpoint комнаты.")
        return endpoint

    async def flip_to_server(self, join_link: str, auth: dict) -> bool:
        match = VK_CALL_PATH.fullmatch(urlsplit(join_link).path)
        if not match:
            return False
        link_id = match[1]
        user_id = int(auth.get("user_id") or 0)
        user_call_token = str(auth.get("user_call_token") or "")
        server_call_token = _extract_server_call_token(str(auth.get("server_token") or ""))
        helper_call_token = str(auth.get("helper_call_token") or "")
        if not (user_id > 0 and user_call_token and server_call_token and helper_call_token):
            return False

        async with aiohttp.ClientSession(timeout=self._client_timeout()) as session:
            endpoints = await asyncio.gather(
                self._ok_join_endpoint(session, link_id, user_call_token, None),
                self._ok_join_endpoint(session, link_id, server_call_token, user_id),
                self._ok_join_endpoint(session, link_id, helper_call_token, user_id),
            )
            sockets: list[aiohttp.ClientWebSocketResponse] = []
            try:
                ws_headers = {
                    "Origin": "https://vk.com",
                    "Referer": "https://vk.com/",
                    "User-Agent": VK_UA,
                }
                sockets = list(
                    await asyncio.gather(
                        *(session.ws_connect(_signaling_url(ep), headers=ws_headers, heartbeat=None) for ep in endpoints)
                    )
                )
                stop_event = asyncio.Event()

                async def watch(ws: aiohttp.ClientWebSocketResponse) -> None:
                    while not stop_event.is_set():
                        msg = await ws.receive()
                        if msg.type != aiohttp.WSMsgType.TEXT:
                            if msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                                return
                            continue
                        if '"topology":"SERVER"' in msg.data or '"topology": "SERVER"' in msg.data:
                            stop_event.set()
                            return
                        try:
                            payload = json.loads(msg.data)
                        except ValueError:
                            continue
                        if isinstance(payload, dict) and (
                            payload.get("topology") == "SERVER"
                            or (
                                isinstance(payload.get("conversation"), dict)
                                and payload["conversation"].get("topology") == "SERVER"
                            )
                        ):
                            stop_event.set()
                            return

                tasks = [asyncio.create_task(watch(ws)) for ws in sockets]
                try:
                    async with asyncio.timeout(self.flip_timeout):
                        await stop_event.wait()
                    return True
                except TimeoutError:
                    return False
                finally:
                    stop_event.set()
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
            finally:
                for ws in sockets:
                    with suppress(Exception):
                        await ws.close()
