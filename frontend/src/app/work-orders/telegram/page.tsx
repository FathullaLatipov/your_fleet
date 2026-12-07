"use client";

import Link from "next/link";

import { AppShell } from "@/components/AppShell";

export default function WorkOrdersTelegramPage() {
  return (
    <AppShell title="Work orders · Telegram">
      <div className="mx-auto max-w-2xl px-4 py-10 sm:px-6">
        <section className="card p-6">
          <span className="rounded border border-pine/50 bg-pine-wash px-2 py-0.5 text-xs font-bold uppercase tracking-wide text-pine">
            Live
          </span>
          <h2 className="mt-3 text-xl font-bold">Repair requests from Telegram</h2>
          <p className="mt-2 text-sm text-steel">
            Your drivers use the same YourFleet bot they use for inspections. A driver
            sends <b>/request</b> (or taps <b>Request service</b> after connecting),
            writes &quot;truck 101, left steer losing air&quot; and drops a photo — the
            bot turns it into a work order here. No app installs; the chat they already
            use keeps working.
          </p>
          <ul className="mt-5 space-y-2.5 text-sm">
            {[
              "Message + photos become a work order, with AI triage of the problem",
              "The bot asks what's missing — which truck, can it move, and where it is",
              "Booking confirmation and shop address go back to the chat",
            ].map((t) => (
              <li key={t} className="flex gap-2.5">
                <span className="mt-1.5 h-1.5 w-1.5 shrink-0 rounded-full bg-pine" />
                <span className="text-steel">{t}</span>
              </li>
            ))}
          </ul>
          <div className="mt-6 rounded-lg border border-line bg-mist/50 p-4 text-sm text-steel">
            New driver? Connect their chat first: open <b>Drivers → Telegram</b> to get a
            connect code, then they send <b>/start &lt;code&gt;</b> to the bot.
          </div>
          <Link href="/work-orders/new" className="btn mt-5 inline-block !py-2 text-sm">
            Or create a request manually
          </Link>
        </section>
      </div>
    </AppShell>
  );
}
