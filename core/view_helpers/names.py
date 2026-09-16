def middle_initial(middle_name):
    cleaned = (middle_name or "").strip()
    if not cleaned:
        return ""
    return f"{cleaned[0].upper()}."


def formal_full_name(first_name="", middle_name="", last_name="", fallback=""):
    first = (first_name or "").strip()
    middle = middle_initial(middle_name)
    last = (last_name or "").strip()
    name_parts = [part for part in (first, middle, last) if part]
    return " ".join(name_parts) or (fallback or "").strip()


def formal_user_full_name(user, fallback_username=True):
    if not user:
        return ""
    profile = getattr(user, "userprofile", None)
    fallback = (user.username or "").strip() if fallback_username else ""
    return formal_full_name(
        user.first_name,
        getattr(profile, "middle_name", ""),
        user.last_name,
        fallback=fallback,
    )
