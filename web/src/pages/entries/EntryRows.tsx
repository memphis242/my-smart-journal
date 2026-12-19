/**
 * Ruled entry rows shared by the list and the search results, as an ARIA grid
 * with one tab stop: arrow keys, Home and End move between rows; Enter opens;
 * Space selects (Shift+Space a range); C copies.
 *
 * Plain click opens the entry. Selection follows the desktop convention:
 * Ctrl/Cmd-click toggles a row, Shift-click selects a range; the hollow box at
 * the row start toggles too, for touch and for discoverability.
 */

import type { ComponentChildren, JSX } from 'preact';
import { useRef, useState } from 'preact/hooks';
import type { EntrySummary } from '../../api/types';
import { Icon } from '../../components/Icon';
import { StatusMarker, entryMarker } from '../../components/StatusMarker';
import { toAppError, type AppError } from '../../api/errors';
import { copyText } from '../../lib/clipboard';
import { listNotice } from '../../state/notices';
import { weekday } from '../../lib/dates';
import { ENTRY_STATUS_HINTS, ENTRY_STATUS_LABELS, entryPlainText, headline } from '../../lib/format';
import { selectRange, selection, toggleSelected } from '../../state/selection';
import { toast } from '../../state/toasts';
import { density } from '../../state/view';

const month = new Intl.DateTimeFormat('en', { month: 'short', timeZone: 'UTC' });

export interface RowsContext {
  /** Rows in display order, for Shift-click ranges and arrow-key movement. */
  readonly visible: readonly EntrySummary[];
  readonly onOpen: (entry: EntrySummary) => void;
}

/** The row that holds the grid's single tab stop: the last focused one, else the first. */
export function useRovingRow(visible: readonly EntrySummary[]): { readonly activeId: string | null; readonly setActive: (id: string) => void } {
  const [chosen, setChosen] = useState<string | null>(null);
  const activeId = chosen !== null && visible.some((entry) => entry.id === chosen) ? chosen : (visible[0]?.id ?? null);
  return { activeId, setActive: setChosen };
}

/** Copies one entry as plain text; resolves the error to show in place, or null. */
export async function copyEntry(entry: EntrySummary): Promise<AppError | null> {
  try {
    await copyText(entryPlainText(entry));
    toast(`Copied ${entry.entry_date}${entry.title === null ? '' : `  ${entry.title}`}`);
    return null;
  } catch (error) {
    return toAppError(error, 'Copy');
  }
}

function Labels({ entry }: { readonly entry: EntrySummary }): JSX.Element | null {
  const projects = entry.projects;
  const tags = entry.tags;
  if (projects.length === 0 && tags.length === 0) return null;
  const shownProjects = projects.slice(0, 2);
  const hiddenProjects = projects.length - shownProjects.length;
  const allText = [
    projects.length > 0 ? `Projects: ${projects.join(', ')}` : null,
    tags.length > 0 ? `Tags: ${tags.join(', ')}` : null,
    entry.skills.length > 0 ? `Skills: ${entry.skills.join(', ')}` : null,
  ]
    .filter((part) => part !== null)
    .join('\n');
  return (
    <span class="row-labels" title={allText}>
      {shownProjects.map((project) => (
        <span class="chip chip-project" key={project} title={project}>
          <Icon name="projects" size={14} /> {project}
        </span>
      ))}
      {hiddenProjects > 0 && <span class="chip chip-more">+{hiddenProjects}</span>}
      {tags.length > 0 && <span class="row-tags">{tags.map((tag) => `#${tag}`).join('  ')}</span>}
    </span>
  );
}

function focusRow(container: HTMLElement | null, from: HTMLElement, step: 1 | -1 | 'first' | 'last'): void {
  if (container === null) return;
  const rows = [...container.querySelectorAll<HTMLElement>('[data-row-id]')];
  const index = rows.indexOf(from);
  const target = step === 'first' ? rows[0] : step === 'last' ? rows.at(-1) : rows[index + step];
  if (target === undefined) return;
  target.focus({ preventScroll: true });
  // Keep the row visible by moving this list's own scroller only, never the window.
  const scroller = target.closest<HTMLElement>('.list-scroll');
  if (scroller === null) return;
  const head = scroller.querySelector<HTMLElement>('.list-header, .reading-head');
  const top = target.offsetTop - (head?.offsetHeight ?? 0);
  const bottom = target.offsetTop + target.offsetHeight;
  if (top < scroller.scrollTop) scroller.scrollTop = top;
  else if (bottom > scroller.scrollTop + scroller.clientHeight) scroller.scrollTop = bottom - scroller.clientHeight;
}

export interface EntryRowProps {
  readonly entry: EntrySummary;
  readonly context: RowsContext;
  readonly reading?: boolean;
  /** Hide the date when the previous row has the same day. */
  readonly continuesDay?: boolean;
  /** Extra line under the headline: a snippet or passage. */
  readonly hit?: ComponentChildren;
  /** Right-aligned figure such as a relevance score. */
  readonly figure?: string | null;
  readonly figureTitle?: string;
  /** Holds the grid's tab stop. */
  readonly active: boolean;
  readonly onActive: (id: string) => void;
}

