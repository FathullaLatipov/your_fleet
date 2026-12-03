# Superadmin user-access panel (design)

**Date:** 2026-12-03
**Status:** built (backend + frontend), pending deploy

## Intent & why

Right now registration is open: a new user is `is_active=True` and (when email
sending is off) immediately verified, so anyone who registers can log in. The
founders want to gate this — new sign-ups wait for a human to grant access —
and want a superadmin panel to approve/manage users.

## Decisions (from the user)

1. **All new registrations → pending.** They cannot log in until a superadmin
   approves; a login attempt returns a clear "account awaiting approval" message.
2. **New `SUPERADMIN` role**, above the existing `admin`. Only superadmin grants
   access; the existing `admin` role stays for marketplace moderation.
3. **Full user management**: approve / reject, suspend / restore, change role,
   see details (email, name, company, role, status, date), search + filter.

## Goals

- A pending→approved gate on registration and login, without locking out the
  users and admins that already exist (grandfather them to approved).
- A superadmin-only Users area: list/filter/search, and the actions above.
- A safe way to bootstrap the first superadmin (CLI, run on the VPS).

## Non-goals

- No email notifications to the user on approval/rejection (can add later).
- No self-service "request access" beyond normal registration.
- No per-feature permissions — role-level only.

## Approach

### Data model (`User`)
- Add `UserRole.SUPERADMIN = "superadmin"`.
- Add `approval_status` (`pending` | `approved` | `rejected`, default handled
  below), `approved_at: datetime|None`, `approved_by: uuid|None` (FK users).
- Keep `is_active` as the **suspend** switch, separate from approval.
  Effective login rule: `approval_status == approved AND is_active AND
  (email verified when email is configured)`.

### Migration `*_user_approval_and_superadmin`
- Add the three columns. **Server-default `approval_status='approved'`** so every
  existing user keeps access; drop the server-default afterward so the app
  controls new rows.
- Widen the `users.role` CHECK constraint to include `superadmin` (roles are
  VARCHAR + CHECK, not a native PG enum). Drop/recreate the constraint; detect
  its real name at migrate time (information_schema) since it may be unnamed.

### Registration (`auth.register`)
- New users: `approval_status = pending` (email verification flow unchanged).
- The success response/UI tells them the account is under review.

### Login (`auth.login`)
- After password + `is_active` + email checks, add: if `approval_status !=
  approved` → `403 "Your account is awaiting approval."` (superadmin/admin made
  via CLI are approved, so they're unaffected).

### Access control (`security.require_roles`)
- Treat `SUPERADMIN` as a superset: it satisfies any `require_roles(...)`.
  So superadmin can use the existing `/admin` endpoints too.

### API (new `admin` endpoints, gated `require_roles(SUPERADMIN)`)
- `GET  /api/admin/users?status=&role=&q=` — list (newest first), with search on
  email/name/company.
- `GET  /api/admin/users/pending-count` — badge count.
- `POST /api/admin/users/{id}/approve` — set approved + stamp approved_by/at.
- `POST /api/admin/users/{id}/reject` — set rejected (keeps the row; can't log in).
- `POST /api/admin/users/{id}/active` body `{active: bool}` — suspend / restore.
- `POST /api/admin/users/{id}/role` body `{role}` — change role (guard: can't
  demote the last superadmin, can't change your own role).
- `UserAdminOut` schema: id, email, full_name, phone, carrier_name, role,
  approval_status, is_active, email_verified (bool), created_at, approved_at.

### Frontend
- New page `/admin/users` (superadmin-only; link shown in the admin nav when
  `user.role === "superadmin"`).
- Filter chips: Pending (default) / Approved / Rejected / Suspended / All; a
  search box; a table with the fields above; row actions (Approve, Reject,
  Suspend/Restore, Change role). Pending rows lead with Approve/Reject.
- Login page: surface the 403 "awaiting approval" message. Registration done
  screen: "we'll review and grant access."

### Bootstrap
- CLI `python -m app.cli make-superadmin <email>`: set role=superadmin,
  approval_status=approved, is_active=True for an existing account. Run once on
  the VPS for the founder account.

## Left to the builder

Exact copy/labels; whether the Users area is a tab on `/admin` or its own page
(default: own page `/admin/users`); table pagination threshold.
