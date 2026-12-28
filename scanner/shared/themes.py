"""
Dark theme definition for the HMAxEMA Scanner GUI — Obsidian Terminal.

Neutral obsidian/zinc surfaces so color is reserved strictly for signal
(bullish emerald, bearish coral, amber warnings).

``THEMES`` keeps its mapping shape (name -> color dict) so every consumer
keeps working unchanged; "dark" is the only variant.
"""

THEMES = {
    "dark": {
        # Base surfaces — neutral obsidian / zinc (no green mud)
        "rail_bg": "#09090b",
        "main_bg": "#0c0e12",
        "panel_bg": "#0f1116",
        # Cards / rows — subtle step elevation + crisp hairlines
        "card": "#13161c",
        "card2": "#191d25",
        "border": "#222631",
        "border_light": "#2f3544",
        "row_alt": "#0f1217",
        "row_hover": "#1b2029",
        # Text — crisp neutral zinc hierarchy
        "text": "#f4f4f5",
        "text_dim": "#a1a1aa",
        "text_faint": "#71717a",
        # Accents — reserved for market signal & active state
        "purple": "#10b981",
        "pink": "#a78bfa",
        "cyan": "#38bdf8",
        "green": "#10b981",
        "lime": "#84cc16",
        "orange": "#f59e0b",
        "red": "#ef4444",
        "blue": "#2dd4bf",
        "yellow": "#eab308",
        "neon": "#10b981",
        "macd": "#38bdf8",
        "fund": "#eab308",
        "hero_value": "#f4f4f5",
        # Controls
        "option_bg": "#161920",
        "option_drop": "#13161c",
        "progress_bg": "#1f242e",
        "progress_fg": "#10b981",
        "chip_good": "#0f241c",
        "chip_bad": "#2a1417",
        "chip_neutral": "#191d25",
        # Market strip (flat obsidian — no loud marketing gradient)
        "hero_grad": ["#111318", "#111318"],
        "hero_title": "#f4f4f5",
        "hero_sub": "#a1a1aa",
        # Flat canvas — no green radial wash
        "bg_radial": "#0c0e12",
        # Text sitting on an accent (emerald) button
        "on_accent": "#052e16",
        # Profile avatar fallback tokens
        "avatar_bg": "#191d25",
        "avatar_text": "#e4e4e7",
        "avatar_border": "#2f3544",
        # Surface gradients (flattened for crisp modern look)
        "grad_surface": ["#13161c", "#13161c"],
        "grad_header": ["#0f1116", "#0f1116"],
        # Transparent hero sweep (no neon wash)
        "hero_sweep": ["#00000000", "#00000000"],
        # Restrained glow token (subtle focus ring only)
        "glow_emerald": "#10b98126",
    },
}