export function EntryRow({ entry, context, reading = false, continuesDay = false, hit, figure = null, figureTitle, active, onActive }: EntryRowProps): JSX.Element {
  const ref = useRef<HTMLDivElement>(null);
  const selected = selection.value.has(entry.id);
  const statusLabel = ENTRY_STATUS_LABELS[entry.status];
  const summaryLine = entry.title !== null && entry.title.trim() !== '' ? (entry.summary ?? null) : null;
  const pendingAudio = entry.source === 'audio' && entry.text.trim() === '' && entry.summary === null;
  const main = pendingAudio && entry.title === null ? 'Voice recording, transcript pending' : headline(entry);

  const onClick = (event: MouseEvent): void => {
    if ((event.target as HTMLElement).closest('button') !== null) return;
    if (event.shiftKey) {
      event.preventDefault();
      selectRange(context.visible, entry);
    } else if (event.ctrlKey || event.metaKey) {
      event.preventDefault();
      toggleSelected(entry);
    } else {
      context.onOpen(entry);
    }
  };

  const onKeyDown = (event: KeyboardEvent): void => {
    if (event.target !== ref.current) return;
    switch (event.key) {
      case 'Enter':
        event.preventDefault();
        context.onOpen(entry);
        break;
      case ' ':
        event.preventDefault();
        if (event.shiftKey) selectRange(context.visible, entry);
        else toggleSelected(entry);
        break;
      case 'ArrowDown':
      case 'ArrowUp':
      case 'Home':
      case 'End':
        event.preventDefault();
        if (ref.current !== null) {
          const step = event.key === 'ArrowDown' ? 1 : event.key === 'ArrowUp' ? -1 : event.key === 'Home' ? 'first' : 'last';
          focusRow(ref.current.closest('.list-scroll'), ref.current, step);
        }
        break;
      case 'c':
      case 'C':
        if (event.ctrlKey || event.metaKey || event.altKey) break;
        event.preventDefault();
        void copyEntry(entry).then((error) => {
          listNotice.value = error;
        });
        break;
      default:
        break;
    }
  };

  const showSummary = density.value === 'summaries' || hit !== undefined;

  return (
    <div
      ref={ref}
      class={`entry-row${selected ? ' is-selected' : ''}${showSummary ? ' is-tall' : ''}`}
      role="row"
      tabIndex={active ? 0 : -1}
      aria-selected={selected}
      aria-keyshortcuts="Enter Space C"
      data-row-id={entry.id}
      data-testid="entry-row"
      data-status={entry.status}
      onClick={onClick}
      onKeyDown={onKeyDown}
      onFocus={() => {
        onActive(entry.id);
      }}
    >
      <span class="cell cell-select" role="gridcell">
        <button
          type="button"
          tabIndex={-1}
          class={selected ? 'select-box is-on' : 'select-box'}
          aria-pressed={selected}
          aria-label={selected ? 'Deselect entry' : 'Select entry'}
          title={selected ? 'Deselect (Space)' : 'Select for export or compile (Space; Shift for a range)'}
          data-testid="row-select"
          onClick={(event) => {
            event.stopPropagation();
            if (event.shiftKey) selectRange(context.visible, entry);
            else toggleSelected(entry);
          }}
        >
          <svg viewBox="0 0 14 14" width="14" height="14" aria-hidden="true">
            <rect class="select-frame" x="1.5" y="1.5" width="11" height="11" rx="1.5" />
            {selected && <path class="select-check" d="m4 7.25 2 2 4-4.5" />}
          </svg>
        </button>
      </span>
      <span class="cell cell-status" role="gridcell">
        <StatusMarker kind={entryMarker(entry.status)} label={`${statusLabel}: ${ENTRY_STATUS_HINTS[entry.status]}`} />
        {reading && entry.status !== 'done' && <span class="row-state" aria-hidden="true">{statusLabel}</span>}
      </span>
      <span class={continuesDay ? 'cell cell-date is-continued' : 'cell cell-date'} role="gridcell">
        {reading ? (
          <time class="folio" dateTime={entry.entry_date} title={entry.entry_date}>
            <span>{entry.entry_date.slice(-2)}</span>
            <span>{month.format(new Date(entry.entry_date))} {entry.entry_date.slice(0, 4)}</span>
          </time>
        ) : <span class="date mono">{entry.entry_date}</span>}
        <span class="weekday mono">{weekday(entry.entry_date)}</span>
      </span>
      <span class="cell cell-main" role="gridcell">
        <span class={entry.title === null ? 'row-headline is-untitled' : 'row-headline'}>{main}</span>
        {showSummary && summaryLine !== null && hit === undefined && <span class="row-summary">{summaryLine}</span>}
        {showSummary && summaryLine === null && hit === undefined && entry.title !== null && !pendingAudio && (
          <span class="row-summary">{entry.text.slice(0, 280)}</span>
        )}
        {hit !== undefined && <span class="row-hit">{hit}</span>}
      </span>
      <span class="cell cell-labels" role="gridcell">
        <Labels entry={entry} />
      </span>
      <span class="cell cell-figure mono" role="gridcell" title={figureTitle}>
        {figure}
      </span>
      <span class="cell cell-source" role="gridcell">
        {reading && entry.source !== 'audio' && (
          <span title="Written entry" aria-label="Written entry" role="img"><Icon name="edit" size={20} /></span>
        )}
        {entry.source === 'audio' && (
          <span class="source-audio" title="Recorded as audio" aria-label="Recorded as audio" role="img">
            <Icon name="audio" size={reading ? 20 : 14} />
          </span>
        )}
      </span>
      <span class="cell cell-copy" role="gridcell">
        <button
          type="button"
          tabIndex={-1}
          class="icon-button icon-button-small row-copy"
          title="Copy this entry as plain text (C)"
          aria-label="Copy entry"
          data-testid="row-copy"
          onClick={(event) => {
            event.stopPropagation();
            void copyEntry(entry).then((error) => {
              listNotice.value = error;
            });
          }}
        >
          <Icon name="copy" size={16} />
        </button>
      </span>
    </div>
  );
}
