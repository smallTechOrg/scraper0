import type { Metadata } from "next";
import { Suspense } from "react";
import { AuthCard } from "@/components/auth-card";
import { LoginForm } from "./login-form";

export const metadata: Metadata = { title: "Sign in" };

export default function LoginPage() {
  return (
    <AuthCard title="Sign in" description="scraper0 signs you in with your Google account through Zer0.">
      <Suspense>
        <LoginForm />
      </Suspense>
    </AuthCard>
  );
}
