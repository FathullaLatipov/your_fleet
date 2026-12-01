"use client";

import { useCallback, useEffect, useMemo, useState } from "react";

import { AppShell } from "@/components/AppShell";
import { FleetToggle, StatTile, TableIcon } from "@/components/fleetTable";
import { ImportDialog } from "@/components/ImportDialog";
import { Loader } from "@/components/Loader";
import { api } from "@/lib/api";
import { useAuth } from "@/lib/auth";

/* Contract for /api/fleet/trailers. */
interface Trailer {
  id: string;
  unit_number: string;
  trailer_type: string | null;
  year: number | null;
  vin: string | null;
  license_plate: string | null;
  state: string | null;
  status: "active" | "in_repair" | "inactive";
  assigned_vehicle_id: string | null;
  assigned_unit: string | null;
  inspection_expires_at: string | null;
  registration_expires_at: string | null;
  ownership: "owned" | "leased" | null;
  lease_cents_monthly: number | null;
  tires_condition: "good" | "fair" | "replace_soon" | null;
  make: string | null;
  model: string | null;
  mc_number: string | null;
  dispatch_status: string | null;
  fleet_status: string | null;
  notes: string | null;
  warnings: string[];
}

interface VehicleOpt { id: string; unit_number: string }

const TRAILER_TYPES: [string, string][] = [
  ["dry_van", "Dry van"], ["reefer", "Reefer"], ["flatbed", "Flatbed"],
  ["step_deck", "Step deck"], ["other", "Other"],
];
const TYPE_LABEL: Record<string, string> = Object.fromEntries(TRAILER_TYPES);

const dateInput = (iso: string | null): string => (iso ? iso.slice(0, 10) : "");

function dispatchLabel(t: Trailer): string {
  const raw = t.dispatch_status || t.fleet_status;
  if (raw) return raw.replace(/_/g, " ");
  if (t.status === "in_repair") return "In shop";
  if (t.status === "inactive") return "Inactive";
  return "Active";
}

function statusDot(t: Trailer): string {
  if (t.status === "in_repair") return "bg-amber";
  if (t.status === "inactive") return "bg-steel/50";
  return "bg-pine";
}

function inspectionCell(iso: string | null) {
  if (!iso) return <span className="text-faint">—</span>;
  const days = Math.round((new Date(iso).getTime() - Date.now()) / 86400000);
  if (days < 0) return <span className="font-semibold text-danger">Expired</span>;
  if (days <= 30) return <span className="font-semibold text-amber-ink">in {days}d</span>;
  return <span className="text-steel tabular-nums">{iso.slice(0, 10)}</span>;
}

interface TrailerForm {
  unit_number: string; trailer_type: string; year: string; vin: string;
  license_plate: string; state: string; inspection: string; registration: string;
  notes: string; status: string; assigned_vehicle_id: string; ownership: string;
  lease: string; tires: string;
}
const emptyForm: TrailerForm = {
  unit_number: "", trailer_type: "dry_van", year: "", vin: "", license_plate: "",
  state: "", inspection: "", registration: "", notes: "", status: "active",
  assigned_vehicle_id: "", ownership: "owned", lease: "", tires: "",
};

