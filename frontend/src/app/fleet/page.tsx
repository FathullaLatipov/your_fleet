"use client";

import Link from "next/link";
import { useCallback, useEffect, useMemo, useState } from "react";

import { AppShell } from "@/components/AppShell";
import { ImportDialog } from "@/components/ImportDialog";
import { Loader } from "@/components/Loader";
import { FleetToggle, StatTile, TableIcon } from "@/components/fleetTable";
import { api } from "@/lib/api";
import { useAuth } from "@/lib/auth";
import { carrierLine, type Vehicle } from "@/lib/types";

function ago(iso: string | null): string {
  if (!iso) return "—";
  const mins = Math.round((Date.now() - new Date(iso).getTime()) / 60000);
  if (mins < 2) return "just now";
  if (mins < 60) return `${mins}m ago`;
  const hrs = Math.round(mins / 60);
  if (hrs < 24) return `${hrs}h ago`;
  return `${Math.round(hrs / 24)}d ago`;
}

const STATUS_DOT: Record<Vehicle["status"], [string, string]> = {
  active: ["Active", "bg-pine"],
  in_repair: ["In repair", "bg-amber"],
  inactive: ["Inactive", "bg-steel/50"],
  sold: ["Sold", "bg-steel/40"],
};

/* Fold a vehicle's warning strings into compact flags. */
function paperState(v: Vehicle) {
  const expired = v.warnings.some((w) => /expired/i.test(w));
  const missing = v.warnings.filter((w) => /no .*(on file|date)/i.test(w)).length;
  const expiring = v.warnings.some((w) => /expires? in/i.test(w));
  return { expired, missing, expiring };
}

function PaperBadge({ v }: { v: Vehicle }) {
  const p = paperState(v);
  if (p.expired) return <span className="rounded bg-danger-wash px-1.5 py-0.5 text-[11px] font-bold uppercase tracking-wide text-danger">Papers expired</span>;
  if (p.missing) return <span className="rounded bg-amber-wash px-1.5 py-0.5 text-[11px] font-bold uppercase tracking-wide text-amber-ink">Papers missing</span>;
  if (p.expiring) return <span className="rounded bg-amber-wash px-1.5 py-0.5 text-[11px] font-bold uppercase tracking-wide text-amber-ink">Papers expiring</span>;
  return null;
}

function PaperCell({ v }: { v: Vehicle }) {
  const p = paperState(v);
  if (p.expired) return <span className="font-semibold text-danger">Expired</span>;
  if (p.missing) return <span className="font-semibold text-amber-ink">{p.missing} missing</span>;
  if (p.expiring) return <span className="font-semibold text-amber-ink">Expiring</span>;
  return <span className="text-faint">In date</span>;
}

type Tab = "fleet" | "off_road" | "archived";

