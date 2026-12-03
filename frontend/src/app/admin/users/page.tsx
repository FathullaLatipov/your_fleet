"use client";

import Link from "next/link";
import { useCallback, useEffect, useState } from "react";

import { api } from "@/lib/api";
import { useAuth } from "@/lib/auth";
import type { AdminUser, Role } from "@/lib/types";

type Filter = "pending" | "approved" | "rejected" | "suspended" | "all";

const FILTERS: { key: Filter; label: string }[] = [
  { key: "pending", label: "Pending" },
  { key: "approved", label: "Approved" },
  { key: "rejected", label: "Rejected" },
  { key: "suspended", label: "Suspended" },
  { key: "all", label: "All" },
];

const ROLE_LABEL: Record<Role, string> = {
  driver: "Driver",
  fleet_manager: "Fleet manager",
  provider: "Shop",
  admin: "Admin",
  superadmin: "Superadmin",
};

const ROLE_OPTIONS: Role[] = ["driver", "fleet_manager", "provider", "admin", "superadmin"];

function statusChip(u: AdminUser) {
  if (!u.is_active) return <span className="rounded bg-danger/10 px-2 py-0.5 text-xs font-semibold text-danger">Suspended</span>;
  if (u.approval_status === "pending") return <span className="rounded bg-cta/15 px-2 py-0.5 text-xs font-semibold text-cta">Pending</span>;
  if (u.approval_status === "rejected") return <span className="rounded bg-steel/15 px-2 py-0.5 text-xs font-semibold text-steel">Rejected</span>;
  return <span className="rounded bg-pine/10 px-2 py-0.5 text-xs font-semibold text-pine">Approved</span>;
}

export default function AdminUsersPage() {
  const { user, loading } = useAuth();
  const isSuperadmin = user?.role === "superadmin";
  const [rows, setRows] = useState<AdminUser[]>([]);
  const [filter, setFilter] = useState<Filter>("pending");
  const [q, setQ] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busyId, setBusyId] = useState<string | null>(null);

  const load = useCallback(() => {
    const params = new URLSearchParams();
    if (filter === "suspended") params.set("suspended", "true");
    else if (filter !== "all") params.set("status", filter);
    if (q.trim()) params.set("q", q.trim());
    api<AdminUser[]>(`/api/admin/users?${params.toString()}`)
      .then(setRows)
      .catch((e) => setError(e.message));
  }, [filter, q]);

  useEffect(() => {
    if (isSuperadmin) load();
  }, [isSuperadmin, load]);

  async function act(id: string, run: () => Promise<unknown>) {
    setBusyId(id);
    setError(null);
    try {
      await run();
      load();
    } catch (e) {
      setError(e instanceof Error ? e.message : "Action failed");
    } finally {
      setBusyId(null);
    }
  }

  const approve = (id: string) => act(id, () => api(`/api/admin/users/${id}/approve`, { method: "POST" }));
  const reject = (id: string) => act(id, () => api(`/api/admin/users/${id}/reject`, { method: "POST" }));
  const setActive = (id: string, active: boolean) =>
    act(id, () => api(`/api/admin/users/${id}/active`, { method: "POST", body: { active } }));
  const setRole = (id: string, role: Role) =>
    act(id, () => api(`/api/admin/users/${id}/role`, { method: "POST", body: { role } }));

  if (loading) return <p className="mx-auto max-w-6xl px-4 py-10 text-steel">Loading…</p>;
  if (!isSuperadmin) {
    return <p className="mx-auto max-w-6xl px-4 py-16 text-steel">Superadmin access required.</p>;
  }

  return (
    <div className="mx-auto max-w-6xl px-4 py-8">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <h1 className="text-2xl font-bold">User access</h1>
        <Link href="/admin" className="text-sm font-medium text-pine hover:underline">← Back to admin</Link>
      </div>
      <p className="mt-1 text-sm text-steel">
        Grant access to new sign-ups, change roles, and suspend accounts.
      </p>
      {error && <p className="mt-2 text-sm font-medium text-danger">{error}</p>}

      <div className="mt-5 flex flex-wrap items-center gap-2">
        {FILTERS.map((f) => (
          <button key={f.key} onClick={() => setFilter(f.key)}
            className={`rounded-full px-3.5 py-1.5 text-sm font-medium transition-colors ${
              filter === f.key ? "bg-pine text-white" : "bg-mist text-steel hover:bg-line"
            }`}>
            {f.label}
          </button>
        ))}
        <input
          className="field !w-auto grow sm:!w-64 sm:grow-0"
          placeholder="Search email, name, carrier…"
          value={q}
          onChange={(e) => setQ(e.target.value)}
        />
      </div>

      <div className="mt-5 overflow-x-auto rounded-xl border border-line/70 bg-panel shadow-(--shadow-card)">
        <table className="w-full min-w-[720px] text-sm">
          <thead className="border-b border-line text-left text-xs uppercase tracking-wide text-faint">
            <tr>
              <th className="px-4 py-2.5 font-semibold">User</th>
              <th className="px-4 py-2.5 font-semibold">Role</th>
              <th className="px-4 py-2.5 font-semibold">Status</th>
              <th className="px-4 py-2.5 font-semibold">Registered</th>
              <th className="px-4 py-2.5 font-semibold text-right">Actions</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-line">
            {rows.length === 0 && (
              <tr><td colSpan={5} className="px-4 py-10 text-center text-steel">No users here.</td></tr>
            )}
            {rows.map((u) => {
              const busy = busyId === u.id;
              const isSelf = u.id === user?.id;
              return (
                <tr key={u.id} className={busy ? "opacity-50" : ""}>
                  <td className="px-4 py-3">
                    <p className="font-semibold text-ink">{u.full_name}</p>
                    <p className="text-steel">{u.email}</p>
                    {u.carrier_name && <p className="text-xs text-faint">{u.carrier_name}</p>}
                    {!u.email_verified && <p className="text-xs text-cta">email unverified</p>}
                  </td>
                  <td className="px-4 py-3">
                    <select
                      className="field !py-1 !w-auto text-sm disabled:opacity-60"
                      value={u.role}
                      disabled={busy || isSelf}
                      title={isSelf ? "You can't change your own role" : undefined}
                      onChange={(e) => setRole(u.id, e.target.value as Role)}>
                      {ROLE_OPTIONS.map((r) => (
                        <option key={r} value={r}>{ROLE_LABEL[r]}</option>
                      ))}
                    </select>
                  </td>
                  <td className="px-4 py-3">{statusChip(u)}</td>
                  <td className="px-4 py-3 text-steel">{new Date(u.created_at).toLocaleDateString()}</td>
                  <td className="px-4 py-3">
                    <div className="flex flex-wrap justify-end gap-1.5">
                      {u.approval_status !== "approved" && (
                        <button className="btn !py-1 !px-2.5 text-xs" disabled={busy}
                          onClick={() => approve(u.id)}>Approve</button>
                      )}
                      {u.approval_status !== "rejected" && !isSelf && (
                        <button className="btn-danger !py-1 !px-2.5 text-xs" disabled={busy}
                          onClick={() => reject(u.id)}>Reject</button>
                      )}
                      {u.is_active ? (
                        !isSelf && (
                          <button className="btn-quiet !py-1 !px-2.5 text-xs" disabled={busy}
                            onClick={() => setActive(u.id, false)}>Suspend</button>
                        )
                      ) : (
                        <button className="btn-quiet !py-1 !px-2.5 text-xs" disabled={busy}
                          onClick={() => setActive(u.id, true)}>Restore</button>
                      )}
                    </div>
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    </div>
  );
}
