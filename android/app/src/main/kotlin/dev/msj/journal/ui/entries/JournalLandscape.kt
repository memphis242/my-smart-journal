package dev.msj.journal.ui.entries

import androidx.compose.foundation.Canvas
import androidx.compose.runtime.Composable
import androidx.compose.runtime.Immutable
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clipToBounds
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.Path
import androidx.compose.ui.graphics.StrokeCap
import androidx.compose.ui.graphics.drawscope.Stroke
import androidx.compose.ui.graphics.drawscope.withTransform
import androidx.compose.ui.graphics.vector.PathParser
import dev.msj.journal.ui.theme.Journal

/** A landscape printed along the bottom of the cover, with clear sky above the controls. */
@Composable
internal fun JournalLandscape(modifier: Modifier = Modifier) {
    val dark = Journal.colors.isDark
    val palette = if (dark) NightLandscape else DayLandscape
    Canvas(modifier.clipToBounds()) {
        drawRect(palette.sky)
        val artHeight = minOf(size.height * 0.60f, size.width * 120f / 900f)
        withTransform({
            translate(top = size.height - artHeight)
            scale(size.width / 900f, artHeight / 120f, pivot = Offset.Zero)
        }) {
            if (dark) {
                drawPath(Moon, palette.disc)
                for (star in Stars) {
                    drawCircle(palette.detail, star.third, Offset(star.first, star.second))
                }
            } else {
                drawCircle(palette.disc, 23f, Offset(603f, 35f))
                drawPath(Clouds, palette.detail, style = Stroke(0.8f, cap = StrokeCap.Round))
                drawPath(Birds, palette.detail, style = Stroke(1.2f, cap = StrokeCap.Round))
            }
            drawPath(FarRidge, palette.far)
            drawPath(FarContours, palette.sky.copy(alpha = 0.6f), style = Stroke(0.7f, cap = StrokeCap.Round))
            drawPath(MiddleRidge, palette.middle)
            drawPath(MiddleContours, palette.far, style = Stroke(0.8f, cap = StrokeCap.Round))
            drawPath(NearRidge, palette.near)
            for (pine in Pines) drawPath(pine, palette.ink)
            drawPath(GroundContours, palette.ink.copy(alpha = 0.55f), style = Stroke(0.7f, cap = StrokeCap.Round))
        }
    }
}

@Immutable
private data class LandscapePalette(
    val sky: Color,
    val far: Color,
    val middle: Color,
    val near: Color,
    val ink: Color,
    val disc: Color,
    val detail: Color,
)

private val DayLandscape =
    LandscapePalette(
        sky = Color(0xFFEEEFE3),
        far = Color(0xFFC6D5C5),
        middle = Color(0xFF93B3A2),
        near = Color(0xFF578676),
        ink = Color(0xFF285549),
        disc = Color(0xFFE6A655),
        detail = Color(0xFF516E62),
    )

private val NightLandscape =
    LandscapePalette(
        sky = Color(0xFF192C46),
        far = Color(0xFF384F70),
        middle = Color(0xFF2B4363),
        near = Color(0xFF1B3451),
        ink = Color(0xFF091728),
        disc = Color(0xFFFBE6B8),
        detail = Color(0xFFB6CBE1),
    )

private fun landscapePath(data: String): Path = PathParser().parsePathString(data).toPath()

private val Moon = landscapePath("M613 12a22 22 0 1 0 17 34 20 20 0 0 1-17-34Z")
private val Clouds = landscapePath("M350 25h44m9 0h17M386 30h55m-7 5h20M673 16h31m8 0h17M697 21h55")
private val Birds = landscapePath("M459 21q5-5 10 0 5-5 10 0M492 30q4-4 8 0 4-4 8 0")

private val FarRidge =
    landscapePath(
        "M0 120 85 118 143 113 184 96 214 99 270 76 299 87 332 65 356 72 " +
            "393 39 408 45 435 28 461 45 480 39 521 65 546 56 576 71 608 51 " +
            "624 59 651 41 685 64 714 58 746 76 782 60 815 78 848 66 900 86V120Z",
    )

