"""Common INS/E-number codes seen on Indian packaged-food labels, printed
without the "E"/"INS" prefix (e.g. "(627)" rather than "(E627)").

This is a display-only convenience: a token like "627" is still an
unresolved ingredient until the research job (or the deterministic
CAS/EC/e_number ladder) actually identifies it in the shared KB. The point
is that a user staring at the scan result should see "Disodium Guanylate
(627)" rather than a bare, meaningless "627" while that happens — not that
this table is itself a source of truth for resolution or hazard.
"""

from __future__ import annotations

from typing import Any, Optional

_BARE_NUMBER = frozenset(str(n) for n in range(100, 1600))

# Deliberately small: only codes common enough on Indian retail labels to be
# worth a zero-cost local guess. Everything else still gets a real name once
# the research job and IngredientVerifier identify it.
_NAMES: dict[str, str] = {
    "211": "Sodium Benzoate",
    "202": "Potassium Sorbate",
    "296": "Citric Acid",
    "300": "Ascorbic Acid",
    "301": "Sodium Ascorbate",
    "306": "Tocopherols (Vitamin E)",
    "322": "Lecithin",
    "327": "Calcium Lactate",
    "330": "Citric Acid",
    "331": "Sodium Citrate",
    "332": "Potassium Citrate",
    "334": "Tartaric Acid",
    "339": "Sodium Phosphate",
    "341": "Calcium Phosphate",
    "407": "Carrageenan",
    "412": "Guar Gum",
    "414": "Gum Arabic",
    "415": "Xanthan Gum",
    "440": "Pectin",
    "450": "Diphosphates",
    "451": "Triphosphates",
    "471": "Mono- and Diglycerides of Fatty Acids",
    "472": "Esters of Mono- and Diglycerides",
    "481": "Sodium Stearoyl Lactylate",
    "500": "Sodium Carbonate",
    "503": "Ammonium Carbonate",
    "508": "Potassium Chloride",
    "621": "Monosodium Glutamate",
    "627": "Disodium Guanylate",
    "631": "Disodium Inosinate",
    "635": "Disodium 5'-Ribonucleotides",
}


def bare_number_name(raw_token: str) -> Optional[str]:
    """Best-effort display name for a bare 3-4 digit INS/E-number token.

    Returns None for anything that isn't a plausible bare code, or that
    isn't in the small common-codes table — callers fall back to the raw
    token in that case, same as before this existed.
    """

    token = (raw_token or "").strip()
    if token not in _BARE_NUMBER:
        return None
    name = _NAMES.get(token)
    if not name:
        return None
    return f"{name} ({token})"


def effective_display_name(ingredient: Any) -> str:
    """The one name shown for an ingredient row — resolved display name,
    else the bare-number guess, else the raw token.

    Every place that shows or validates an ingredient name (the rendered
    table, and guard_out's check that the narration only names ingredients
    that are actually in the structured findings) must call this one
    function rather than reimplementing the fallback — two independent
    copies of "display_name or raw_token" silently drifted apart the first
    time one of them learned about bare-number names and the other didn't.
    """

    return ingredient.display_name or bare_number_name(ingredient.raw_token) or ingredient.raw_token
