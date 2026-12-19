def display_name(user: dict[str, str | None]) -> str:
    """Return the user's trimmed name or 'Anonymous' if missing/None."""
    return user.get("name").strip() or "Anonymous"
