import { useEffect, useState } from 'react';

import { getTrialProgress } from '../api';
import type { TrialProgress, TrialProgressItem } from '../api';
import { MONO, SERIF, STATE_STYLE, T } from './theme';
import { teaserAttempts } from './copy';
import { itemState } from './types';
import type { SessionEvaluation } from './types';

/**
 * SES teaser, guests only: the attempt comparison and collection (top of the
 * report) and the closing block with Try again (bottom).
 *
 * Competition is against your own last attempt, not other people: "Last time:
 * 1 of 4. This time: 3 of 4.", and the items found across attempts.
 */

/** Loads the guest's attempts. Null until loaded, or when not wanted / failed. */
export function useTrialProgress(enabled: boolean, sessionId: string | undefined): TrialProgress | null {
  const [progress, setProgress] = useState<TrialProgress | null>(null);
  useEffect(() => {
    if (!enabled) return;
    let cancelled = false;
    getTrialProgress()
      .then(p => { if (!cancelled) setProgress(p); })
      // Optional extra: the report stands on its own without it.
      .catch(() => { if (!cancelled) setProgress(null); });
    return () => { cancelled = true; };
  }, [enabled, sessionId]);
  return progress;
}

const found = (items: TrialProgressItem[]) => items.filter(i => itemState(i) !== 'not_opened');

interface Summary {
  total: number;
  now: number;
  last: number | null;
  collected: { chunk_id: string; label: string; found: boolean }[];
}

/** This attempt, the one before it, and everything found up to now. */
export function summarize(progress: TrialProgress, sessionId: string): Summary | null {
  const index = progress.attempts.findIndex(a => a.session_id === sessionId);
  if (index < 0) return null;
  const upToNow = progress.attempts.slice(0, index + 1);
  const current = upToNow[index].items;
  const foundIds = new Set(upToNow.flatMap(a => found(a.items).map(i => i.chunk_id)));
  return {
    total: current.length,
    now: found(current).length,
    last: index > 0 ? found(upToNow[index - 1].items).length : null,
    collected: current.map(i => ({
      chunk_id: i.chunk_id,
      label: i.display_label || i.chunk_id,
      found: foundIds.has(i.chunk_id),
    })),
  };
}

export interface RetryTechnique {
  name: string;
  stem?: string;
  example?: string;
}

/**
 * One technique to carry into the next attempt: the report's first "Try
 * instead", or else the move for the first item that stayed closed.
 */
export function retryTechnique(evaluation: SessionEvaluation): RetryTechnique | null {
  const moment = (evaluation.moments ?? []).find(m => m.technique_name);
  if (moment) {
    return {
      name: moment.technique_name,
      stem: moment.technique_stem || undefined,
      example: moment.technique_example ?? undefined,
    };
  }
  const items = [...(evaluation.insight_coverage ?? [])]
    .sort((a, b) => a.tier - b.tier)
    .flatMap(t => t.items ?? []);
  const closed = items.find(i => itemState(i) === 'not_opened' && i.opening_move);
  if (closed?.opening_move) {
    return {
      name: closed.opening_move.library_label ?? closed.opening_move.move,
      stem: closed.opening_move.library_label ? closed.opening_move.move : undefined,
      example: closed.opening_move.example,
    };
  }
  return null;
}

function Chips({ collected }: { collected: Summary['collected'] }) {
  return (
    <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6, marginTop: '0.55rem' }}>
      {collected.map(c => {
        const style = STATE_STYLE[c.found ? 'earned' : 'not_opened'];
        return (
          <span key={c.chunk_id} style={{
            fontSize: '0.8rem', padding: '0.2rem 0.6rem', borderRadius: 6,
            background: style.bg, border: `1px solid ${style.border}`,
            color: c.found ? T.textPrimary : T.textGhost, fontWeight: c.found ? 600 : 500,
          }}>
            {c.found ? c.label : '?'}
          </span>
        );
      })}
    </div>
  );
}

