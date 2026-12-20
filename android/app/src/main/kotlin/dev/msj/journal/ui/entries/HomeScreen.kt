package dev.msj.journal.ui.entries

import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.BoxWithConstraints
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ExperimentalLayoutApi
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.WindowInsets
import androidx.compose.foundation.layout.WindowInsetsSides
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.navigationBars
import androidx.compose.foundation.layout.only
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.safeDrawing
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.statusBars
import androidx.compose.foundation.layout.windowInsetsPadding
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.lazy.rememberLazyListState
import androidx.compose.foundation.selection.selectable
import androidx.compose.foundation.selection.selectableGroup
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.material3.DropdownMenu
import androidx.compose.material3.DropdownMenuItem
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.Icon
import androidx.compose.material3.SnackbarHost
import androidx.compose.material3.SnackbarHostState
import androidx.compose.material3.Text
import androidx.compose.material3.pulltorefresh.PullToRefreshBox
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.rememberUpdatedState
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.runtime.snapshotFlow
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.vector.ImageVector
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.compose.LocalLifecycleOwner
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import androidx.lifecycle.repeatOnLifecycle
import dev.msj.journal.core.dates.RangeKey
import dev.msj.journal.ui.UserError
import dev.msj.journal.ui.components.Band
import dev.msj.journal.ui.components.ErrorNotice
import dev.msj.journal.ui.components.IconAction
import dev.msj.journal.ui.components.InlineAction
import dev.msj.journal.ui.components.JournalIcons
import dev.msj.journal.ui.components.MarkerKind
import dev.msj.journal.ui.components.NoticeTone
import dev.msj.journal.ui.components.Rule
import dev.msj.journal.ui.components.StatusMarker
import dev.msj.journal.ui.components.TestTags
import dev.msj.journal.ui.components.count
import dev.msj.journal.ui.theme.Journal
import dev.msj.journal.ui.theme.JournalShapes
import dev.msj.journal.ui.theme.Space

/** Errors that mean the saved token no longer works; the notice offers to sign in again. */
val SIGN_IN_AGAIN_CODES: Set<String> = setOf("UNAUTHORIZED", "TOKEN_REISSUE_REQUIRED", "BAD_TOKEN")

