import json
from typing import Any, Optional
import requests


API_ROOT = "https://api.telegram.org/bot{token}/{method}"


class TelegramAPIError(RuntimeError):
    pass


class TelegramBot:
    def __init__(self, token: str):
        self.token = token.strip()

    def request(self, method: str, data: Optional[dict[str, Any]] = None, timeout: int = 20) -> dict[str, Any]:
        url = API_ROOT.format(token=self.token, method=method)
        payload = data or {}
        try:
            response = requests.post(url, json=payload, timeout=timeout)
            result = response.json()
        except Exception as exc:
            raise TelegramAPIError(f"Telegram request failed: {exc}") from exc
        if not result.get("ok"):
            raise TelegramAPIError(result.get("description", "Unknown Telegram API error"))
        return result.get("result")

    def get_me(self) -> dict[str, Any]:
        return self.request("getMe")

    def set_webhook(self, url: str, drop_pending_updates: bool = False) -> dict[str, Any]:
        return self.request("setWebhook", {"url": url, "drop_pending_updates": drop_pending_updates})

    def send_message(
        self,
        chat_id: int | str,
        text: str,
        reply_markup: Optional[dict[str, Any]] = None,
        parse_mode: Optional[str] = "HTML",
        disable_web_page_preview: bool = True,
    ) -> dict[str, Any]:
        data: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text,
            "disable_web_page_preview": disable_web_page_preview,
        }
        if parse_mode:
            data["parse_mode"] = parse_mode
        if reply_markup:
            data["reply_markup"] = reply_markup
        return self.request("sendMessage", data)

    def edit_message_text(
        self,
        chat_id: int | str,
        message_id: int,
        text: str,
        reply_markup: Optional[dict[str, Any]] = None,
        parse_mode: Optional[str] = "HTML",
    ) -> dict[str, Any]:
        data: dict[str, Any] = {"chat_id": chat_id, "message_id": message_id, "text": text}
        if parse_mode:
            data["parse_mode"] = parse_mode
        if reply_markup:
            data["reply_markup"] = reply_markup
        return self.request("editMessageText", data)

    def answer_callback_query(self, callback_query_id: str, text: str = "", show_alert: bool = False) -> dict[str, Any]:
        return self.request("answerCallbackQuery", {"callback_query_id": callback_query_id, "text": text, "show_alert": show_alert})

    def get_chat_member(self, chat_id: int | str, user_id: int) -> dict[str, Any]:
        return self.request("getChatMember", {"chat_id": chat_id, "user_id": user_id})

    def delete_message(self, chat_id: int | str, message_id: int) -> dict[str, Any]:
        return self.request("deleteMessage", {"chat_id": chat_id, "message_id": message_id})

    def copy_message(self, chat_id: int | str, from_chat_id: int | str, message_id: int) -> dict[str, Any]:
        return self.request("copyMessage", {"chat_id": chat_id, "from_chat_id": from_chat_id, "message_id": message_id})


def inline_keyboard(rows: list[list[tuple[str, str]]]) -> dict[str, Any]:
    return {"inline_keyboard": [[{"text": text, "callback_data": data} for text, data in row] for row in rows]}


def reply_keyboard(rows: list[list[str]], one_time: bool = False) -> dict[str, Any]:
    return {
        "keyboard": [[{"text": text} for text in row] for row in rows],
        "resize_keyboard": True,
        "one_time_keyboard": one_time,
        "is_persistent": True,
    }


def remove_keyboard() -> dict[str, Any]:
    return {"remove_keyboard": True}