function FleetInner() {
  const { user, loading } = useAuth();
  const [vehicles, setVehicles] = useState<Vehicle[] | null>(null);
  const [showAdd, setShowAdd] = useState(false);
  const [showImport, setShowImport] = useState(false);
  const [tab, setTab] = useState<Tab>("fleet");
  const [q, setQ] = useState("");
  const [form, setForm] = useState({
    unit_number: "", make: "", model: "", year: "", vin: "", odometer: "",
    plate: "", state: "", driver: "", ownership: "", mc: "",
  });
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const load = useCallback(() => {
    api<Vehicle[]>("/api/fleet/vehicles").then(setVehicles).catch(() => setVehicles([]));
  }, []);
  useEffect(() => { if (user) load(); }, [user, load]);
  useEffect(() => {
    const def = user ? carrierLine(user) ?? "" : "";
    if (def) setForm((f) => (f.mc === "" ? { ...f, mc: def } : f));
  }, [user]);

  const stats = useMemo(() => {
    const vs = vehicles ?? [];
    const own = (v: Vehicle) => (v.ownership ?? "").toLowerCase();
    return {
      available: vs.filter((v) => v.status === "active" && !v.operator_name).length,
      assigned: vs.filter((v) => v.status === "active" && !!v.operator_name).length,
      inactive: vs.filter((v) => v.status === "inactive" || v.status === "sold").length,
      in_shop: vs.filter((v) => v.status === "in_repair").length,
      attention: vs.filter((v) => v.warnings.length > 0 || v.open_defects > 0 || v.maintenance_status === "overdue" || v.maintenance_status === "due_soon").length,
      vendor: vs.filter((v) => own(v).includes("vendor") || own(v) === "leased").length,
      owner_op: vs.filter((v) => own(v).includes("owner-operator")).length,
    };
  }, [vehicles]);

  const rows = useMemo(() => {
    let vs = vehicles ?? [];
    vs = vs.filter((v) =>
      tab === "fleet" ? v.status === "active" || v.status === "in_repair"
        : tab === "off_road" ? v.status === "inactive"
        : v.status === "sold");
    const term = q.trim().toLowerCase();
    if (term) {
      vs = vs.filter((v) => [v.unit_number, v.operator_name, v.vin, v.make, v.model]
        .some((x) => (x ?? "").toLowerCase().includes(term)));
    }
    return vs;
  }, [vehicles, tab, q]);

  if (loading) return <Loader />;
  if (!user || (user.role !== "driver" && user.role !== "fleet_manager")) {
    return (
      <div className="mx-auto max-w-5xl px-4 py-16">
        <h1 className="text-2xl font-bold">Fleet</h1>
        <p className="mt-2 text-steel">The fleet dashboard is for driver and fleet-manager accounts.</p>
        {!user && <Link href="/login?next=/fleet" className="btn mt-4">Sign in</Link>}
      </div>
    );
  }

  async function addVehicle(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      await api("/api/fleet/vehicles", {
        method: "POST",
        body: {
          unit_number: form.unit_number.trim(), make: form.make || null,
          model: form.model || null, year: form.year ? Number(form.year) : null,
          vin: form.vin || null, odometer_miles: form.odometer ? Number(form.odometer) : null,
          license_plate: form.plate || null, state: form.state || null,
          operator_name: form.driver || null, ownership: form.ownership || null,
          mc_number: form.mc || null,
        },
      });
      setForm({ unit_number: "", make: "", model: "", year: "", vin: "", odometer: "",
                plate: "", state: "", driver: "", ownership: "",
                mc: user ? carrierLine(user) ?? "" : "" });
      setShowAdd(false);
      load();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to add vehicle");
    } finally {
      setBusy(false);
    }
  }

  const total = vehicles?.length ?? 0;

  return (
    <div className="mx-auto max-w-7xl px-4 py-6 sm:px-6">
      {/* Header */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <h2 className="display text-2xl font-bold">Trucks</h2>
        <div className="flex items-center gap-2">
          <FleetToggle active="trucks" trucks={total} />
          <button className="btn-quiet !py-2 text-sm" onClick={() => setShowImport(true)}>Import</button>
          <button className="btn !py-2 text-sm" onClick={() => setShowAdd(!showAdd)}>
            {showAdd ? "Close" : "+ Add truck"}
          </button>
        </div>
      </div>

      {/* KPI tiles */}
      <div className="mt-5 grid grid-cols-2 gap-3 sm:grid-cols-4 xl:grid-cols-7">
        <StatTile label="Available" value={stats.available} icon="check" />
        <StatTile label="Assigned" value={stats.assigned} icon="user" />
        <StatTile label="Inactive" value={stats.inactive} icon="archive" />
        <StatTile label="In shop" value={stats.in_shop} icon="wrench" />
        <StatTile label="Needs attention" value={stats.attention} icon="alert" tone={stats.attention > 0 ? "danger" : undefined} />
        <StatTile label="Vendor" value={stats.vendor} icon="truck" />
        <StatTile label="Owner-operators" value={stats.owner_op} icon="person" />
      </div>

      {showImport && <ImportDialog kind="trucks" onClose={() => setShowImport(false)} onImported={load} />}

      {showAdd && (
        <form onSubmit={addVehicle} className="mt-4 grid gap-3 card p-5 sm:grid-cols-3">
          {([
            ["unit_number", "Unit # *", "", true], ["make", "Make", "Freightliner", false],
            ["model", "Model", "Cascadia", false], ["year", "Year", "", false],
            ["vin", "VIN", "", false], ["odometer", "Odometer (mi)", "", false],
            ["plate", "Plate number", "", false], ["state", "State", "Ohio", false],
            ["driver", "Operator (driver)", "", false],
          ] as const).map(([k, label, ph, req]) => (
            <div key={k}>
              <label className="text-sm font-medium text-steel" htmlFor={`fv-${k}`}>{label}</label>
              <input id={`fv-${k}`} required={req} placeholder={ph} className="field mt-1"
                     value={form[k as keyof typeof form]}
                     onChange={(e) => setForm({ ...form, [k]: e.target.value })} />
            </div>
          ))}
          <div>
            <label className="text-sm font-medium text-steel" htmlFor="fv-own">Ownership</label>
            <select id="fv-own" className="field mt-1" value={form.ownership}
                    onChange={(e) => setForm({ ...form, ownership: e.target.value })}>
              <option value="">—</option>
              <option value="Owner">Owner</option>
              <option value="Owner-operator">Owner-operator</option>
              <option value="Leased">Leased</option>
            </select>
          </div>
          <div className="sm:col-span-2">
            <label className="text-sm font-medium text-steel" htmlFor="fv-mc">MC / carrier</label>
            <input id="fv-mc" className="field mt-1" placeholder="e.g. VKL TRUCKING INC" value={form.mc}
                   onChange={(e) => setForm({ ...form, mc: e.target.value })} />
          </div>
          {error && <p className="text-sm font-medium text-danger sm:col-span-3">{error}</p>}
          <div className="sm:col-span-3">
            <button className="btn" disabled={busy}>{busy ? "Adding…" : "Add truck"}</button>
          </div>
        </form>
      )}

      {/* Tabs + search */}
      <div className="mt-5 flex flex-wrap items-center justify-between gap-3">
        <div className="flex gap-1">
          {([["fleet", "The fleet", vehicles?.filter((v) => v.status === "active" || v.status === "in_repair").length ?? 0],
             ["off_road", "Off the road", vehicles?.filter((v) => v.status === "inactive").length ?? 0],
             ["archived", "Archived", vehicles?.filter((v) => v.status === "sold").length ?? 0]] as const).map(([k, label, n]) => (
            <button key={k} onClick={() => setTab(k)}
                    className={`rounded-lg px-3 py-1.5 text-sm font-semibold transition-colors ${
                      tab === k ? "bg-charcoal text-white" : "text-steel hover:bg-mist hover:text-ink"}`}>
              {label} <span className="tabular-nums opacity-70">{n}</span>
            </button>
          ))}
        </div>
        <div className="relative">
          <TableIcon name="search" className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-faint" />
          <input value={q} onChange={(e) => setQ(e.target.value)} placeholder="Search…"
                 className="field !py-2 !pl-9 text-sm sm:w-64" />
        </div>
      </div>

      {/* Table */}
      {vehicles === null ? (
        <div className="mt-6"><Loader /></div>
      ) : rows.length === 0 ? (
        <div className="mt-4 card p-10 text-center">
          <p className="font-semibold">{total === 0 ? "No trucks yet." : "No trucks match."}</p>
          <p className="mt-1 text-sm text-steel">
            {total === 0 ? "Add your first truck, or connect Samsara and they sync in automatically." : "Try another tab or search."}
          </p>
        </div>
      ) : (
        <div className="mt-4 overflow-x-auto rounded-xl border border-line bg-panel">
          <table className="w-full min-w-[60rem] text-sm">
            <thead>
              <tr className="border-b border-line text-left text-[11px] uppercase tracking-wide text-faint">
                <th className="px-4 py-2.5 font-semibold">Unit / Vehicle</th>
                <th className="px-4 py-2.5 font-semibold">Status</th>
                <th className="px-4 py-2.5 font-semibold">Driver</th>
                <th className="px-4 py-2.5 font-semibold">Location</th>
                <th className="px-4 py-2.5 font-semibold">Odometer</th>
                <th className="px-4 py-2.5 font-semibold">Next service</th>
                <th className="px-4 py-2.5 font-semibold">Repair</th>
                <th className="px-4 py-2.5 font-semibold">Defects</th>
                <th className="px-4 py-2.5 font-semibold">Paperwork</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-line">
              {rows.map((v) => {
                const [sLabel, sDot] = STATUS_DOT[v.status] ?? STATUS_DOT.active;
                const model = [v.year, v.make, v.model].filter(Boolean).join(" ") || v.name || "—";
                return (
                  <tr key={v.id} className="group hover:bg-mist/50">
                    <td className="px-4 py-3">
                      <Link href={`/fleet/${v.id}`} className="font-bold text-pine hover:underline">#{v.unit_number}</Link>
                      <div className="mt-0.5 flex flex-wrap items-center gap-1.5">
                        <PaperBadge v={v} />
                        {!v.last_location_at && <span className="rounded bg-mist px-1.5 py-0.5 text-[11px] font-semibold uppercase tracking-wide text-faint">No position</span>}
                      </div>
                      <p className="mt-0.5 text-xs text-steel">{model}</p>
                    </td>
                    <td className="px-4 py-3">
                      <span className="inline-flex items-center gap-1.5 rounded-full border border-line bg-panel px-2.5 py-1 text-xs font-semibold">
                        <span className={`h-2 w-2 rounded-full ${sDot}`} aria-hidden />{sLabel}
                      </span>
                    </td>
                    <td className="px-4 py-3">{v.operator_name || <span className="text-faint">—</span>}</td>
                    <td className="px-4 py-3">
                      {v.last_location_at ? (
                        <span className="text-steel">Last known · {ago(v.last_location_at)}</span>
                      ) : <span className="text-faint">No position</span>}
                    </td>
                    <td className="px-4 py-3">
                      {v.odometer_miles != null ? (
                        <span>
                          <span className="font-semibold tabular-nums">{Math.round(v.odometer_miles).toLocaleString()} mi</span>
                          <span className="block text-xs text-faint">
                            {v.odometer_source === "samsara" ? "Samsara" : "Logged"}{v.odometer_updated_at ? ` · ${ago(v.odometer_updated_at)}` : ""}
                          </span>
                        </span>
                      ) : <span className="text-faint">No reading</span>}
                    </td>
                    <td className="px-4 py-3">
                      {v.maintenance_status === "overdue" ? <span className="font-semibold text-danger">Overdue</span>
                        : v.maintenance_status === "due_soon" ? <span className="font-semibold text-amber-ink">Due soon</span>
                        : v.maintenance_status === "ok" ? <span className="text-steel">On schedule</span>
                        : <span className="text-faint">No service plan</span>}
                    </td>
                    <td className="px-4 py-3">
                      {v.status === "in_repair" ? <span className="rounded-full bg-amber-wash px-2 py-0.5 text-xs font-semibold text-amber-ink">In shop</span> : <span className="text-faint">—</span>}
                    </td>
                    <td className="px-4 py-3">
                      {v.open_defects > 0 ? <span className="rounded-full bg-danger-wash px-2 py-0.5 text-xs font-bold text-danger">{v.open_defects}</span> : <span className="text-faint">—</span>}
                    </td>
                    <td className="px-4 py-3"><PaperCell v={v} /></td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}

export default function FleetPage() {
  return (
    <AppShell title="Trucks">
      <FleetInner />
    </AppShell>
  );
}
