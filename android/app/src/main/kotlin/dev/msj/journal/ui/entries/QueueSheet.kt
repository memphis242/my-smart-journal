package dev.msj.journal.ui.entries

import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ExperimentalLayoutApi
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.lazy.rememberLazyListState
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.Icon
import androidx.compose.material3.ModalBottomSheet
import androidx.compose.material3.Text
import androidx.compose.material3.rememberModalBottomSheetState
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import dev.msj.journal.core.api.Hints
import dev.msj.journal.core.api.QueueItem
import dev.msj.journal.core.queue.QueueLogic
import dev.msj.journal.ui.UserError
import dev.msj.journal.ui.components.ErrorNotice
import dev.msj.journal.ui.components.IconAction
import dev.msj.journal.ui.components.InlineAction
import dev.msj.journal.ui.components.JournalIcons
import dev.msj.journal.ui.components.MarkerKind
import dev.msj.journal.ui.components.NoticeTone
import dev.msj.journal.ui.components.PrimaryButton
import dev.msj.journal.ui.components.SecondaryButton
import dev.msj.journal.ui.components.StatusMarker
import dev.msj.journal.ui.components.TestTags
import dev.msj.journal.ui.components.bottomRule
import dev.msj.journal.ui.components.count
import dev.msj.journal.ui.components.forMarker
import dev.msj.journal.ui.components.topRule
import dev.msj.journal.ui.format.formatDateTime
import dev.msj.journal.ui.theme.Journal
import dev.msj.journal.ui.theme.JournalShapes
import dev.msj.journal.ui.theme.Space

@Composable
private fun QueueCount(
    name: String,
    value: Int,
    marker: MarkerKind,
) {
    val c = Journal.colors
    Row(
        Modifier
            .testTag(TestTags.QUEUE_COUNT_PREFIX + name)
            .semantics(mergeDescendants = true) { count = value },
        verticalAlignment = Alignment.CenterVertically,
        horizontalArrangement = Arrangement.spacedBy(Space.s1),
    ) {
        StatusMarker(if (value == 0) MarkerKind.MUTED else marker, label = null, size = 10.dp)
        Text("$value", style = Journal.type.mono, color = c.ink)
        Text(name, style = Journal.type.uiSmall, color = c.ink3)
    }
}

@Composable
private fun QueueNotices(
    queue: QueueState,
    onDismiss: () -> Unit,
    onSignInAgain: () -> Unit,
) {
    Column(Modifier.fillMaxWidth()) {
        val padded = Modifier.padding(horizontal = Space.gutter, vertical = Space.s2)
        val runError = queue.runError
        when {
            runError != null -> {
                ErrorNotice(runError, modifier = padded.testTag(TestTags.QUEUE_ERROR)) {
                    if (runError.code in SIGN_IN_AGAIN_CODES) InlineAction("Sign in again", onClick = onSignInAgain)
                    InlineAction("Dismiss", onClick = onDismiss)
                }
            }

            queue.requestedWithStaleWorker -> {
                ErrorNotice(
                    UserError(
                        code = "WORKER_NOT_RUNNING",
                        message = "The batch is requested, but no worker is running to pick it up.",
                        hint = Hints.forCode("WORKER_NOT_RUNNING", null),
                        details = emptyList(),
                    ),
                    tone = NoticeTone.WARNING,
                    modifier = padded.testTag(TestTags.QUEUE_ERROR),
                ) { InlineAction("Dismiss", onClick = onDismiss) }
            }
        }
        val lastBatch = queue.snapshot?.let(QueueLogic::lastBatchError)
        if (lastBatch != null && runError == null) {
            ErrorNotice(
                UserError.of(lastBatch),
                tone = NoticeTone.WARNING,
                modifier = padded.testTag(TestTags.QUEUE_LAST_BATCH_ERROR),
            )
        }
    }
}

