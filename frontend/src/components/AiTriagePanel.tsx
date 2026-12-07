import { WO_SERVICE_LABELS, WoAiAnalysis } from "@/lib/workOrders";

/* Gemini's structured read of a repair description. Advisory — shown on the
   new-request form (with "Use" to apply the suggested service type) and
   read-only on the work-order detail page. */
export function AiTriagePanel({
  a,
  serviceType,
  onApplyService,
}: {
  a: WoAiAnalysis;
  serviceType?: string;
  onApplyService?: (t: string) => void;
}) {
  const urgencyStyle =
    a.urgency === "high" ? "bg-danger-wash text-danger"
    : a.urgency === "medium" ? "bg-amber-wash text-amber-ink"
    : "bg-mist text-steel";
  const svcLabel = a.recommended_service_type
    ? WO_SERVICE_LABELS[a.recommended_service_type] ?? a.recommended_service_type
    : null;
  return (
    <div className="rounded-xl border border-pine/30 bg-pine-wash/40 p-3.5">
      <div className="flex items-center justify-between gap-2">
        <span className="text-xs font-bold uppercase tracking-wide text-pine">✨ AI read</span>
        <span className={`rounded-full px-2 py-0.5 text-xs font-semibold capitalize ${urgencyStyle}`}>
          {a.urgency} urgency
        </span>
      </div>
      {a.summary && <p className="mt-1.5 text-sm text-ink">{a.summary}</p>}
      <div className="mt-2 flex flex-wrap gap-x-4 gap-y-1 text-xs text-steel">
        {a.system && <span><span className="text-faint">System:</span> <strong className="text-ink">{a.system}</strong></span>}
        {a.component && <span><span className="text-faint">Part:</span> <strong className="text-ink">{a.component}</strong></span>}
        {a.likely_cause && <span><span className="text-faint">Likely:</span> {a.likely_cause}</span>}
      </div>
      {svcLabel && (
        <div className="mt-2 flex items-center gap-2 text-xs">
          <span className="text-faint">Suggested service:</span>
          <strong className="text-ink">{svcLabel}</strong>
          {onApplyService && a.recommended_service_type !== serviceType
            && WO_SERVICE_LABELS[a.recommended_service_type!] && (
            <button type="button"
                    className="font-semibold text-pine underline-offset-2 hover:underline"
                    onClick={() => onApplyService(a.recommended_service_type!)}>
              Use
            </button>
          )}
        </div>
      )}
      {a.questions_for_shop.length > 0 && (
        <div className="mt-2.5">
          <p className="text-xs font-semibold text-steel">Ask the shop:</p>
          <ul className="mt-1 list-disc space-y-0.5 pl-4 text-xs text-steel">
            {a.questions_for_shop.map((q, i) => <li key={i}>{q}</li>)}
          </ul>
        </div>
      )}
      <p className="mt-2.5 text-[11px] text-faint">
        Saved with the order · advisory, review before you act.
      </p>
    </div>
  );
}
