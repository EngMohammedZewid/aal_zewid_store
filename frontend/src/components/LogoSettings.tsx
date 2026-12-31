import { ChangeEvent, useState } from "react";
import { api, ApiError } from "../api";
import { useBranding } from "../branding";

const MAX_SIDE = 480;
type Kind = "screen" | "print";

/** Any picture becomes a PNG small enough for the menu and sharp enough for the invoice. */
async function toPng(file: File): Promise<Blob> {
  const picture = await createImageBitmap(file);
  const scale = Math.min(1, MAX_SIDE / Math.max(picture.width, picture.height));
  const canvas = document.createElement("canvas");
  canvas.width = Math.max(1, Math.round(picture.width * scale));
  canvas.height = Math.max(1, Math.round(picture.height * scale));
  const context = canvas.getContext("2d")!;
  context.imageSmoothingQuality = "high";
  context.drawImage(picture, 0, 0, canvas.width, canvas.height);
  return new Promise((resolve, reject) => canvas.toBlob((blob) => (blob ? resolve(blob) : reject(new Error("empty picture"))), "image/png"));
}

export function LogoSettings() {
  const { branding } = useBranding();
  return (
    <section className="panel settings-form logo-settings">
      <h2>لوجو المحل</h2>
      <LogoPicker kind="screen" title="على الشاشة" logo={branding?.logo} empty="لسه مفيش لوجو." hint="بيظهر فوق القائمة وفي صفحة الدخول. بيتحفظ أول ما تختاره." />
      <LogoPicker kind="print" title="للطباعة (اختياري)" logo={branding?.print_logo} empty={branding?.logo ? "الفاتورة بتستخدم لوجو الشاشة." : "لسه مفيش لوجو."} hint="للفاتورة وتقرير الجلسة. اختار رسمة غامقة على خلفية بيضا، عشان الخلفية الغامقة بتسحب حبر كتير." />
    </section>
  );
}

function LogoPicker({ kind, title, logo, empty, hint }: { kind: Kind; title: string; logo?: string | null; empty: string; hint: string }) {
  const { reload } = useBranding();
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  async function run(action: () => Promise<unknown>) {
    setBusy(true);
    setError("");
    try {
      await action();
      await reload();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "تعذر قراءة الصورة. جرّب صورة PNG أو JPG.");
    } finally {
      setBusy(false);
    }
  }

  function choose(event: ChangeEvent<HTMLInputElement>) {
    const input = event.currentTarget;
    const file = input.files?.[0];
    if (!file) return;
    run(async () => {
      await api(`/api/branding/logo?kind=${kind}`, { method: "PUT", headers: { "Content-Type": "image/png" }, body: await toPng(file) });
    }).finally(() => { input.value = ""; });
  }

  return (
    <div className="logo-picker" role="group" aria-label={`لوجو ${title}`}>
      <h3>{title}</h3>
      {error && <div className="error" role="alert">{error}</div>}
      {logo ? <img src={logo} alt={`لوجو المحل ${title}`} /> : <p>{empty}</p>}
      <p className="hint">{hint}</p>
      <div className="actions">
        <label className={`btn btn-primary ${busy ? "is-busy" : ""}`}>
          {logo ? "تغيير اللوجو" : "اختيار صورة"}
          <input type="file" accept="image/png,image/jpeg,image/webp" aria-label={`صورة اللوجو ${title}`} disabled={busy} onChange={choose} />
        </label>
        {logo && <button className="btn btn-danger" type="button" disabled={busy} onClick={() => run(() => api(`/api/branding/logo?kind=${kind}`, { method: "DELETE" }))}>إزالة اللوجو</button>}
      </div>
    </div>
  );
}
