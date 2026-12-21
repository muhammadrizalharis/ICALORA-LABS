"use client";

import { createContext, useCallback, useContext, useEffect, useState } from "react";
import { API_BASE, BALANCE_EVENT } from "@/lib/api";
import { deviceFpHeader } from "@/lib/deviceFp";

export interface User {
  id: number;
  email: string | null;
  name: string | null;
  picture: string | null;
  token_balance: number;
  is_demo: boolean;
  is_admin: boolean;
  is_staff: boolean;
  /** super = Super Admin (tunggal) · admin = admin biasa · demo · user */
  role: "super" | "admin" | "demo" | "user";
}

export interface PaymentInfo {
  dana_number: string;
  dana_name: string;
  wa_primary: string;
  wa_backup: string;
  backup_delay_sec: number;
  note: string;
}

export interface Packages {
  subscription_price: number;
  subscription_days: number;
  revision_discount_pct: number;
  revision_window_hours: number;
  revision_max: number;
  revision_min_similarity: number;
  revision_tools: string[];
  referral_bonus: number;
  referral_min_topup: number;
}

export interface Billing {
  sub_until: string | null;
  sub_active: boolean;
  referral_code: string;
  referral: { joined: number; rewarded: number };
}

interface ResetPasswordResult {
  password: string;
  email: string | null;
  emailed: boolean;
  email_error: string | null;
}

interface AuthState {
  loading: boolean;
  user: User | null;
  googleEnabled: boolean;
  adminEnabled: boolean;
  /** Login Super Admin juga meminta kode 2FA (TOTP). */
  adminTotpRequired: boolean;
  emailEnabled: boolean;
  historyRetentionDays: number;
  maintenanceMode: boolean;
  tokenEnforcement: boolean;
  defaultToolCost: number;
  /** Biaya per fitur (slug backend → Rupiah). */
  toolCosts: Record<string, number>;
  paymentInfo: PaymentInfo | null;
  packages: Packages | null;
  billing: Billing | null;
  refresh: () => Promise<void>;
  /** null = berhasil; selain itu pesan galat dari server. */
  adminLogin: (password: string, otp?: string) => Promise<string | null>;
  changeAdminPassword: (currentPassword: string, newPassword: string) => Promise<string | null>;
  passwordLogin: (email: string, password: string) => Promise<string | null>;
  resetPassword: () => Promise<ResetPasswordResult | null>;
  logout: () => Promise<void>;
}

const AuthCtx = createContext<AuthState | null>(null);