@OptIn(ExperimentalLayoutApi::class)
@Composable
internal fun EntriesHeading(
    list: ListState,
    queue: QueueState,
    stale: Boolean,
    onOpen: () -> Unit,
) {
    val c = Journal.colors
    val snapshot = queue.snapshot
    val counts = snapshot?.counts
    // Blocked steps are a subset of queued steps in the API.
    val waiting = counts?.let { it.queued + it.running } ?: 0
    val (marker, label) =
        when {
            queue.error != null -> MarkerKind.FAILED to "Queue unavailable"
            counts == null -> MarkerKind.MUTED to "Checking queue"
            counts.failed > 0 -> MarkerKind.FAILED to "${counts.failed} failed"
            snapshot.batch.running && waiting == 0 -> MarkerKind.PROGRESS to "Batch running"
            snapshot.batch.running || counts.running > 0 -> MarkerKind.PROGRESS to "$waiting remaining"
            snapshot.batch.lastError != null -> MarkerKind.FAILED to "Batch failed"
            stale -> MarkerKind.ATTENTION to "Worker stopped"
            snapshot.batch.requestPending -> MarkerKind.PROGRESS to "Batch requested"
            waiting > 0 -> MarkerKind.QUEUED to "$waiting queued"
            else -> MarkerKind.DONE to "Queue empty"
        }
    FlowRow(
        Modifier.fillMaxWidth().bottomRule(c.rule).padding(horizontal = Space.gutter, vertical = Space.s2),
        horizontalArrangement = Arrangement.SpaceBetween,
        verticalArrangement = Arrangement.spacedBy(Space.s1),
    ) {
        Row(
            Modifier.heightIn(min = Space.control).padding(end = Space.s2),
            verticalAlignment = Alignment.CenterVertically,
            horizontalArrangement = Arrangement.spacedBy(Space.s2),
        ) {
            Text("Entries", style = Journal.type.barTitle, color = c.ink)
            if (list.loaded) Text(list.total.toString(), style = Journal.type.mono, color = c.ink3)
        }
        Box(
            Modifier
                .heightIn(min = Space.control)
                .clip(JournalShapes.control)
                .clickable(role = Role.Button, onClickLabel = "Open processing queue", onClick = onOpen)
                .testTag(TestTags.QUEUE_STRIP),
            contentAlignment = Alignment.Center,
        ) {
            Row(
                Modifier
                    .border(Space.hairline, c.ruleStrong, CircleShape)
                    .padding(horizontal = Space.s3, vertical = Space.s2),
                verticalAlignment = Alignment.CenterVertically,
                horizontalArrangement = Arrangement.spacedBy(Space.s2),
            ) {
                StatusMarker(marker, null)
                Text(
                    label,
                    style = Journal.type.uiSmall,
                    color = c.forMarker(marker),
                    maxLines = 1,
                    overflow = TextOverflow.Ellipsis,
                )
                Icon(JournalIcons.ChevronDown, null, Modifier.size(16.dp), tint = c.ink2)
            }
        }
    }
}

