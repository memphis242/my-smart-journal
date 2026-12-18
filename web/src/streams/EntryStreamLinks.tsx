/** Journal evidence linked to objectives, with an optional progress note for each stream. */
import type { JSX } from 'preact';
import { useEffect, useRef, useState } from 'preact/hooks';
import { AppError, toAppError } from '../api/errors';
import { Dialog, DialogHeader } from '../components/Dialog';
import { ErrorNotice } from '../components/ErrorNotice';
import { closeEntry } from '../state/entry-modal';
import { loadStreams, openStream, saveStream, streams } from './model';
import './entry-links.css';

interface LinkDialogProps {
  readonly entryId: string;
  readonly onClose: () => void;
  readonly savedEntry?: boolean;
}

export function EntryStreamLinkDialog({ entryId, onClose, savedEntry = false }: LinkDialogProps): JSX.Element {
  const [selected, setSelected] = useState('');
  const [note, setNote] = useState('');
  const [pending, setPending] = useState(false);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<AppError | null>(null);
  const [message, setMessage] = useState('');
  const alive = useRef(true);
  const linked = streams.value.filter((stream) => stream.links.some((link) => link.entry_id === entryId));

  useEffect(() => {
    alive.current = true;
    void loadStreams()
      .catch((caught: unknown) => {
        if (alive.current) setError(toAppError(caught, 'Load streams to link this entry'));
      })
      .finally(() => {
        if (alive.current) setLoading(false);
      });
    return () => {
      alive.current = false;
    };
  }, []);

  const save = async (streamId: string, remove: boolean): Promise<void> => {
    const stream = streams.value.find((candidate) => candidate.id === streamId);
    if (pending || loading) return;
    if (stream === undefined) {
      setError(
        new AppError({
          code: 'STREAM_NOT_AVAILABLE',
          message: 'This stream is no longer available.',
          hint: 'Reload streams and choose a stream before saving the link.',
        }),
      );
      return;
    }
    setPending(true);
    setError(null);
    setMessage('');
    try {
      const others = stream.links.filter((link) => link.entry_id !== entryId);
      await saveStream({
        ...stream,
        links: remove ? others : [...others, { entry_id: entryId, note: note.trim() }],
      });
      if (!alive.current) return;
      setSelected('');
      setNote('');
      setMessage(remove ? `Unlinked from ${stream.title}.` : `Linked to ${stream.title}.`);
    } catch (caught) {
      if (alive.current)
        setError(toAppError(caught, remove ? 'Unlink entry from stream' : 'Link entry to stream'));
    } finally {
      if (alive.current) setPending(false);
    }
  };

  const close = (): void => {
    if (!pending) onClose();
  };
  return (
    <Dialog
      label="Link entry to streams"
      onClose={() => undefined}
      testId="entry-stream-dialog"
      onKeyDown={(event) => {
        event.stopPropagation();
      }}
    >
      <form
        class="dialog-panel"
        onPointerDown={(event) => {
          event.stopPropagation();
        }}
        onPointerUp={(event) => {
          event.stopPropagation();
        }}
        onSubmit={(event) => {
          event.preventDefault();
          if (selected !== '') void save(selected, false);
        }}
      >
        <DialogHeader title="Link entry to streams" onClose={close} />
        <div class="dialog-body entry-link-body">
          {savedEntry && <p class="muted">Your journal entry is saved. Add it to the streams it advances.</p>}
          {loading ? (
            <p role="status">Loading streams</p>
          ) : streams.value.length === 0 ? (
            <p>Create a stream from the Streams page, then link this entry here.</p>
          ) : (
            <>
              <label class="field">
                <span class="field-label">Stream</span>
                <select
                  class="input"
                  value={selected}
                  disabled={pending}
                  required
                  data-testid="entry-stream-select"
                  onChange={(event) => {
                    const id = event.currentTarget.value;
                    setSelected(id);
                    setNote(
                      streams.value
                        .find((stream) => stream.id === id)
                        ?.links.find((link) => link.entry_id === entryId)?.note ?? '',
                    );
                  }}
                >
                  <option value="">Choose a stream</option>
                  {streams.value.map((stream) => (
                    <option key={stream.id} value={stream.id}>
                      {stream.title}
                      {stream.complete ? ' (complete)' : ''}
                    </option>
                  ))}
                </select>
              </label>
              <label class="field">
                <span class="field-label">Progress note (optional)</span>
                <textarea
                  class="textarea"
                  rows={3}
                  maxLength={10000}
                  value={note}
                  disabled={pending}
                  data-testid="entry-stream-note"
                  onInput={(event) => {
                    setNote(event.currentTarget.value);
                  }}
                />
                <span class="field-hint">Describe what this entry changes or answers for this objective.</span>
              </label>
            </>
          )}
          {linked.length > 0 && (
            <ul class="entry-linked-list" aria-label="Linked streams">
              {linked.map((stream) => (
                <li key={stream.id}>
                  <span>
                    <strong>{stream.title}</strong>
                    {stream.links.find((link) => link.entry_id === entryId)?.note && (
                      <p>{stream.links.find((link) => link.entry_id === entryId)?.note}</p>
                    )}
                  </span>
                  <button
                    type="button"
                    class="button button-small"
                    disabled={pending || loading}
                    onClick={() => void save(stream.id, true)}
                  >
                    Unlink
                  </button>
                </li>
              ))}
            </ul>
          )}
          {message !== '' && <p role="status">{message}</p>}
          {error !== null && (
            <ErrorNotice
              error={error}
              onRetry={() => {
                setLoading(true);
                void loadStreams()
                  .then(() => {
                    if (alive.current) setError(null);
                  })
                  .catch((caught: unknown) => {
                    if (alive.current) setError(toAppError(caught, 'Reload streams before saving this link'));
                  })
                  .finally(() => {
                    if (alive.current) setLoading(false);
                  });
              }}
            />
          )}
        </div>
        <footer class="dialog-foot">
          <button type="button" class="button" disabled={pending} onClick={close}>
            Done
          </button>
          {streams.value.length > 0 && (
            <button type="submit" class="button button-primary" disabled={loading || pending || selected === ''}>
              {pending ? 'Saving' : 'Save link'}
            </button>
          )}
        </footer>
      </form>
    </Dialog>
  );
}

export function EntryStreamLinks({ entryId }: { readonly entryId: string }): JSX.Element {
  const [editing, setEditing] = useState(false);
  const linked = streams.value.filter((stream) => stream.links.some((link) => link.entry_id === entryId));
  return (
    <section class="entry-section entry-stream-links" aria-label="Stream progress">
      <div class="entry-links-heading">
        <h3>Streams</h3>
        <button
          type="button"
          class="button button-small"
          data-testid="entry-link-stream"
          onClick={() => {
            setEditing(true);
          }}
        >
          Link to stream
        </button>
      </div>
      {linked.length > 0 && (
        <ul class="entry-linked-list">
          {linked.map((stream) => (
            <li key={stream.id}>
              <span>
                <button
                  type="button"
                  class="button button-small"
                  title="Open this stream"
                  onClick={() => {
                    closeEntry();
                    openStream(stream.id);
                  }}
                >
                  {stream.title}
                </button>
                {stream.links.find((link) => link.entry_id === entryId)?.note && (
                  <p>{stream.links.find((link) => link.entry_id === entryId)?.note}</p>
                )}
              </span>
            </li>
          ))}
        </ul>
      )}
      {editing && (
        <EntryStreamLinkDialog
          entryId={entryId}
          onClose={() => {
            setEditing(false);
          }}
        />
      )}
    </section>
  );
}
