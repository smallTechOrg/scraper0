"use client";

import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { safeNext } from "@/components/auth-card";
import { Alert } from "@/components/ui";

/** Why /auth/zer0/callback sent the browser back here (`?error=`). */
const ERRORS: Record<string, string> = {
  no_access: "You don't have access to scraper0. Ask a Zer0 admin for a scraper0 role.",
  start_again: "That sign-in took too long or was started in another tab. Sign in again.",
  exchange_failed: "Zer0 did not accept the sign-in (it may have expired). Sign in again.",
  invalid_token: "Zer0's answer could not be verified. Sign in again.",
  tenant: "You signed in to a different organisation in Zer0. Sign in again and pick the right one.",
  email: "Zer0 did not send a verified email address for you.",
  conflict: "Your email is linked to a different Zer0 account in scraper0. Ask a scraper0 platform admin.",
  unavailable: "Zer0 could not be reached. Try again shortly.",
  zer0_error: "Zer0 did not sign you in. Try again.",
};

export function LoginForm() {
  const params = useSearchParams();
  const next = safeNext(params.get("next"));
  const code = params.get("error");
  const error = code ? (ERRORS[code] ?? "Sign-in failed. Try again.") : null;

  return (
    <div className="space-y-4">
      {error && <Alert>{error}</Alert>}
      {/* A full-page navigation: the API redirects to Zer0, which signs in with Google and comes back. */}
      <a
        href={`/auth/zer0/start?next=${encodeURIComponent(next)}`}
        className="flex w-full items-center justify-center gap-2 rounded-md bg-accent px-4 py-2 text-sm font-medium text-accent-fg shadow-sm hover:bg-accent-hover"
      >
        Sign in with Google
      </a>
      <p className="text-center text-sm text-muted">
        No access yet?{" "}
        <Link href="/#access" className="font-medium text-accent hover:underline">
          Request access
        </Link>
      </p>
    </div>
  );
}
