"""Superadmin user-access panel: approval gate + user management endpoints."""
from app.models import UserRole
from tests.test_api import client, login, make_user  # noqa: F401


def _register(client, email, role="driver"):
    r = client.post("/api/auth/register", json={
        "email": email, "password": "password123", "full_name": "New User", "role": role})
    assert r.status_code == 201, r.text
    return r.json()


class TestApprovalFlow:
    def test_superadmin_approves_then_user_can_login(self, client, db):
        _register(client, "pend@example.com")
        make_user(db, "boss@example.com", role=UserRole.SUPERADMIN)
        hs = login(client, "boss@example.com")

        # Shows up in the pending list and the count.
        assert client.get("/api/admin/users/pending-count", headers=hs).json()["pending"] == 1
        rows = client.get("/api/admin/users", headers=hs, params={"status": "pending"}).json()
        uid = next(u["id"] for u in rows if u["email"] == "pend@example.com")

        # Still can't log in...
        assert client.post("/api/auth/login", json={
            "email": "pend@example.com", "password": "password123"}).status_code == 403
        # ...until approved.
        r = client.post(f"/api/admin/users/{uid}/approve", headers=hs)
        assert r.status_code == 200 and r.json()["approval_status"] == "approved"
        assert client.post("/api/auth/login", json={
            "email": "pend@example.com", "password": "password123"}).status_code == 200

    def test_reject_blocks_login(self, client, db):
        _register(client, "bad@example.com")
        make_user(db, "boss2@example.com", role=UserRole.SUPERADMIN)
        hs = login(client, "boss2@example.com")
        uid = client.get("/api/admin/users", headers=hs,
                         params={"q": "bad@example.com"}).json()[0]["id"]
        assert client.post(f"/api/admin/users/{uid}/reject", headers=hs).status_code == 200
        r = client.post("/api/auth/login", json={
            "email": "bad@example.com", "password": "password123"})
        assert r.status_code == 403 and "wasn't approved" in r.json()["detail"].lower()

    def test_reject_invalidates_an_existing_token(self, client, db):
        # Approved user logs in and holds a token, then gets rejected — the
        # token must stop working on the very next request, not at expiry.
        member = make_user(db, "live@example.com")  # approved by default
        hm = login(client, "live@example.com")
        assert client.get("/api/auth/me", headers=hm).status_code == 200
        make_user(db, "boss-r@example.com", role=UserRole.SUPERADMIN)
        hs = login(client, "boss-r@example.com")
        assert client.post(f"/api/admin/users/{member.id}/reject", headers=hs).status_code == 200
        assert client.get("/api/auth/me", headers=hm).status_code == 403

    def test_suspend_blocks_an_approved_user(self, client, db):
        make_user(db, "member@example.com")  # DB users are approved by default
        make_user(db, "boss3@example.com", role=UserRole.SUPERADMIN)
        hs = login(client, "boss3@example.com")
        uid = client.get("/api/admin/users", headers=hs,
                         params={"q": "member@example.com"}).json()[0]["id"]
        assert login(client, "member@example.com")  # works first
        r = client.post(f"/api/admin/users/{uid}/active", headers=hs, json={"active": False})
        assert r.status_code == 200 and r.json()["is_active"] is False
        assert client.post("/api/auth/login", json={
            "email": "member@example.com", "password": "password123"}).status_code == 403


class TestSuperadminRbac:
    def test_superadmin_passes_plain_admin_gate(self, client, db):
        make_user(db, "boss4@example.com", role=UserRole.SUPERADMIN)
        hs = login(client, "boss4@example.com")
        assert client.get("/api/admin/stats", headers=hs).status_code == 200

    def test_plain_admin_cannot_manage_users(self, client, db):
        make_user(db, "plain-admin@example.com", role=UserRole.ADMIN)
        ha = login(client, "plain-admin@example.com")
        # Admin reaches marketplace admin...
        assert client.get("/api/admin/stats", headers=ha).status_code == 200
        # ...but not the superadmin-only user panel.
        assert client.get("/api/admin/users", headers=ha).status_code == 403

    def test_driver_cannot_manage_users(self, client, db):
        make_user(db, "drv-x@example.com")
        hd = login(client, "drv-x@example.com")
        assert client.get("/api/admin/users", headers=hd).status_code == 403


class TestRoleGuards:
    def test_cannot_change_own_role(self, client, db):
        boss = make_user(db, "boss5@example.com", role=UserRole.SUPERADMIN)
        hs = login(client, "boss5@example.com")
        r = client.post(f"/api/admin/users/{boss.id}/role", headers=hs, json={"role": "admin"})
        assert r.status_code == 400

    def test_can_demote_a_superadmin_when_another_exists(self, client, db):
        target = make_user(db, "co-boss@example.com", role=UserRole.SUPERADMIN)
        make_user(db, "boss6@example.com", role=UserRole.SUPERADMIN)
        hs = login(client, "boss6@example.com")
        r = client.post(f"/api/admin/users/{target.id}/role", headers=hs, json={"role": "admin"})
        assert r.status_code == 200 and r.json()["role"] == "admin"

    def test_promote_to_superadmin(self, client, db):
        make_user(db, "boss8@example.com", role=UserRole.SUPERADMIN)
        target = make_user(db, "rise@example.com")
        hs = login(client, "boss8@example.com")
        r = client.post(f"/api/admin/users/{target.id}/role", headers=hs,
                        json={"role": "superadmin"})
        assert r.status_code == 200 and r.json()["role"] == "superadmin"