export function AuthProvider({ children }: { children: React.ReactNode }) {
  const [loading, setLoading] = useState(true);
  const [user, setUser] = useState<User | null>(null);
  const [googleEnabled, setGoogleEnabled] = useState(false);
  const [adminEnabled, setAdminEnabled] = useState(false);
  const [adminTotpRequired, setAdminTotpRequired] = useState(false);
  const [emailEnabled, setEmailEnabled] = useState(false);
  const [historyRetentionDays, setHistoryRetentionDays] = useState(3);
  const [maintenanceMode, setMaintenanceMode] = useState(false);
  const [tokenEnforcement, setTokenEnforcement] = useState(true);
  const [defaultToolCost, setDefaultToolCost] = useState(1);
  const [toolCosts, setToolCosts] = useState<Record<string, number>>({});
  const [paymentInfo, setPaymentInfo] = useState<PaymentInfo | null>(null);
  const [packages, setPackages] = useState<Packages | null>(null);
  const [billing, setBilling] = useState<Billing | null>(null);

  const refresh = useCallback(async () => {
    try {
      const res = await fetch(`${API_BASE}/auth/me`, { credentials: "include", cache: "no-store" });
      const d = await res.json();
      setUser(d.user);
      setGoogleEnabled(d.google_enabled);
      setAdminEnabled(d.admin_enabled);
      setAdminTotpRequired(Boolean(d.admin_totp_required));
      setEmailEnabled(Boolean(d.email_enabled));
      if (typeof d.history_retention_days === "number")
        setHistoryRetentionDays(d.history_retention_days);
      setMaintenanceMode(Boolean(d.maintenance_mode));
      setTokenEnforcement(d.token_enforcement !== false);
      if (typeof d.default_tool_cost === "number") setDefaultToolCost(d.default_tool_cost);
      if (d.tool_costs && typeof d.tool_costs === "object") setToolCosts(d.tool_costs);
      setPaymentInfo(d.payment_info ?? null);
      setPackages(d.packages ?? null);
      setBilling(d.billing ?? null);
    } catch {
      setUser(null);
    } finally {
      setLoading(false);
    }
  }, []);

  const adminLogin = useCallback(
    async (password: string, otp = ""): Promise<string | null> => {
      const res = await fetch(`${API_BASE}/auth/admin-login`, {
        method: "POST",
        credentials: "include",
        headers: { "content-type": "application/json", ...(await deviceFpHeader()) },
        body: JSON.stringify({ password, otp }),
      });
      if (res.ok) {
        await refresh();
        return null;
      }
      try {
        const d = await res.json();
        return typeof d?.detail === "string" ? d.detail : "Gagal masuk.";
      } catch {
        return "Gagal masuk.";
      }
    },
    [refresh],
  );

  const changeAdminPassword = useCallback(
    async (currentPassword: string, newPassword: string): Promise<string | null> => {
      const res = await fetch(`${API_BASE}/auth/admin-password`, {
        method: "POST",
        credentials: "include",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ current_password: currentPassword, new_password: newPassword }),
      });
      if (res.ok) return null;
      try {
        const d = await res.json();
        return typeof d?.detail === "string" ? d.detail : "Gagal mengubah kata sandi.";
      } catch {
        return "Gagal mengubah kata sandi.";
      }
    },
    [],
  );

  const passwordLogin = useCallback(
    async (email: string, password: string): Promise<string | null> => {
      const res = await fetch(`${API_BASE}/auth/login`, {
        method: "POST",
        credentials: "include",
        headers: { "content-type": "application/json", ...(await deviceFpHeader()) },
        body: JSON.stringify({ email, password }),
      });
      if (res.ok) {
        await refresh();
        return null;
      }
      try {
        const d = await res.json();
        return typeof d?.detail === "string" ? d.detail : "Gagal masuk.";
      } catch {
        return "Gagal masuk.";
      }
    },
    [refresh],
  );

  const resetPassword = useCallback(async (): Promise<ResetPasswordResult | null> => {
    const res = await fetch(`${API_BASE}/auth/reset-password`, {
      method: "POST",
      credentials: "include",
    });
    if (!res.ok) return null;
    const d = await res.json();
    return {
      password: d.password,
      email: d.email ?? null,
      emailed: Boolean(d.emailed),
      email_error: d.email_error ?? null,
    };
  }, []);

  const logout = useCallback(async () => {
    await fetch(`${API_BASE}/auth/logout`, { method: "POST", credentials: "include" });
    setUser(null);
  }, []);

  useEffect(() => {
    // eslint-disable-next-line react-hooks/set-state-in-effect -- muat sesi saat mount (fetch)
    refresh();
  }, [refresh]);

  useEffect(() => {
    let t: ReturnType<typeof setTimeout> | undefined;
    const onBalance = () => {
      clearTimeout(t);
      t = setTimeout(() => refresh(), 400);
    };
    window.addEventListener(BALANCE_EVENT, onBalance);
    return () => {
      clearTimeout(t);
      window.removeEventListener(BALANCE_EVENT, onBalance);
    };
  }, [refresh]);

  return (
    <AuthCtx.Provider
      value={{ loading, user, googleEnabled, adminEnabled, adminTotpRequired, emailEnabled, historyRetentionDays, maintenanceMode, tokenEnforcement, defaultToolCost, toolCosts, paymentInfo, packages, billing, refresh, adminLogin, changeAdminPassword, passwordLogin, resetPassword, logout }}
    >
      {children}
    </AuthCtx.Provider>
  );
}

export function useAuth(): AuthState {
  const ctx = useContext(AuthCtx);
  if (!ctx) throw new Error("useAuth harus di dalam AuthProvider");
  return ctx;
}

export function googleLoginUrl(): string {
  return `${API_BASE}/auth/google/login`;
}