@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun HomeScreen(
    viewModel: HomeViewModel,
    host: String,
    localNetworkBlocked: Boolean,
    onAllowLocalNetwork: () -> Unit,
    onOpenEntry: (String, NavContext) -> Unit,
    onSearch: () -> Unit,
    onWrite: () -> Unit,
    onRecord: () -> Unit,
    onOutbox: () -> Unit,
    onSettings: () -> Unit,
    onSignInAgain: () -> Unit,
    themeSwitch: @Composable () -> Unit,
    snackbar: SnackbarHostState,
    modifier: Modifier = Modifier,
) {
    val list by viewModel.list.collectAsStateWithLifecycle()
    val queue by viewModel.queue.collectAsStateWithLifecycle()
    val unsent by viewModel.unsent.collectAsStateWithLifecycle()
    val lifecycle = LocalLifecycleOwner.current.lifecycle
    LaunchedEffect(lifecycle) {
        lifecycle.repeatOnLifecycle(Lifecycle.State.STARTED) {
            viewModel.onVisible()
            viewModel.pollQueue()
        }
    }
    LaunchedEffect(viewModel) { viewModel.messages.collect { snackbar.showSnackbar(it) } }
    var queueOpen by rememberSaveable { mutableStateOf(false) }
    var menuOpen by rememberSaveable { mutableStateOf(false) }
    var filterOpen by rememberSaveable { mutableStateOf(false) }
    val facets by viewModel.facets.collectAsStateWithLifecycle()

    BoxWithConstraints(
        modifier
            .fillMaxSize()
            .windowInsetsPadding(WindowInsets.safeDrawing.only(WindowInsetsSides.Horizontal))
            .testTag(TestTags.HOME_SCREEN),
    ) {
        val compact = maxHeight < 540.dp || maxHeight < 400.dp * LocalDensity.current.fontScale
        Column(Modifier.fillMaxSize()) {
            Box(Modifier.fillMaxWidth()) {
                if (!compact) JournalLandscape(Modifier.matchParentSize())
                Row(
                    Modifier
                        .fillMaxWidth()
                        .windowInsetsPadding(WindowInsets.statusBars)
                        .padding(start = Space.gutter, end = Space.s1, bottom = if (compact) 0.dp else 56.dp)
                        .heightIn(min = 56.dp),
                    verticalAlignment = Alignment.CenterVertically,
                ) {
                    Icon(JournalIcons.Feather, null, Modifier.size(28.dp), tint = Journal.colors.ink)
                    Text(
                        "Journal",
                        Modifier.weight(1f).padding(start = Space.s2),
                        style = Journal.type.wordmark,
                        color = Journal.colors.ink,
                        maxLines = 1,
                        overflow = TextOverflow.Ellipsis,
                    )
                    IconAction(
                        JournalIcons.Search,
                        "Search entries",
                        onSearch,
                        modifier = Modifier.testTag(TestTags.SEARCH_OPEN),
                    )
                    Box {
                        IconAction(
                            JournalIcons.More,
                            "More",
                            { menuOpen = true },
                            modifier = Modifier.testTag(TestTags.MENU),
                        )
                        DropdownMenu(expanded = menuOpen, onDismissRequest = { menuOpen = false }) {
                            DropdownMenuItem(
                                text = { Text("Unsent uploads", style = Journal.type.ui) },
                                leadingIcon = { Icon(JournalIcons.Outbox, contentDescription = null) },
                                onClick = {
                                    menuOpen = false
                                    onOutbox()
                                },
                                modifier = Modifier.testTag(TestTags.MENU_OUTBOX),
                            )
                            DropdownMenuItem(
                                text = {
                                    Column {
                                        Text("Settings and sign-out", style = Journal.type.ui)
                                        Text(host, style = Journal.type.monoSmall, color = Journal.colors.ink3)
                                    }
                                },
                                leadingIcon = { Icon(JournalIcons.Settings, contentDescription = null) },
                                onClick = {
                                    menuOpen = false
                                    onSettings()
                                },
                                modifier = Modifier.testTag(TestTags.MENU_SETTINGS),
                            )
                        }
                    }
                    themeSwitch()
                }
            }
            val stale = viewModel.isWorkerStale(queue)
            val browsingControls: @Composable () -> Unit = {
                Row(
                    Modifier.fillMaxWidth().padding(start = Space.gutter, end = Space.s2, top = Space.s2),
                    verticalAlignment = Alignment.CenterVertically,
                ) {
                    RangeTabs(list.range, viewModel::selectRange, Modifier.weight(1f))
                    FilterAction(
                        selected = list.selection.size,
                        onOpen = {
                            filterOpen = true
                            viewModel.loadFacets()
                        },
                    )
                }
                EntriesHeading(list, queue, stale) { queueOpen = true }
            }
            if (!compact) browsingControls()
            if (queueOpen) {
                QueueSheet(
                    queue,
                    stale,
                    onRunNow = viewModel::runNow,
                    onRetryJob = viewModel::retryJob,
                    onDismissRunError = viewModel::dismissRunError,
                    onDismissRetryError = viewModel::dismissRetryError,
                    onDismiss = { queueOpen = false },
                    onSignInAgain = {
                        queueOpen = false
                        onSignInAgain()
                    },
                    onOpenEntry = { id ->
                        queueOpen = false
                        onOpenEntry(id, NavContext.single(id))
                    },
                )
            }
            PullToRefreshBox(
                isRefreshing = list.loading && list.loaded,
                onRefresh = viewModel::refresh,
                modifier = Modifier.weight(1f).fillMaxWidth(),
            ) {
                EntryList(list, viewModel::loadMore, onOpenEntry, onSignInAgain, onRetry = viewModel::refresh) {
                    Column {
                        if (compact) browsingControls()
                        if (list.selection.size > 0) {
                            Row(
                                Modifier
                                    .fillMaxWidth()
                                    .padding(horizontal = Space.gutter)
                                    .testTag(TestTags.FILTER_ACTIVE),
                                verticalAlignment = Alignment.CenterVertically,
                            ) {
                                Text(
                                    (list.selection.tags + list.selection.projects + list.selection.skills)
                                        .sorted()
                                        .joinToString(
                                            ", ",
                                        ),
                                    style = Journal.type.monoSmall,
                                    color = Journal.colors.accent,
                                    maxLines = 1,
                                    overflow = TextOverflow.Ellipsis,
                                    modifier = Modifier.weight(1f),
                                )
                                InlineAction(
                                    "Clear filters",
                                    onClick = viewModel::clearFacets,
                                    modifier = Modifier.testTag(TestTags.FILTER_CLEAR),
                                )
                            }
                        }
                        if (unsent.total > 0) UnsentBand(unsent, onOutbox)
                        if (localNetworkBlocked) {
                            ErrorNotice(
                                error =
                                    UserError(
                                        code = "LOCAL_NETWORK_PERMISSION",
                                        message =
                                            "Android blocks access to the local journal server.",
                                        hint = "Allow local network access to connect.",
                                        details = emptyList(),
                                    ),
                                tone = NoticeTone.WARNING,
                                modifier =
                                    Modifier
                                        .padding(
                                            horizontal = Space.gutter,
                                            vertical = Space.s2,
                                        ).testTag(TestTags.LOCAL_NETWORK_NOTICE),
                            ) { InlineAction("Allow", onClick = onAllowLocalNetwork) }
                        }
                    }
                }
            }
            CaptureBar(onWrite = onWrite, onRecord = onRecord, compact = compact)
        }
        if (filterOpen) {
            FilterSheet(
                facets = facets,
                selection = list.selection,
                onToggle = viewModel::toggleFacet,
                onClear = viewModel::clearFacets,
                onDismiss = { filterOpen = false },
            )
        }
        SnackbarHost(
            snackbar,
            modifier =
                Modifier
                    .align(Alignment.BottomCenter)
                    .windowInsetsPadding(WindowInsets.navigationBars)
                    .padding(bottom = 112.dp)
                    .testTag(TestTags.SNACKBAR),
        )
    }
}