@OptIn(ExperimentalMaterial3Api::class, ExperimentalLayoutApi::class)
@Composable
internal fun QueueSheet(
    queue: QueueState,
    stale: Boolean,
    onRunNow: () -> Unit,
    onRetryJob: (String) -> Unit,
    onDismissRunError: () -> Unit,
    onDismissRetryError: () -> Unit,
    onDismiss: () -> Unit,
    onSignInAgain: () -> Unit,
    onOpenEntry: (String) -> Unit,
) {
    val c = Journal.colors
    val snapshot = queue.snapshot
    val listState = rememberLazyListState()
    LaunchedEffect(queue.retryError, queue.runError, queue.requestedWithStaleWorker) {
        if (queue.retryError != null || queue.runError != null || queue.requestedWithStaleWorker) {
            listState.scrollToItem(0)
        }
    }
    ModalBottomSheet(
        onDismissRequest = onDismiss,
        sheetState = rememberModalBottomSheetState(skipPartiallyExpanded = true),
        containerColor = c.surfaceRaised,
        shape = JournalShapes.sheet,
    ) {
        Column(Modifier.fillMaxWidth().padding(horizontal = Space.gutter)) {
            Row(verticalAlignment = Alignment.CenterVertically) {
                Text("Processing queue", Modifier.weight(1f), style = Journal.type.barTitle, color = c.ink)
                IconAction(JournalIcons.Close, "Close queue", onDismiss)
            }
            LazyColumn(
                Modifier.fillMaxWidth().weight(1f, fill = false),
                state = listState,
                verticalArrangement = Arrangement.spacedBy(Space.s3),
            ) {
                item {
                    queue.error?.let { error ->
                        ErrorNotice(error) {
                            if (error.code in SIGN_IN_AGAIN_CODES) InlineAction("Sign in again", onSignInAgain)
                        }
                    }
                    if (snapshot != null) {
                        val counts = snapshot.counts
                        FlowRow(
                            Modifier.fillMaxWidth().padding(vertical = Space.s3),
                            horizontalArrangement = Arrangement.spacedBy(Space.s4),
                            verticalArrangement = Arrangement.spacedBy(Space.s2),
                        ) {
                            QueueCount("queued", counts.queued - counts.blocked, MarkerKind.QUEUED)
                            QueueCount("running", counts.running, MarkerKind.PROGRESS)
                            QueueCount("failed", counts.failed, MarkerKind.FAILED)
                            if (counts.blocked > 0) QueueCount("blocked", counts.blocked, MarkerKind.BLOCKED)
                        }
                        if (stale) {
                            Column(
                                Modifier
                                    .fillMaxWidth()
                                    .background(c.stAttentionTint, JournalShapes.control)
                                    .testTag(TestTags.QUEUE_STALE)
                                    .padding(Space.s3),
                                verticalArrangement = Arrangement.spacedBy(Space.s1),
                            ) {
                                Text("Worker stopped", style = Journal.type.uiStrong, color = c.stAttention)
                                Text(
                                    "Queued steps will wait until you start msj worker on the server.",
                                    style = Journal.type.ui,
                                    color = c.ink,
                                )
                            }
                        } else {
                            snapshot.worker.nextBatchAt?.let {
                                Text(
                                    "Next batch  ${formatDateTime(it)}",
                                    style = Journal.type.monoSmall,
                                    color = c.ink2,
                                )
                            }
                        }
                        if (snapshot.batch.requestPending) {
                            Text("Batch requested", style = Journal.type.ui, color = c.ink2)
                        }
                    } else if (queue.error == null) {
                        Text("Checking queue", style = Journal.type.ui, color = c.ink2)
                    }
                    QueueNotices(queue, onDismissRunError, onSignInAgain)
                    queue.retryError?.let {
                        ErrorNotice(it) {
                            if (it.code in SIGN_IN_AGAIN_CODES) InlineAction("Sign in again", onSignInAgain)
                            InlineAction("Dismiss", onDismissRetryError)
                        }
                    }
                }
                val groups = snapshot?.items.orEmpty().groupBy { it.entryId }
                groups.forEach { (id, jobs) ->
                    item {
                        val first = jobs.first()
                        val open =
                            if (id == null) {
                                Modifier
                            } else {
                                Modifier.clickable(onClickLabel = "Open entry") { onOpenEntry(id) }
                            }
                        Row(
                            Modifier
                                .fillMaxWidth()
                                .topRule(c.rule)
                                .heightIn(min = Space.control)
                                .then(open),
                            verticalAlignment = Alignment.CenterVertically,
                        ) {
                            Text(
                                first.entryTitle?.takeIf { it.isNotBlank() } ?: first.entryDate ?: "Other jobs",
                                Modifier.weight(1f),
                                style = Journal.type.rowText,
                                color = c.ink,
                                maxLines = 2,
                                overflow = TextOverflow.Ellipsis,
                            )
                            if (id != null) Icon(JournalIcons.ChevronRight, null, tint = c.ink3)
                        }
                    }
                    items(jobs, key = { it.jobId }) { job ->
                        QueueJob(job, queue.retryingJobId, queue.error == null, onRetryJob)
                    }
                }
                if (snapshot != null && snapshot.items.size >= 200) {
                    item { Text("Showing the oldest 200 jobs.", style = Journal.type.uiSmall, color = c.ink2) }
                }
            }
            PrimaryButton(
                text = if (queue.runPending) "Requesting" else "Run now",
                onClick = onRunNow,
                enabled = !queue.runPending && snapshot != null && queue.error == null,
                modifier = Modifier.fillMaxWidth().padding(vertical = Space.s4).testTag(TestTags.QUEUE_RUN_NOW),
            )
        }
    }
}

@Composable
private fun QueueJob(
    job: QueueItem,
    retryingId: String?,
    online: Boolean,
    onRetry: (String) -> Unit,
) {
    val c = Journal.colors
    val marker =
        when {
            job.status == "failed" -> MarkerKind.FAILED
            job.status == "running" -> MarkerKind.PROGRESS
            job.blockedBy.isNotEmpty() -> MarkerKind.BLOCKED
            else -> MarkerKind.QUEUED
        }
    Column(verticalArrangement = Arrangement.spacedBy(Space.s1)) {
        Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(Space.s2)) {
            StatusMarker(marker, null)
            Text(
                stageLabel(job.kind, job.target, job.turn),
                Modifier.weight(1f),
                style = Journal.type.ui,
                color = c.ink,
            )
            Text(
                if (marker == MarkerKind.BLOCKED) "Blocked" else job.status.replaceFirstChar(Char::uppercase),
                style = Journal.type.uiSmall,
                color = c.forMarker(marker),
            )
        }
        job.blockedBy.forEach { Text(it.message, style = Journal.type.uiSmall, color = c.ink2) }
        job.lastError?.let { Text(it, style = Journal.type.uiSmall, color = c.stFailed) }
        job.notBefore?.takeIf { job.status == "queued" && job.lastError != null }?.let {
            Text("Retry after ${formatDateTime(it)}", style = Journal.type.monoSmall, color = c.ink2)
        }
        if (job.status == "failed") {
            SecondaryButton(
                if (retryingId == job.jobId) "Retrying" else "Retry step",
                { onRetry(job.jobId) },
                icon = JournalIcons.Retry,
                enabled = online && retryingId == null,
            )
        }
    }
}
