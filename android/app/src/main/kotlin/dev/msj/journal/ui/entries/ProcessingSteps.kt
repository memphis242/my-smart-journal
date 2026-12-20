package dev.msj.journal.ui.entries

import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.text.selection.SelectionContainer
import androidx.compose.material3.Icon
import androidx.compose.material3.LinearProgressIndicator
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.semantics.stateDescription
import androidx.compose.ui.unit.dp
import dev.msj.journal.core.api.EntryDetail
import dev.msj.journal.core.api.Job
import dev.msj.journal.ui.components.InlineAction
import dev.msj.journal.ui.components.JournalIcons
import dev.msj.journal.ui.components.MarkerKind
import dev.msj.journal.ui.components.SectionLabel
import dev.msj.journal.ui.components.StatusMarker
import dev.msj.journal.ui.components.TestTags
import dev.msj.journal.ui.components.bottomRule
import dev.msj.journal.ui.components.forMarker
import dev.msj.journal.ui.components.topRule
import dev.msj.journal.ui.format.formatTime
import dev.msj.journal.ui.theme.Journal
import dev.msj.journal.ui.theme.Space

/** Current-revision work, with failures visible on arrival and completed work one tap away. */
@Composable
internal fun ProcessingSteps(
    detail: EntryDetail,
    refreshing: Boolean,
    onRefresh: () -> Unit,
) {
    val jobs =
        detail.jobs.filter {
            (it.revision == null || it.revision == detail.revision) && it.status != "superseded"
        }
    if (jobs.isEmpty()) return
    val c = Journal.colors
    val failed = jobs.any { it.status == "failed" }
    var open by rememberSaveable(detail.id, detail.revision, failed) { mutableStateOf(failed) }
    val done = jobs.count { it.status == "done" }
    Column(Modifier.fillMaxWidth().topRule(c.rule)) {
        Row(
            Modifier
                .fillMaxWidth()
                .heightIn(min = Space.control)
                .testTag(TestTags.DETAIL_PROCESSING)
                .clickable(
                    role = Role.Button,
                    onClickLabel = if (open) "Hide processing steps" else "Show processing steps",
                ) {
                    open = !open
                }.semantics { stateDescription = if (open) "Expanded" else "Collapsed" }
                .padding(vertical = Space.s3),
            verticalAlignment = Alignment.CenterVertically,
            horizontalArrangement = Arrangement.spacedBy(Space.s3),
        ) {
            Column(Modifier.weight(1f), verticalArrangement = Arrangement.spacedBy(Space.s1)) {
                SectionLabel("Processing")
                Text("$done of ${jobs.size} steps done", style = Journal.type.monoSmall, color = c.ink2)
            }
            if (failed) StatusMarker(MarkerKind.FAILED, "Processing failed")
            Icon(if (open) JournalIcons.ChevronDown else JournalIcons.ChevronRight, null, tint = c.ink3)
        }
        if (open) {
            jobs.forEach { ProcessingStep(it) }
            InlineAction(if (refreshing) "Refreshing" else "Refresh steps", onRefresh, enabled = !refreshing)
        }
    }
}

