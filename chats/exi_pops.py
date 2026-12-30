"""
EXI Pop catalogue.

Mirrors the app's catalogue (exi app: lib/models/exi_pop.dart, ExiPopItem.all).
The `id` is what a sent message stores as `pop_type`, so it must stay stable.
When the app adds a Pop, add the same id here or the server will reject it.
"""

# (id, name, category, emoji)
EXI_POPS = (
    ("kiss", "Kiss", "love", "💋"),
    ("heart_blast", "Heart Blast", "love", "💖"),
    ("slipper", "Slipper", "fun", "👠"),
    ("boo", "Boo", "fun", "👻"),
    ("confetti", "Confetti", "fun", "🎉"),
    ("reply", "Reply", "reactions", "↩️"),
    ("love_letter", "Love Letter", "love", "💌"),
    ("cupid", "Cupid", "love", "💘"),
    ("rose_petals", "Rose Petals", "love", "🌹"),
    ("fireworks", "Fireworks", "fun", "🎆"),
    ("disco", "Disco", "fun", "🪩"),
    ("lightning", "Lightning", "fun", "⚡"),
    ("rocket", "Rocket", "fun", "🚀"),
    ("snowfall", "Snowfall", "fun", "❄️"),
    ("money_rain", "Money Rain", "fun", "💸"),
    ("magic", "Magic", "fun", "🪄"),
    ("clap", "Clap", "reactions", "👏"),
    ("mind_blown", "Mind Blown", "reactions", "🤯"),
    ("fire", "Fire", "reactions", "🔥"),
    ("skull", "Skull", "reactions", "💀"),
    ("hundred", "Hundred", "reactions", "💯"),
    ("laughing", "Crying Laughing", "reactions", "😂"),
    ("sparkle_bomb", "Sparkle Bomb", "fun", "✨"),
)

# Older server-only types, still accepted so existing clients/messages keep working.
LEGACY_POP_TYPES = (
    ("buzz", "Nudge & Buzz"),
    ("scratch_card", "Scratch Card Reveal"),
    ("flash", "Flash Pop"),
    ("heartbeat", "Heartbeat Pulse"),
    ("gift_box", "Gift Box Open"),
)

EXI_POP_CATEGORIES = (
    ("love", "Love"),
    ("fun", "Fun"),
    ("reactions", "Reactions"),
)

EXI_POP_INTENSITIES = (
    ("gentle", "Gentle"),
    ("classic", "Classic"),
    ("wild", "Wild"),
)

POP_TYPE_CHOICES = tuple((p[0], p[1]) for p in EXI_POPS) + LEGACY_POP_TYPES
POP_TYPE_IDS = tuple(c[0] for c in POP_TYPE_CHOICES)


def catalogue():
    """The catalogue as JSON-friendly dicts, for the attachment menu."""
    return [
        {"id": pid, "name": name, "category": cat, "emoji": emoji}
        for pid, name, cat, emoji in EXI_POPS
    ]


def pop_content(data, now_iso):
    """The JSON stored in Message.content for an EXI Pop."""
    # A GIF or animated reaction from the admin panel. Only its id: the link
    # is made when the message is read. An app that doesn't know it plays
    # `pop_type` as always.
    media = {"media_id": data["media_id"]} if data.get("media_id") else {}
    return {
        **media,
        "attachment_type": "exi_pop",
        "pop_type": data.get("pop_type", "confetti"),
        "text": data.get("content", ""),
        "effect": data.get("effect", "burst"),
        "sound": data.get("sound", "pop"),
        "auto_dismiss_seconds": data.get("auto_dismiss_seconds", 5),
        "intensity": data.get("intensity", "classic"),
        "seed": data.get("seed", 0),
        "combo": data.get("combo", 1),
        "interactive_data": data.get("interactive_data", {}),
        "is_opened": False,
        "created_at": now_iso,
    }