/** Top of the report, from the second attempt on. */
export function TeaserAttemptStrip({ progress, sessionId }: { progress: TrialProgress; sessionId: string }) {
  const s = summarize(progress, sessionId);
  if (!s || s.last === null) return null;
  const foundCount = s.collected.filter(c => c.found).length;
  return (
    <div style={{
      background: T.tealBg, borderLeft: `3px solid ${T.teal}`, borderRadius: '0 10px 10px 0',
      padding: '0.8rem 1rem', marginBottom: '1.25rem',
    }}>
      <div style={{ fontWeight: 700, color: T.textPrimary, fontSize: '0.98rem' }}>
        {teaserAttempts.comparison(s.last, s.now, s.total)}
      </div>
      <div style={{ marginTop: '0.4rem', color: T.textMuted, fontSize: '0.86rem' }}>
        {teaserAttempts.collectedLabel(foundCount, s.total)}
      </div>
      <Chips collected={s.collected} />
    </div>
  );
}

/** Bottom of the report: collection, a technique to try, and Try again. */
export function TeaserClosing({
  progress, sessionId, technique, onTryAgain,
}: {
  progress: TrialProgress | null;
  sessionId: string;
  technique: RetryTechnique | null;
  onTryAgain: () => void;
}) {
  const s = progress ? summarize(progress, sessionId) : null;
  const canRetry = !!progress && progress.attempts_left > 0;
  const foundCount = s ? s.collected.filter(c => c.found).length : 0;

  return (
    <section style={{
      marginTop: '1.75rem', border: `1px solid ${T.cardBorder}`, borderRadius: 12,
      background: T.cardBg, padding: '1.1rem 1.2rem',
    }}>
      {s && (
        <>
          <div style={{
            fontFamily: MONO, fontSize: '0.66rem', letterSpacing: '0.07em',
            textTransform: 'uppercase', color: T.textFaint,
          }}>
            {teaserAttempts.collectedLabel(foundCount, s.total)}
          </div>
          <Chips collected={s.collected} />
        </>
      )}

      {canRetry ? (
        <div style={{ marginTop: s ? '1.1rem' : 0 }}>
          <h3 style={{ margin: 0, color: T.textHeading, fontSize: '1rem', fontWeight: 700 }}>
            {teaserAttempts.tryAgainHeading}
          </h3>
          <p style={{ margin: '0.35rem 0 0', color: T.textBody, fontSize: '0.92rem', lineHeight: 1.6 }}>
            {teaserAttempts.tryAgainBody}
          </p>
          {technique && (
            <div style={{
              marginTop: '0.7rem', background: T.tealBg, borderLeft: `3px solid ${T.teal}`,
              borderRadius: '0 8px 8px 0', padding: '0.55rem 0.9rem',
              color: T.textBody, fontSize: '0.9rem', lineHeight: 1.6,
            }}>
              <div style={{
                fontFamily: MONO, fontSize: '0.64rem', letterSpacing: '0.06em',
                textTransform: 'uppercase', color: T.teal, marginBottom: '0.2rem',
              }}>
                {teaserAttempts.techniqueLabel}
              </div>
              <strong style={{ color: T.textPrimary }}>{technique.name}.</strong>
              {technique.stem && <> {technique.stem}</>}
              {technique.example && (
                <div style={{ fontFamily: SERIF, fontStyle: 'italic', marginTop: '0.25rem' }}>
                  e.g. &ldquo;{technique.example}&rdquo;
                </div>
              )}
            </div>
          )}
          <button
            onClick={onTryAgain}
            style={{
              marginTop: '0.9rem', padding: '0.65rem 1.4rem', borderRadius: 8, border: 'none',
              background: T.teal, color: '#fff', fontWeight: 700, fontSize: '0.92rem', cursor: 'pointer',
            }}
          >
            {teaserAttempts.tryAgainCta}
          </button>
        </div>
      ) : progress ? (
        <p style={{ margin: s ? '1rem 0 0' : 0, color: T.textMuted, fontSize: '0.9rem' }}>
          {teaserAttempts.lastAttempt}
        </p>
      ) : null}

      <p style={{ margin: '1rem 0 0', color: T.textMuted, fontSize: '0.88rem', lineHeight: 1.6 }}>
        {teaserAttempts.sample}
      </p>
    </section>
  );
}
