import type { EntryDetail } from '../api/types';

/** A later successful revision must not erase findings from the turn that raised them. */
export function stepWarnings(detail: EntryDetail | null): ReadonlyMap<string, readonly string[]> {
  const warnings = new Map<string, readonly string[]>();
  if (detail === null) return warnings;
  const add = (id: string, messages: readonly string[]): void => {
    if (messages.length > 0) warnings.set(id, [...new Set([...(warnings.get(id) ?? []), ...messages])]);
  };

  for (const job of detail.jobs) {
    if (job.revision !== detail.revision || job.status === 'failed' || job.status === 'superseded') continue;
    if (job.last_error) add(job.id, [job.last_error]);
    else if (job.status === 'done' && job.attempts > 1) {
      add(job.id, [`Completed after ${job.attempts} attempts. The server did not retain the earlier error details.`]);
    }
  }

  for (const [target, session] of Object.entries(detail.review_sessions)) {
    const reviews = detail.jobs.filter((job) =>
      job.kind === 'review' && job.target === target && job.status === 'done' && job.revision === detail.revision,
    );
    for (const job of reviews) {
      const artifact = session.history.find((item) => item.revision === job.revision && item.turn === job.turn && item.target === target);
      if (artifact !== undefined) {
        add(job.id, reviewClaims(artifact.content));
      }
    }
    const last = reviews.find((job) => job.turn === session.turns_used);
    if (last !== undefined && session.status === 'needs_attention') {
      if (session.remaining_claims.length > 0) add(last.id, session.remaining_claims);
      else if (!warnings.has(last.id)) add(last.id, ['The review flagged this result for attention but supplied no details.']);
    }
  }
  return warnings;
}

function reviewClaims(content: string): readonly string[] {
  try {
    const result: unknown = JSON.parse(content);
    if (typeof result === 'object' && result !== null && 'unsupported_claims' in result) {
      const claims = result.unsupported_claims;
      if (Array.isArray(claims) && claims.every((claim): claim is string => typeof claim === 'string')) return claims;
    }
  } catch (error) {
    if (!(error instanceof SyntaxError)) throw error;
  }
  return ['The saved review has an invalid format. Its findings could not be read.'];
}
