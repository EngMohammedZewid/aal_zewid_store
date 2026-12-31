import { createContext, ReactNode, useCallback, useContext, useEffect, useState } from "react";
import { api } from "./api";

type Branding = { app_name: string; app_tagline: string };
const DEFAULT_BRANDING: Branding = { app_name: "إدارة المتجر", app_tagline: "نظام الإدارة الاحترافي" };
// Null until loaded, so the default name does not flash before the shop's own.
const BrandingContext = createContext<{ branding: Branding | null; reload: () => Promise<void> }>({ branding: null, reload: async () => undefined });

/** The program's name and tagline, shown in the menu, the sign-in page and the browser tab. */
export function BrandingProvider({ children }: { children: ReactNode }) {
  const [branding, setBranding] = useState<Branding | null>(null);
  const reload = useCallback(
    () => api<Branding>("/api/branding").then(setBranding, () => setBranding((current) => current || DEFAULT_BRANDING)),
    [],
  );
  useEffect(() => { reload(); }, [reload]);
  useEffect(() => { if (branding) document.title = branding.app_name; }, [branding]);
  return <BrandingContext.Provider value={{ branding, reload }}>{children}</BrandingContext.Provider>;
}

export function useBranding() {
  return useContext(BrandingContext);
}
