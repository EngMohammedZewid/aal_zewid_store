import { useCallback, useEffect, useState } from "react";
import { api } from "./api";

export type ShopSettings = {
  app_name: string;
  app_tagline: string;
  tax_percent: string;
  store_name: string;
  store_phone: string;
  store_address: string;
  receipt_footer: string;
  receipt_paper: "58" | "80" | "A5" | "A4";
  receipt_logo: "0" | "1";
};

/** Shop settings from the server. They are null until loaded, so no screen guesses a tax rate. */
export function useSettings() {
  const [settings, setSettings] = useState<ShopSettings | null>(null);
  const reload = useCallback(async () => {
    const next = await api<ShopSettings>("/api/settings");
    setSettings(next);
    return next;
  }, []);
  useEffect(() => { reload().catch(() => undefined); }, [reload]);
  return { settings, reload };
}