fun rangeLabel(range: RangeKey): String =
    when (range) {
        RangeKey.TODAY -> "Today"
        RangeKey.WEEK -> "Week"
        RangeKey.MONTH -> "Month"
        RangeKey.ALL -> "All"
    }

@Composable
private fun EntryList(
    list: ListState,
    onLoadMore: () -> Unit,
    onOpenEntry: (String, NavContext) -> Unit,
    onSignInAgain: () -> Unit,
    onRetry: () -> Unit,
    header: @Composable () -> Unit,
) {
    val c = Journal.colors
    val state = rememberLazyListState()
    val latestLoadMore by rememberUpdatedState(onLoadMore)
    LaunchedEffect(state, list.entries.size) {
        snapshotFlow {
            state.layoutInfo.visibleItemsInfo
                .lastOrNull()
                ?.index ?: 0
        }.collect { last ->
            if (last >= list.entries.size - LOAD_AHEAD) latestLoadMore()
        }
    }
    // A new newest entry is inserted above the row the list keeps anchored; when the reader was at
    // the top, follow it so the new entry is in view instead of just above the screen.
    val newestId = list.entries.firstOrNull()?.id
    LaunchedEffect(newestId) {
        if (newestId != null && state.firstVisibleItemIndex <= 1) state.animateScrollToItem(0)
    }
    LazyColumn(Modifier.fillMaxSize().testTag(TestTags.ENTRY_LIST), state = state) {
        item(key = "list-controls") { header() }
        list.error?.let { error ->
            item(key = "error") {
                ErrorNotice(error, modifier = Modifier.padding(Space.gutter).testTag(TestTags.ENTRIES_ERROR)) {
                    if (error.code in SIGN_IN_AGAIN_CODES) {
                        InlineAction(
                            "Sign in again",
                            onClick = onSignInAgain,
                            modifier = Modifier.testTag(TestTags.SIGN_IN_AGAIN),
                        )
                    } else {
                        InlineAction("Try again", onClick = onRetry)
                    }
                }
            }
        }
        if (list.loaded && list.entries.isEmpty() && list.error == null) {
            item(key = "empty") {
                Text(
                    "No entries in this range yet. What you write or record appears here once the server has it.",
                    style = Journal.type.ui,
                    color = c.ink3,
                    modifier = Modifier.padding(Space.gutter).testTag(TestTags.ENTRIES_EMPTY),
                )
            }
        }
        items(list.entries, key = { it.id }) { entry ->
            EntryRow(
                entry = entry,
                onOpen = { onOpenEntry(entry.id, NavContext.fromList(list.entries, list.filters, list.complete)) },
                modifier = Modifier.animateItem(),
            )
        }
        if (list.entries.isNotEmpty() && !list.complete) {
            item(key = "footer") {
                Text(
                    "${list.entries.size} of ${list.total} loaded",
                    style = Journal.type.monoSmall,
                    color = c.ink3,
                    modifier = Modifier.fillMaxWidth().padding(Space.gutter),
                )
            }
        }
    }
}