@Composable
private fun ProcessingStep(job: Job) {
    val c = Journal.colors
    val blocked = job.status == "queued" && job.blockedBy.isNotEmpty()
    val hasWarnings = job.status == "done" && (job.lastError != null || job.attempts > 1)
    val marker =
        when (job.status) {
            "done" -> if (hasWarnings) MarkerKind.ATTENTION else MarkerKind.DONE
            "running" -> MarkerKind.PROGRESS
            "failed" -> MarkerKind.FAILED
            "queued" -> if (blocked) MarkerKind.BLOCKED else MarkerKind.QUEUED
            else -> MarkerKind.MUTED
        }
    val status =
        when (job.status) {
            "done" -> if (hasWarnings) "Done with warnings" else "Done"
            "running" -> "Running"
            "failed" -> "Failed"
            "queued" -> if (blocked) "Waiting on another step" else "Queued"
            else -> job.status.replaceFirstChar(Char::uppercase)
        }
    val label = stageLabel(job.kind, job.target, job.turn)
    var evidenceOpen by rememberSaveable(job.id, job.status) { mutableStateOf(job.status == "failed") }
    Column(
        Modifier
            .fillMaxWidth()
            .bottomRule(c.rule)
            .padding(vertical = Space.s3)
            .testTag(TestTags.DETAIL_STEP_PREFIX + job.id),
        verticalArrangement = Arrangement.spacedBy(Space.s2),
    ) {
        Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(Space.s2)) {
            StatusMarker(marker, label = null)
            Text(label, style = Journal.type.uiStrong, color = c.ink, modifier = Modifier.weight(1f))
        }
        if (job.status == "running") {
            LinearProgressIndicator(
                modifier = Modifier.fillMaxWidth().height(3.dp).semantics { stateDescription = "$label running" },
                color = c.stProgress,
                trackColor = c.rule,
            )
        } else {
            LinearProgressIndicator(
                progress = { if (job.status == "done") 1f else 0f },
                modifier = Modifier.fillMaxWidth().height(3.dp).semantics { stateDescription = "$label $status" },
                color = c.forMarker(marker),
                trackColor = c.rule,
                drawStopIndicator = {},
            )
        }
        Text(status, style = Journal.type.uiSmall, color = c.forMarker(marker))
        val metadata =
            listOfNotNull(
                job.finishedAt?.takeIf { job.status == "done" }?.let { "Finished ${formatTime(it)}" },
                job.attempts.takeIf { it > 1 }?.let { "$it attempts" },
            )
        if (metadata.isNotEmpty()) Text(metadata.joinToString(" · "), style = Journal.type.monoSmall, color = c.ink3)
        if (hasWarnings && job.lastError == null) {
            Text(
                "Completed after ${job.attempts} attempts. The server did not retain the earlier error details.",
                style = Journal.type.uiSmall,
                color = c.ink2,
            )
        }
        if (job.lastError != null || blocked) {
            InlineAction(
                if (evidenceOpen) {
                    "Hide details"
                } else if (job.status == "failed") {
                    "Show error"
                } else {
                    "Show details"
                },
                { evidenceOpen = !evidenceOpen },
            )
            if (evidenceOpen) {
                SelectionContainer {
                    Column(
                        Modifier.fillMaxWidth().background(c.fieldReadonly).padding(Space.s3),
                        verticalArrangement = Arrangement.spacedBy(Space.s2),
                    ) {
                        job.lastError?.let {
                            Text(it.take(4000), style = Journal.type.uiSmall, color = c.ink2)
                            if (it.length > 4000) {
                                Text("Error details truncated.", style = Journal.type.uiSmall, color = c.ink3)
                            }
                        }
                        job.blockedBy.forEach { dependency ->
                            Text(dependency.message.take(2000), style = Journal.type.uiSmall, color = c.ink2)
                        }
                        Text("Step ${job.id}", style = Journal.type.monoSmall, color = c.ink3)
                        if (job.status == "failed") {
                            Text(
                                "Correct the reported cause, then retry this step from the journal's processing queue.",
                                style = Journal.type.uiSmall,
                                color = c.ink2,
                            )
                        }
                    }
                }
            }
        }
    }
}

internal fun stageLabel(
    kind: String,
    target: String?,
    turn: Int?,
): String {
    val base =
        when (kind) {
            "transcribe" -> "Transcribe"
            "cleanup" -> "Clean up"
            "summarize" -> "Summarize"
            "extract" -> "Extract"
            "embed" -> "Index for search"
            "review" -> "Review"
            "revise" -> "Revise"
            else -> kind.replaceFirstChar(Char::uppercase)
        }
    if (kind != "review" && kind != "revise") return base
    val targetLabel =
        when (target) {
            "cleanup" -> "cleanup"
            "summarize" -> "summary"
            "extract" -> "extraction"
            null -> null
            else -> target
        }
    val turnNumber = turn?.takeIf { it > 0 }
    return base + (targetLabel?.let { " $it" } ?: "") + (turnNumber?.let { ", turn $it" } ?: "")
}
