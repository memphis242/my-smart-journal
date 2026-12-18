import { useEffect, useRef, useState } from 'preact/hooks';
import { api } from '../state/app';
import { today } from '../state/view';
import { Dialog, DialogHeader } from '../components/Dialog';
import { ErrorNotice } from '../components/ErrorNotice';
import { isAbort, toAppError, type AppError } from '../api/errors';
import type { Suggestions, Stream, Item } from './contract';
import { newItem, streams } from './model';

export function Review({
  s,
  close,
  accept,
}: {
  readonly s: Stream;
  readonly close: () => void;
  readonly accept: (item: Item) => void;
}) {
  const [result, setResult] = useState<Suggestions | null>(null);
  const [error, setError] = useState<AppError | null>(null);
  const [busy, setBusy] = useState(false);
  const controller = useRef<AbortController | null>(null);
  const [day] = useState(today.value);
  const stale = !streams.value.some((v) => v.id === s.id && v.version === s.version) || today.value !== day;
  useEffect(() => () => controller.current?.abort(), []);
  const request = async (fresh: boolean) => {
    controller.current?.abort();
    const call = new AbortController();
    controller.current = call;
    setBusy(true);
    setError(null);
    setResult(null);
    try {
      const data = await api().suggest(s, day, fresh, call.signal);
      if (!call.signal.aborted) setResult(data);
    } catch (e) {
      if (!isAbort(e) && !call.signal.aborted) setError(toAppError(e, 'Review stream'));
    } finally {
      if (!call.signal.aborted) setBusy(false);
    }
  };
  return (
    <Dialog label="Review stream" onClose={close} closeOnBackdrop testId="stream-review">
      <section class="dialog-panel">
        <DialogHeader title="Review stream" onClose={close} />
        <div class="dialog-body">
          <p>
            The configured compilation model will review this stream, including answers, progress notes and
            summaries of child streams. Linked journal text stays out of the request. A new request may incur
            provider costs. You choose what to save.
          </p>
          {stale ? (
            <p>The plan or date changed. Close this review and start again.</p>
          ) : (
            <>
              {busy && <p role="status">Reviewing open work and risks…</p>}
              {error && <ErrorNotice error={error} />}
              {result && (
                <>
                  <p class="field-hint">{result.cached ? 'Cached review' : 'New review'}</p>
                  {!result.questions.length && !result.risks.length && <p>No new questions or risks suggested.</p>}
                  {result.questions.map((text, n) => (
                    <div class="stream-line" key={n}>
                      <p class="stream-grow">{text}</p>
                      <button
                        class="button button-small"
                        data-testid="review-question"
                        onClick={() => {
                          accept({ ...newItem('daily'), text });
                        }}
                      >
                        Review question
                      </button>
                    </div>
                  ))}
                  {result.risks.map(({ text, mitigation }, n) => (
                    <div class="stream-line" key={n}>
                      <p class="stream-grow">
                        <strong>{text}</strong>
                        <br />
                        {mitigation}
                      </p>
                      <button
                        class="button button-small"
                        data-testid="review-risk"
                        onClick={() => {
                          accept({ ...newItem('risk'), text, mitigation });
                        }}
                      >
                        Review risk
                      </button>
                    </div>
                  ))}
                </>
              )}
            </>
          )}
        </div>
        {!stale && (
          <footer class="dialog-foot">
            <button class="button" disabled={busy} data-testid="review-fresh" onClick={() => void request(true)}>
              Run fresh
            </button>
            <button
              class="button button-primary"
              disabled={busy}
              data-testid="review-run"
              onClick={() => void request(false)}
            >
              Get suggestions
            </button>
          </footer>
        )}
      </section>
    </Dialog>
  );
}