private val FarContours =
    landscapePath(
        "m435 30-8 22-17 18m24-30-4 21-11 14m19-33 5 14 19 15" +
            "m-65-29-7 18-16 12m29-23-2 13-13 14m262-34-8 20-19 16m28-27 3 15 14 15 " +
            "M339 71l9 8 19 4m115-37 10 13 22 14m100-16-7 13-13 12m-312 1-14 12m526-28-9 16-16 11",
    )

private val MiddleRidge =
    landscapePath(
        "M0 120 85 113 143 116 201 101 232 107 276 94 299 99 325 85 348 92 " +
            "384 81 413 88 447 65 459 70 488 48 504 57 525 52 555 78 572 75 " +
            "609 96 639 92 675 100 714 89 746 97 779 88 814 100 856 94 900 108V120Z",
    )

private val MiddleContours =
    landscapePath(
        "m488 50-11 27-25 19m36-37-7 24-18 14m30-33-3 21-13 14m19-33 7 21 26 18" +
            "m-23-37 4 15 15 12m-77-23-8 19-20 13m-59-21 15 8 17 1m125-15 13 14 20 9 " +
            "M346 97l35-6 25 8m-74 5 48-7 17 5m218 4 26-6 27 8m39-7 17-5 21 6m52 4 20-9 25 8",
    )

private val NearRidge =
    landscapePath(
        "M0 120 104 117 184 119 238 114 290 117 342 106 381 110 425 103 467 107 " +
            "509 100 552 110 595 106 632 112 670 102 708 103 744 96 781 104 817 107 " +
            "855 112 900 110V120Z",
    )

private val GroundContours =
    landscapePath(
        "m279 119 48-5m-6 4 37-3m33-2 22-2m15 6 33-3m23-7 23-2m30 9 31 1" +
            "m22 1 21-3m36 7 24-3m33-5 30-3m5 6 19-2m47 3 25 2",
    )

private val Stars =
    listOf(
        Triple(343f, 31f, 0.8f),
        Triple(390f, 13f, 1f),
        Triple(446f, 24f, 0.7f),
        Triple(477f, 10f, 0.9f),
        Triple(532f, 15f, 0.65f),
        Triple(566f, 7f, 0.8f),
        Triple(656f, 18f, 0.8f),
        Triple(689f, 33f, 0.7f),
        Triple(730f, 11f, 0.9f),
        Triple(774f, 22f, 0.65f),
        Triple(815f, 12f, 0.8f),
        Triple(861f, 31f, 0.7f),
    )

private val Pines =
    listOf(
        Triple(329f, 112f, 12f),
        Triple(346f, 110f, 18f),
        Triple(359f, 112f, 11f),
        Triple(687f, 105f, 19f),
        Triple(702f, 104f, 26f),
        Triple(718f, 106f, 17f),
        Triple(756f, 105f, 31f),
        Triple(775f, 107f, 22f),
        Triple(791f, 108f, 14f),
        Triple(831f, 116f, 25f),
        Triple(851f, 118f, 36f),
        Triple(873f, 119f, 22f),
    ).map { (x, y, height) ->
        Path().apply {
            moveTo(x, y - height)
            relativeLineTo(-height * 0.16f, height * 0.30f)
            relativeLineTo(height * 0.08f, 0f)
            relativeLineTo(-height * 0.18f, height * 0.26f)
            relativeLineTo(height * 0.10f, 0f)
            relativeLineTo(-height * 0.23f, height * 0.30f)
            relativeLineTo(height * 0.35f, 0f)
            lineTo(x - height * 0.04f, y)
            relativeLineTo(height * 0.08f, 0f)
            relativeLineTo(0f, -height * 0.14f)
            relativeLineTo(height * 0.35f, 0f)
            relativeLineTo(-height * 0.23f, -height * 0.30f)
            relativeLineTo(height * 0.10f, 0f)
            relativeLineTo(-height * 0.18f, -height * 0.26f)
            relativeLineTo(height * 0.08f, 0f)
            close()
        }
    }
