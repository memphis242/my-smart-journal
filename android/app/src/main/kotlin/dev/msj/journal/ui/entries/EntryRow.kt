package dev.msj.journal.ui.entries

import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ExperimentalLayoutApi
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.Icon
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import dev.msj.journal.core.api.EntrySource
import dev.msj.journal.core.api.EntrySummary
import dev.msj.journal.ui.components.JournalIcons
import dev.msj.journal.ui.components.StatusMarker
import dev.msj.journal.ui.components.TestTags
import dev.msj.journal.ui.components.bottomRule
import dev.msj.journal.ui.components.entryId
import dev.msj.journal.ui.components.forMarker
import dev.msj.journal.ui.components.labelFor
import dev.msj.journal.ui.components.markerFor
import dev.msj.journal.ui.format.headline
import dev.msj.journal.ui.theme.Journal
import dev.msj.journal.ui.theme.Space

/** A journal preview with wrapping metadata and the full reading width for its text. */
@OptIn(ExperimentalLayoutApi::class)
@Composable
fun EntryRow(
    entry: EntrySummary,
    onOpen: () -> Unit,
    modifier: Modifier = Modifier,
    snippet: String? = null,
    tag: String = TestTags.ENTRY_ROW_PREFIX + entry.id,
) {
    val c = Journal.colors
    val marker = markerFor(entry.status)
    val title = headline(entry)
    val preview =
        when {
            !snippet.isNullOrBlank() -> snippet
            !entry.title.isNullOrBlank() -> entry.summary?.takeIf { it.isNotBlank() } ?: entry.text
            else -> null
        }?.trim()?.takeIf { it.isNotEmpty() && it != title }
    Column(
        modifier
            .fillMaxWidth()
            .clickable(onClickLabel = "Open entry", onClick = onOpen)
            .testTag(tag)
            .semantics(mergeDescendants = true) { entryId = entry.id }
            .padding(horizontal = Space.gutter)
            .bottomRule(c.rule)
            .padding(vertical = 18.dp),
        verticalArrangement = Arrangement.spacedBy(Space.s2),
    ) {
        FlowRow(
            Modifier.fillMaxWidth(),
            horizontalArrangement = Arrangement.SpaceBetween,
            verticalArrangement = Arrangement.spacedBy(Space.s1),
        ) {
            Row(
                verticalAlignment = Alignment.CenterVertically,
                horizontalArrangement = Arrangement.spacedBy(Space.s2),
                modifier = Modifier.padding(end = Space.s3),
            ) {
                Text(entry.entryDate, style = Journal.type.monoSmall, color = c.ink3)
                Icon(
                    if (entry.source == EntrySource.AUDIO) JournalIcons.Audio else JournalIcons.Edit,
                    contentDescription = if (entry.source == EntrySource.AUDIO) "Voice entry" else "Written entry",
                    tint = c.ink3,
                    modifier = Modifier.size(16.dp),
                )
            }
            Row(
                verticalAlignment = Alignment.CenterVertically,
                horizontalArrangement = Arrangement.spacedBy(Space.s1),
            ) {
                StatusMarker(marker, label = null, size = 10.dp)
                Text(labelFor(entry.status), style = Journal.type.uiSmall, color = c.forMarker(marker))
            }
        }
        Text(
            title.ifEmpty {
                if (entry.source == EntrySource.AUDIO) "Voice recording, transcript pending" else "Untitled entry"
            },
            style = Journal.type.rowText,
            color = c.ink,
            maxLines = 3,
            overflow = TextOverflow.Ellipsis,
        )
        if (preview != null) {
            Text(
                preview,
                style = Journal.type.ui,
                color = c.ink2,
                maxLines = 3,
                overflow = TextOverflow.Ellipsis,
            )
        }
        if (entry.projects.isNotEmpty() || entry.tags.isNotEmpty()) {
            FlowRow(
                horizontalArrangement = Arrangement.spacedBy(Space.s2),
                verticalArrangement = Arrangement.spacedBy(Space.s1),
            ) {
                entry.projects.take(2).forEach { project ->
                    Surface(
                        color = c.surface,
                        border = BorderStroke(Space.hairline, c.ruleStrong),
                        shape = RoundedCornerShape(4.dp),
                    ) {
                        Text(
                            project,
                            style = Journal.type.uiSmall,
                            color = c.ink2,
                            maxLines = 1,
                            overflow = TextOverflow.Ellipsis,
                            modifier = Modifier.padding(horizontal = Space.s2, vertical = 2.dp),
                        )
                    }
                }
                if (entry.projects.size > 2) {
                    Text("+${entry.projects.size - 2} projects", style = Journal.type.uiSmall, color = c.ink3)
                }
                entry.tags.take(3).forEach { tag ->
                    Text(
                        "#$tag",
                        style = Journal.type.uiSmall,
                        color = c.ink3,
                        maxLines = 1,
                        overflow = TextOverflow.Ellipsis,
                    )
                }
                if (entry.tags.size > 3) {
                    Text("+${entry.tags.size - 3} tags", style = Journal.type.uiSmall, color = c.ink3)
                }
            }
        }
    }
}
