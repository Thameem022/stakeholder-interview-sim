import { Navigate, useNavigate } from 'react-router-dom'

import { Header } from '../components'
import { loadRetryTip, loadTrial } from './storage'

/**
 * "Try SES", SES teaser only: the guide between the briefing and the call.
 *
 * Puts the visitor in the room and explains the mechanics without teaching
 * technique. Copy comes from the server (briefing.guide) with the rest of the
 * briefing. Without a teaser briefing in this tab (the original trial, or a
 * cleared tab) it steps aside to the interview, which is where the original
 * trial goes next anyway.
 */
export default function TrialGuide() {
  const navigate = useNavigate()
  const trial = loadTrial()
  const b = trial?.briefing
  if (!b || b.variant !== 'teaser') return <Navigate to="/try/interview" replace />
  const g = b.guide
  // Set by the report's Try again: the technique to carry into this attempt.
  const tip = loadRetryTip(trial?.user.id)

  return (
    <div className="min-h-screen bg-white">
      <Header />
      <main className="mx-auto max-w-[860px] px-[18px] py-8 lg:px-11 lg:py-10">
        <div className="text-[11px] font-semibold uppercase tracking-[0.14em] text-brand">
          Try SES · Before you start
        </div>
        <h2 className="mt-1.5 text-[26px] font-semibold tracking-[-0.01em] text-ink lg:text-[32px]">
          {g.title}
        </h2>
        <div className="mt-4 h-px bg-line-soft" />

        <p className="mt-6 text-[15px] leading-[1.7] text-ink">{g.intro}</p>

        {tip && (
          <section className="mt-6 rounded-lg border-l-[3px] border-brand bg-brand-rose/40 px-4 py-3 text-[14.5px] leading-[1.65] text-ink">
            <div className="text-[11px] font-semibold uppercase tracking-[0.11em] text-brand">
              This time, try
            </div>
            <p className="mt-1.5">
              <strong className="font-semibold">{tip.name}.</strong>
              {tip.stem && <> {tip.stem}</>}
            </p>
            {tip.example && <p className="mt-1 italic text-muted">e.g. “{tip.example}”</p>}
          </section>
        )}

        <section className="mt-6">
          <h3 className="text-[11px] font-semibold uppercase tracking-[0.11em] text-muted-soft">
            How it works
          </h3>
          <ul className="mt-2 list-disc space-y-1.5 pl-5 text-[14.5px] leading-[1.65] text-ink">
            {g.how_it_works.map((item) => (
              <li key={item.lead}>
                <strong className="font-semibold">{item.lead}</strong> {item.text}
              </li>
            ))}
          </ul>
        </section>

        {g.good_to_know && (
          <section className="mt-6 rounded-lg border-l-[3px] border-brand bg-brand-rose/40 px-4 py-3 text-[14.5px] leading-[1.65] text-ink">
            <strong className="font-semibold">Good to know:</strong> {g.good_to_know}
          </section>
        )}

        <div className="mt-8 flex flex-wrap items-center gap-4">
          <button
            // The click is what lets the interview page ask for the microphone
            // and play Alex's audio, so it starts the call straight away.
            onClick={() => navigate('/try/interview', { state: { autoStart: true } })}
            className="h-[46px] rounded-lg bg-brand px-8 text-[12.5px] font-semibold uppercase tracking-[0.1em] text-white transition-colors hover:bg-brand-hover"
          >
            Start the interview
          </button>
          <button
            onClick={() => navigate('/try')}
            className="text-[13.5px] font-semibold text-brand underline underline-offset-[3px] hover:text-brand-hover"
          >
            Back to the briefing
          </button>
        </div>

        <p className="mt-5 text-[13px] italic leading-[1.6] text-muted">{g.notice}</p>
      </main>
    </div>
  )
}
