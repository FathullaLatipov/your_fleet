"use client";

import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { Suspense, useState } from "react";

import { useAuth } from "@/lib/auth";

function LoginInner() {
  const { login } = useAuth();
  const router = useRouter();
  const params = useSearchParams();
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      const user = await login(email, password);
      const next = params.get("next");
      const home = user.role === "provider" ? "/provider"
        : user.role === "admin" || user.role === "superadmin" ? "/admin"
        : "/dashboard";
      router.push(next ?? home);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Sign-in failed");
      setBusy(false);
    }
  }

  return (
    <div className="mx-auto max-w-sm px-4 py-16">
      <h1 className="text-2xl font-bold">Sign in</h1>
      <form onSubmit={submit} className="mt-6 space-y-4">
        <div>
          <label className="text-sm font-medium text-steel" htmlFor="email">Email</label>
          <input id="email" type="email" required className="field mt-1" value={email}
                 onChange={(e) => setEmail(e.target.value)} autoComplete="email" />
        </div>
        <div>
          <div className="flex items-baseline justify-between">
            <label className="text-sm font-medium text-steel" htmlFor="password">Password</label>
            <Link href={email ? `/forgot-password?email=${encodeURIComponent(email)}` : "/forgot-password"}
                  className="text-sm font-medium text-pine hover:underline">
              Forgot password?
            </Link>
          </div>
          <input id="password" type="password" required className="field mt-1" value={password}
                 onChange={(e) => setPassword(e.target.value)} autoComplete="current-password" />
        </div>
        {error && (
          <p className="text-sm font-medium text-danger">
            {error}
            {/not verified/i.test(error) && email && (
              <>
                {" "}
                <Link href={`/register?verify=${encodeURIComponent(email)}`}
                      className="font-semibold text-pine hover:underline">
                  Enter the code →
                </Link>
              </>
            )}
          </p>
        )}
        <button className="btn w-full" disabled={busy}>{busy ? "Signing in…" : "Sign in"}</button>
      </form>
      <p className="mt-4 text-sm text-steel">
        New here? <Link href="/register" className="font-medium text-pine hover:underline">Create an account</Link>
      </p>
    </div>
  );
}

export default function LoginPage() {
  return <Suspense><LoginInner /></Suspense>;
}
