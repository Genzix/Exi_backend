from django.contrib.auth.hashers import check_password, make_password

from accounts.user_preferences import get_section_preferences, update_section_preferences


def _raw_state(user_id):
    prefs = get_section_preferences(user_id, "chat_lock") or {}
    return {
        "locked_chat_ids": list(prefs.get("locked_chat_ids") or []),
        "secret_code_hash": prefs.get("secret_code_hash") or "",
        "hide_locked_chats": bool(prefs.get("hide_locked_chats", False)),
    }


def _save_state(user_id, state):
    update_section_preferences(user_id, "chat_lock", state)


def get_chat_lock_state(user_id):
    state = _raw_state(user_id)
    has_code = bool(state["secret_code_hash"])
    return {
        "locked_chat_ids": state["locked_chat_ids"],
        "has_secret_code": has_code,
        "hide_locked_chats": bool(state["hide_locked_chats"] and has_code),
    }


def is_chat_locked(user_id, chat_id):
    return str(chat_id) in _raw_state(user_id)["locked_chat_ids"]


def lock_chat(user_id, chat_id):
    state = _raw_state(user_id)
    cid = str(chat_id)
    if cid not in state["locked_chat_ids"]:
        state["locked_chat_ids"].append(cid)
        _save_state(user_id, state)
    return get_chat_lock_state(user_id)


def unlock_chat(user_id, chat_id):
    state = _raw_state(user_id)
    cid = str(chat_id)
    if cid in state["locked_chat_ids"]:
        state["locked_chat_ids"] = [x for x in state["locked_chat_ids"] if x != cid]
        _save_state(user_id, state)
    return get_chat_lock_state(user_id)


def set_secret_code(user_id, secret_code=None, hide_locked_chats=None):
    state = _raw_state(user_id)
    if secret_code is not None:
        code = str(secret_code).strip()
        if len(code) < 4:
            return None, "Secret code must be at least 4 characters."
        state["secret_code_hash"] = make_password(code)
        if hide_locked_chats is None:
            state["hide_locked_chats"] = True

    if hide_locked_chats is not None:
        if hide_locked_chats and not state["secret_code_hash"]:
            return None, "Set a secret code before hiding locked chats."
        state["hide_locked_chats"] = bool(hide_locked_chats)

    _save_state(user_id, state)
    return get_chat_lock_state(user_id), None


def verify_secret_code(user_id, secret_code):
    state = _raw_state(user_id)
    code_hash = state["secret_code_hash"]
    if not code_hash or not secret_code:
        return False
    return check_password(str(secret_code).strip(), code_hash)


def clear_secret_code(user_id, secret_code=None):
    state = _raw_state(user_id)
    if state["secret_code_hash"] and secret_code is not None:
        if not verify_secret_code(user_id, secret_code):
            return None, "Incorrect secret code."
    state["secret_code_hash"] = ""
    state["hide_locked_chats"] = False
    _save_state(user_id, state)
    return get_chat_lock_state(user_id), None