function FormFields({
  f, setF, vehicles, idPrefix, withStatus,
}: {
  f: TrailerForm; setF: (f: TrailerForm) => void; vehicles: VehicleOpt[];
  idPrefix: string; withStatus: boolean;
}) {
  const text = (k: keyof TrailerForm, label: string, extra: Record<string, unknown> = {}) => (
    <div>
      <label className="text-sm font-medium text-steel" htmlFor={`${idPrefix}-${k}`}>{label}</label>
      <input id={`${idPrefix}-${k}`} className="field mt-1" value={f[k]}
             onChange={(e) => setF({ ...f, [k]: e.target.value })} {...extra} />
    </div>
  );
  return (
    <>
      {text("unit_number", "Unit # *", { required: true, placeholder: "T-12" })}
      <div>
        <label className="text-sm font-medium text-steel" htmlFor={`${idPrefix}-type`}>Type</label>
        <select id={`${idPrefix}-type`} className="field mt-1" value={f.trailer_type}
                onChange={(e) => setF({ ...f, trailer_type: e.target.value })}>
          {TRAILER_TYPES.map(([val, label]) => <option key={val} value={val}>{label}</option>)}
        </select>
      </div>
      {text("year", "Year", { inputMode: "numeric" })}
      {text("vin", "VIN", { maxLength: 17 })}
      {text("license_plate", "Plate number")}
      {text("state", "State", { placeholder: "Ohio" })}
      <div>
        <label className="text-sm font-medium text-steel" htmlFor={`${idPrefix}-insp`}>Inspection expires</label>
        <input id={`${idPrefix}-insp`} type="date" className="field mt-1" value={f.inspection}
               onChange={(e) => setF({ ...f, inspection: e.target.value })} />
      </div>
      <div>
        <label className="text-sm font-medium text-steel" htmlFor={`${idPrefix}-reg`}>Registration expires</label>
        <input id={`${idPrefix}-reg`} type="date" className="field mt-1" value={f.registration}
               onChange={(e) => setF({ ...f, registration: e.target.value })} />
      </div>
      <div>
        <label className="text-sm font-medium text-steel" htmlFor={`${idPrefix}-own`}>Ownership</label>
        <select id={`${idPrefix}-own`} className="field mt-1" value={f.ownership}
                onChange={(e) => setF({ ...f, ownership: e.target.value })}>
          <option value="owned">Owned</option>
          <option value="leased">Leased</option>
        </select>
      </div>
      {f.ownership === "leased" && text("lease", "Lease, $/month", { inputMode: "decimal", placeholder: "1150" })}
      <div>
        <label className="text-sm font-medium text-steel" htmlFor={`${idPrefix}-tires`}>Tires</label>
        <select id={`${idPrefix}-tires`} className="field mt-1" value={f.tires}
                onChange={(e) => setF({ ...f, tires: e.target.value })}>
          <option value="">Not tracked</option>
          <option value="good">Good</option>
          <option value="fair">Fair</option>
          <option value="replace_soon">Replace soon</option>
        </select>
      </div>
      {withStatus && (
        <>
          <div>
            <label className="text-sm font-medium text-steel" htmlFor={`${idPrefix}-status`}>Status</label>
            <select id={`${idPrefix}-status`} className="field mt-1" value={f.status}
                    onChange={(e) => setF({ ...f, status: e.target.value })}>
              <option value="active">Active</option>
              <option value="in_repair">In repair</option>
              <option value="inactive">Inactive</option>
            </select>
          </div>
          <div>
            <label className="text-sm font-medium text-steel" htmlFor={`${idPrefix}-truck`}>Hooked to truck</label>
            <select id={`${idPrefix}-truck`} className="field mt-1" value={f.assigned_vehicle_id}
                    onChange={(e) => setF({ ...f, assigned_vehicle_id: e.target.value })}>
              <option value="">Unassigned</option>
              {vehicles.map((v) => <option key={v.id} value={v.id}>#{v.unit_number}</option>)}
            </select>
          </div>
        </>
      )}
      <div className="sm:col-span-3">
        <label className="text-sm font-medium text-steel" htmlFor={`${idPrefix}-notes`}>Notes</label>
        <textarea id={`${idPrefix}-notes`} className="field mt-1" value={f.notes}
                  onChange={(e) => setF({ ...f, notes: e.target.value })} />
      </div>
    </>
  );
}

const COLSPAN = 11;

function TrailerRow({
  t, vehicles, onChanged, onError,
}: {
  t: Trailer; vehicles: VehicleOpt[]; onChanged: () => void; onError: (m: string) => void;
}) {
  const [edit, setEdit] = useState(false);
  const [busy, setBusy] = useState(false);
  const [f, setF] = useState<TrailerForm>(emptyForm);

  function openEdit() {
    setF({
      unit_number: t.unit_number, trailer_type: t.trailer_type ?? "dry_van",
      year: t.year != null ? String(t.year) : "", vin: t.vin ?? "",
      license_plate: t.license_plate ?? "", state: t.state ?? "",
      inspection: dateInput(t.inspection_expires_at), registration: dateInput(t.registration_expires_at),
      notes: t.notes ?? "", status: t.status, assigned_vehicle_id: t.assigned_vehicle_id ?? "",
      ownership: t.ownership ?? "owned",
      lease: t.lease_cents_monthly != null ? String(t.lease_cents_monthly / 100) : "",
      tires: t.tires_condition ?? "",
    });
    setEdit(true);
  }

  async function save(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true);
    try {
      await api(`/api/fleet/trailers/${t.id}`, {
        method: "PATCH",
        body: {
          unit_number: f.unit_number.trim(), trailer_type: f.trailer_type || null,
          year: f.year ? Number(f.year) : null, vin: f.vin || null,
          license_plate: f.license_plate || null, state: f.state || null,
          inspection_expires_at: f.inspection ? new Date(f.inspection).toISOString() : null,
          registration_expires_at: f.registration ? new Date(f.registration).toISOString() : null,
          notes: f.notes || null, status: f.status,
          assigned_vehicle_id: f.assigned_vehicle_id || null, ownership: f.ownership || null,
          lease_cents_monthly: f.ownership === "leased" && f.lease ? Math.round(Number(f.lease) * 100) : null,
          tires_condition: f.tires || null,
        },
      });
      setEdit(false);
      onChanged();
    } catch (err) {
      onError(err instanceof Error ? err.message : "Save failed");
    } finally {
      setBusy(false);
    }
  }

  async function remove() {
    if (!window.confirm(`Delete trailer #${t.unit_number}? This can't be undone.`)) return;
    try {
      await api(`/api/fleet/trailers/${t.id}`, { method: "DELETE" });
      onChanged();
    } catch (err) {
      onError(err instanceof Error ? err.message : "Delete failed");
    }
  }

  const docs = [t.inspection_expires_at, t.registration_expires_at].filter(Boolean).length;

  return (
    <>
      <tr className="hover:bg-mist/50">
        <td className="px-4 py-3">
          <span className="font-bold text-pine">#{t.unit_number}</span>
          <p className="mt-0.5 text-xs text-steel">{t.trailer_type ? TYPE_LABEL[t.trailer_type] ?? t.trailer_type : "Trailer"}</p>
        </td>
        <td className="px-4 py-3">
          <span className="inline-flex items-center gap-1.5 rounded-full border border-line bg-panel px-2.5 py-1 text-xs font-semibold">
            <span className={`h-2 w-2 rounded-full ${statusDot(t)}`} aria-hidden />{dispatchLabel(t)}
          </span>
        </td>
        <td className="px-4 py-3">{t.assigned_unit ? <span className="font-medium">#{t.assigned_unit}</span> : <span className="text-faint">—</span>}</td>
        <td className="px-4 py-3 text-faint">—</td>
        <td className="px-4 py-3 text-faint">Unknown</td>
        <td className="px-4 py-3">{t.status === "in_repair" ? <span className="rounded-full bg-amber-wash px-2 py-0.5 text-xs font-semibold text-amber-ink">In shop</span> : <span className="text-faint">—</span>}</td>
        <td className="px-4 py-3 text-faint">—</td>
        <td className="px-4 py-3">{inspectionCell(t.inspection_expires_at)}</td>
        <td className="px-4 py-3 text-faint">—</td>
        <td className="px-4 py-3">
          <span className={`rounded-full px-2 py-0.5 text-xs font-semibold tabular-nums ${docs === 0 ? "bg-amber-wash text-amber-ink" : "bg-mist text-steel"}`}>{docs}/2</span>
        </td>
        <td className="px-2 py-3 text-right">
          <button onClick={() => (edit ? setEdit(false) : openEdit())} className="rounded px-2 py-1 text-xs font-semibold text-steel hover:bg-mist hover:text-ink">
            {edit ? "Cancel" : "Edit"}
          </button>
          <button onClick={() => void remove()} className="rounded px-2 py-1 text-xs font-semibold text-danger hover:bg-danger-wash">Delete</button>
        </td>
      </tr>
      {edit && (
        <tr className="bg-mist/40">
          <td colSpan={COLSPAN} className="px-4 py-4">
            <form onSubmit={save} className="grid gap-3 sm:grid-cols-3">
              <FormFields f={f} setF={setF} vehicles={vehicles} idPrefix={`te-${t.id}`} withStatus />
              <div className="sm:col-span-3">
                <button className="btn" disabled={busy}>{busy ? "Saving…" : "Save trailer"}</button>
              </div>
            </form>
          </td>
        </tr>
      )}
    </>
  );
}

type Tab = "all" | "in_use" | "yard" | "in_shop" | "out_of_service" | "inactive";

function matchTab(t: Trailer, tab: Tab): boolean {
  const d = (t.dispatch_status || t.fleet_status || "").toLowerCase();
  switch (tab) {
    case "all": return true;
    case "in_use": return t.status === "active" && !!t.assigned_vehicle_id;
    case "yard": return d.includes("yard");
    case "in_shop": return t.status === "in_repair";
    case "out_of_service": return d.includes("out of service") || d.includes("out_of_service");
    case "inactive": return t.status === "inactive";
  }
}

function TrailersInner() {
  const { user } = useAuth();
  const [trailers, setTrailers] = useState<Trailer[] | null>(null);
  const [vehicles, setVehicles] = useState<VehicleOpt[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [actionErr, setActionErr] = useState<string | null>(null);
  const [addOpen, setAddOpen] = useState(false);
  const [showImport, setShowImport] = useState(false);
  const [form, setForm] = useState<TrailerForm>(emptyForm);
  const [busy, setBusy] = useState(false);
  const [tab, setTab] = useState<Tab>("all");
  const [q, setQ] = useState("");

  const load = useCallback(() => {
    setError(null);
    api<Trailer[]>("/api/fleet/trailers").then(setTrailers)
      .catch((e) => setError(e instanceof Error ? e.message : "Failed to load"));
  }, []);
  useEffect(() => {
    if (!user) return;
    load();
    api<VehicleOpt[]>("/api/fleet/vehicles").then(setVehicles).catch(() => {});
  }, [user, load]);

  const stats = useMemo(() => {
    const ts = trailers ?? [];
    const d = (t: Trailer) => (t.dispatch_status || t.fleet_status || "").toLowerCase();
    return {
      total: ts.length,
      not_paired: ts.filter((t) => !t.assigned_vehicle_id).length,
      dropped: ts.filter((t) => d(t).includes("drop")).length,
      inactive: ts.filter((t) => t.status === "inactive").length,
      in_shop: ts.filter((t) => t.status === "in_repair").length,
      paperwork: ts.filter((t) => t.warnings.length > 0).length,
    };
  }, [trailers]);

  const rows = useMemo(() => {
    let ts = (trailers ?? []).filter((t) => matchTab(t, tab));
    const term = q.trim().toLowerCase();
    if (term) ts = ts.filter((t) => [t.unit_number, t.assigned_unit, t.vin, t.trailer_type]
      .some((x) => (x ?? "").toLowerCase().includes(term)));
    return ts;
  }, [trailers, tab, q]);

  async function addTrailer(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true);
    setActionErr(null);
    try {
      await api("/api/fleet/trailers", {
        method: "POST",
        body: {
          unit_number: form.unit_number.trim(), trailer_type: form.trailer_type || null,
          year: form.year ? Number(form.year) : null, vin: form.vin || null,
          license_plate: form.license_plate || null, state: form.state || null,
          inspection_expires_at: form.inspection ? new Date(form.inspection).toISOString() : null,
          registration_expires_at: form.registration ? new Date(form.registration).toISOString() : null,
          ownership: form.ownership || null,
          lease_cents_monthly: form.ownership === "leased" && form.lease ? Math.round(Number(form.lease) * 100) : null,
          tires_condition: form.tires || null, notes: form.notes || null,
        },
      });
      setForm(emptyForm);
      setAddOpen(false);
      load();
    } catch (err) {
      setActionErr(err instanceof Error ? err.message : "Failed to add trailer");
    } finally {
      setBusy(false);
    }
  }

  if (error && trailers === null) {
    return (
      <div className="mx-auto max-w-7xl px-4 py-6 sm:px-6">
        <div className="card p-6">
          <p className="font-semibold">Couldn&apos;t load your trailers.</p>
          <p className="mt-1 text-sm text-steel">The fleet service didn&apos;t respond. ({error})</p>
          <button className="btn-quiet mt-4 !py-2 text-sm" onClick={load}>Try again</button>
        </div>
      </div>
    );
  }
  if (trailers === null) return <Loader />;

  const TABS: [Tab, string][] = [
    ["all", "All"], ["in_use", "In use"], ["yard", "Yard"],
    ["in_shop", "In shop"], ["out_of_service", "Out of service"], ["inactive", "Inactive"],
  ];

  return (
    <div className="mx-auto max-w-7xl px-4 py-6 sm:px-6">
      {/* Header */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <h2 className="display text-2xl font-bold">Trailers</h2>
        <div className="flex items-center gap-2">
          <FleetToggle active="trailers" trailers={stats.total} />
          <button className="btn-quiet !py-2 text-sm" onClick={() => setShowImport(true)}>Import</button>
          <button className="btn !py-2 text-sm" onClick={() => setAddOpen(!addOpen)}>
            {addOpen ? "Close" : "+ Add trailer"}
          </button>
        </div>
      </div>

      {/* KPI tiles */}
      <div className="mt-5 grid grid-cols-2 gap-3 sm:grid-cols-3 xl:grid-cols-6">
        <StatTile label="Trailers" value={stats.total} icon="trailer" />
        <StatTile label="Not paired" value={stats.not_paired} icon="link" />
        <StatTile label="Dropped" value={stats.dropped} icon="map" />
        <StatTile label="Inactive" value={stats.inactive} icon="archive" />
        <StatTile label="In shop" value={stats.in_shop} icon="wrench" />
        <StatTile label="Paperwork expiring" value={stats.paperwork} icon="doc" tone={stats.paperwork > 0 ? "amber" : undefined} />
      </div>

      {showImport && <ImportDialog kind="trailers" onClose={() => setShowImport(false)} onImported={load} />}

      {addOpen && (
        <form onSubmit={addTrailer} className="mt-4 grid gap-3 card p-5 sm:grid-cols-3">
          <FormFields f={form} setF={setForm} vehicles={vehicles} idPrefix="ta" withStatus={false} />
          <div className="sm:col-span-3">
            <button className="btn" disabled={busy}>{busy ? "Adding…" : "Add trailer"}</button>
          </div>
        </form>
      )}
      {actionErr && <p className="mt-3 text-sm font-medium text-danger">{actionErr}</p>}

      {/* Tabs + search */}
      <div className="mt-5 flex flex-wrap items-center justify-between gap-3">
        <div className="flex flex-wrap gap-1">
          {TABS.map(([k, label]) => {
            const n = (trailers ?? []).filter((t) => matchTab(t, k)).length;
            return (
              <button key={k} onClick={() => setTab(k)}
                      className={`rounded-lg px-3 py-1.5 text-sm font-semibold transition-colors ${
                        tab === k ? "bg-charcoal text-white" : "text-steel hover:bg-mist hover:text-ink"}`}>
                {label} <span className="tabular-nums opacity-70">{n}</span>
              </button>
            );
          })}
        </div>
        <div className="relative">
          <TableIcon name="search" className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-faint" />
          <input value={q} onChange={(e) => setQ(e.target.value)} placeholder="Search…"
                 className="field !py-2 !pl-9 text-sm sm:w-64" />
        </div>
      </div>

      {/* Table */}
      {rows.length === 0 ? (
        <div className="mt-4 card p-10 text-center">
          <p className="font-semibold">{stats.total === 0 ? "No trailers yet." : "No trailers match."}</p>
          <p className="mt-1 text-sm text-steel">
            {stats.total === 0 ? "Add your dry vans, reefers and flatbeds to track inspections and assignments." : "Try another tab or search."}
          </p>
        </div>
      ) : (
        <div className="mt-4 overflow-x-auto rounded-xl border border-line bg-panel">
          <table className="w-full min-w-[60rem] text-sm">
            <thead>
              <tr className="border-b border-line text-left text-[11px] uppercase tracking-wide text-faint">
                <th className="px-4 py-2.5 font-semibold">Unit</th>
                <th className="px-4 py-2.5 font-semibold">Status</th>
                <th className="px-4 py-2.5 font-semibold">Paired truck</th>
                <th className="px-4 py-2.5 font-semibold">Driver</th>
                <th className="px-4 py-2.5 font-semibold">Location</th>
                <th className="px-4 py-2.5 font-semibold">Repair</th>
                <th className="px-4 py-2.5 font-semibold">Defects</th>
                <th className="px-4 py-2.5 font-semibold">Annual inspection</th>
                <th className="px-4 py-2.5 font-semibold">Insurance</th>
                <th className="px-4 py-2.5 font-semibold">Documents</th>
                <th className="px-2 py-2.5" />
              </tr>
            </thead>
            <tbody className="divide-y divide-line">
              {rows.map((t) => (
                <TrailerRow key={t.id} t={t} vehicles={vehicles} onChanged={load} onError={setActionErr} />
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}

export default function TrailersPage() {
  return (
    <AppShell title="Trailers">
      <TrailersInner />
    </AppShell>
  );
}
