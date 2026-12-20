package dev.msj.journal.ui.theme

import androidx.compose.runtime.Immutable
import androidx.compose.runtime.staticCompositionLocalOf
import androidx.compose.ui.graphics.Color

/**
 * Design tokens, ported from web/src/styles/tokens.css. Components use only
 * these names; nothing carries a literal color that works in one theme only.
 *
 * Light: warm paper and evergreen ink.
 * Dark: midnight blue and lamplight.
 * The state colors (queued, progress, done, attention, failed) carry state only.
 */
@Immutable
data class JournalColors(
    val isDark: Boolean,
    val bg: Color,
    val bgBand: Color,
    val surface: Color,
    val surfaceRaised: Color,
    val field: Color,
    val fieldReadonly: Color,
    val fieldBorder: Color,
    val fieldBorderStrong: Color,
    val rule: Color,
    val ruleStrong: Color,
    /** The notebook margin line beside the date column; a neutral rule, not a state. */
    val margin: Color,
    val ink: Color,
    val ink2: Color,
    val ink3: Color,
    val inkDisabled: Color,
    val accent: Color,
    val accentPressed: Color,
    val accentInk: Color,
    val accentTint: Color,
    val accentTintStrong: Color,
    val hover: Color,
    val press: Color,
    val backdrop: Color,
    val stQueued: Color,
    val stProgress: Color,
    val stDone: Color,
    val stAttention: Color,
    val stFailed: Color,
    val stFailedTint: Color,
    val stAttentionTint: Color,
    val stProgressTint: Color,
)

val LightColors =
    JournalColors(
        isDark = false,
        bg = Color(0xFFFBFAF5),
        bgBand = Color(0xFFF0F0E7),
        surface = Color(0xFFF6F5EE),
        surfaceRaised = Color(0xFFFFFFFF),
        field = Color(0xFFFFFFFF),
        fieldReadonly = Color(0xFFF0EDE6),
        fieldBorder = Color(0xFF8A8375),
        fieldBorderStrong = Color(0xFF5C564C),
        rule = Color(0xFFDCD7CC),
        ruleStrong = Color(0xFFC3BCAE),
        margin = Color(0xFFC3BCAE),
        ink = Color(0xFF1E332E),
        ink2 = Color(0xFF43534E),
        ink3 = Color(0xFF5C6964),
        inkDisabled = Color(0xFF9F998D),
        accent = Color(0xFF17604D),
        accentPressed = Color(0xFF104936),
        accentInk = Color(0xFFFFFFFF),
        accentTint = Color(0xFFE0EEE6),
        accentTintStrong = Color(0xFFC3DFD1),
        hover = Color(0x0D1C1B18),
        press = Color(0x171C1B18),
        backdrop = Color(0x6B1E1C18),
        stQueued = Color(0xFF6C665B),
        stProgress = Color(0xFF0B6A77),
        stDone = Color(0xFF2B6C3E),
        stAttention = Color(0xFF965600),
        stFailed = Color(0xFFAD281D),
        stFailedTint = Color(0xFFF6E3DF),
        stAttentionTint = Color(0xFFF4E9D6),
        stProgressTint = Color(0xFFDCECEE),
    )

val DarkColors =
    JournalColors(
        isDark = true,
        bg = Color(0xFF111C2A),
        bgBand = Color(0xFF182638),
        surface = Color(0xFF1B2A3B),
        surfaceRaised = Color(0xFF223448),
        field = Color(0xFF101A29),
        fieldReadonly = Color(0xFF172537),
        fieldBorder = Color(0xFF6B6F77),
        fieldBorderStrong = Color(0xFF9A9EA6),
        rule = Color(0xFF293A4D),
        ruleStrong = Color(0xFF42536A),
        margin = Color(0xFF42536A),
        ink = Color(0xFFF4EDE0),
        ink2 = Color(0xFFC4D1DF),
        ink3 = Color(0xFFA3B5CA),
        inkDisabled = Color(0xFF64625E),
        accent = Color(0xFFF6C785),
        accentPressed = Color(0xFFFFDA9D),
        accentInk = Color(0xFF231D15),
        accentTint = Color(0xFF3B322B),
        accentTintStrong = Color(0xFF514331),
        hover = Color(0x0FEBE7DF),
        press = Color(0x1AEBE7DF),
        backdrop = Color(0x9E040506),
        stQueued = Color(0xFF9A978F),
        stProgress = Color(0xFF52B6C2),
        stDone = Color(0xFF72C088),
        stAttention = Color(0xFFE1A34C),
        stFailed = Color(0xFFF07C70),
        stFailedTint = Color(0xFF3A2321),
        stAttentionTint = Color(0xFF382C1B),
        stProgressTint = Color(0xFF183238),
    )

val LocalJournalColors = staticCompositionLocalOf { LightColors }