@Composable
private fun UnsentBand(
    unsent: UnsentSummary,
    onOpen: () -> Unit,
) {
    val c = Journal.colors
    Band(
        Modifier
            .clickable(onClickLabel = "Open unsent uploads", onClick = onOpen)
            .testTag(TestTags.UNSENT_STRIP)
            .semantics { count = unsent.total },
    ) {
        StatusMarker(if (unsent.rejected > 0) MarkerKind.FAILED else MarkerKind.BLOCKED, label = null)
        Text(
            buildString {
                append(unsent.total)
                    .append(
                        if (unsent.total ==
                            1
                        ) {
                            " entry"
                        } else {
                            " entries"
                        },
                    ).append(" waiting to upload")
                if (unsent.rejected > 0) append(", ").append(unsent.rejected).append(" rejected")
            },
            style = Journal.type.uiSmall,
            color = if (unsent.rejected > 0) c.stFailed else c.ink2,
            modifier = Modifier.weight(1f).padding(start = Space.s2),
        )
        Icon(JournalIcons.ChevronRight, contentDescription = null, tint = c.ink3)
    }
}

@OptIn(ExperimentalLayoutApi::class)
@Composable
private fun RangeTabs(
    range: RangeKey,
    onSelect: (RangeKey) -> Unit,
    modifier: Modifier = Modifier,
) {
    val c = Journal.colors
    val padding = if (LocalDensity.current.fontScale > 1.15f) Space.s2 else Space.s3
    FlowRow(
        modifier.selectableGroup(),
        horizontalArrangement = Arrangement.spacedBy(Space.s1),
    ) {
        RangeKey.entries.forEach { option ->
            val active = option == range
            Box(
                Modifier
                    .heightIn(min = Space.control)
                    .clip(JournalShapes.control)
                    .selectable(active, role = Role.Tab, onClick = { onSelect(option) })
                    .testTag(TestTags.RANGE_PREFIX + option.name),
                contentAlignment = Alignment.Center,
            ) {
                Text(
                    rangeLabel(option),
                    style = Journal.type.uiStrong,
                    color = if (active) c.accentInk else c.ink2,
                    modifier =
                        Modifier
                            .clip(JournalShapes.control)
                            .then(if (active) Modifier.background(c.accent) else Modifier)
                            .padding(horizontal = padding, vertical = Space.s2),
                )
            }
        }
    }
}

@Composable
private fun CaptureBar(
    onWrite: () -> Unit,
    onRecord: () -> Unit,
    compact: Boolean,
) {
    Row(
        Modifier
            .fillMaxWidth()
            .windowInsetsPadding(WindowInsets.navigationBars)
            .padding(horizontal = Space.s6, vertical = if (compact) Space.s1 else Space.s3),
        horizontalArrangement = Arrangement.spacedBy(Space.s4),
        verticalAlignment = Alignment.CenterVertically,
    ) {
        Rule(Modifier.weight(1f))
        CaptureAction("Write", JournalIcons.Edit, TestTags.CAPTURE_WRITE, onWrite, compact, primary = false)
        CaptureAction("Record", JournalIcons.Mic, TestTags.CAPTURE_RECORD, onRecord, compact, primary = true)
        Rule(Modifier.weight(1f))
    }
}

@Composable
private fun CaptureAction(
    label: String,
    icon: ImageVector,
    tag: String,
    onClick: () -> Unit,
    compact: Boolean,
    primary: Boolean,
) {
    val c = Journal.colors
    Column(
        Modifier.clip(JournalShapes.control).clickable(role = Role.Button, onClick = onClick).testTag(tag),
        horizontalAlignment = Alignment.CenterHorizontally,
        verticalArrangement = Arrangement.spacedBy(Space.s1),
    ) {
        Box(
            Modifier
                .size(if (compact) 48.dp else 64.dp)
                .background(if (primary) c.accent else c.surface, CircleShape)
                .border(1.5.dp, c.accent, CircleShape),
            contentAlignment = Alignment.Center,
        ) {
            Icon(
                icon,
                if (compact) label else null,
                Modifier.size(32.dp),
                tint = if (primary) c.accentInk else c.accent,
            )
        }
        if (!compact) Text(label, style = Journal.type.uiStrong, color = c.ink)
    }
}

private const val LOAD_AHEAD = 10
