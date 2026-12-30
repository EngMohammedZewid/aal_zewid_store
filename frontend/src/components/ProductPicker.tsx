import { KeyboardEvent, useEffect, useId, useMemo, useRef, useState } from "react";
import { nameKey, ProductRecord } from "./ProductEditor";

const MAX_RESULTS = 50;

/** True when every typed word is in the product's name, SKU or category, in any order. */
export function matchesProduct(product: ProductRecord, query: string) {
  const text = nameKey(`${product.name} ${product.sku} ${product.category_name || ""}`);
  return nameKey(query).split(" ").every((word) => text.includes(word));
}

/** A product field that lists matches while the user types. */
export function ProductPicker({ label, products, value, onChange }: { label: string; products: ProductRecord[]; value: string; onChange: (productId: string) => void }) {
  // null means the list is closed and the field shows the chosen product.
  const [query, setQuery] = useState<string | null>(null);
  const [active, setActive] = useState(0);
  const input = useRef<HTMLInputElement>(null);
  const list = useRef<HTMLUListElement>(null);
  const listId = useId();
  const chosen = products.find((product) => String(product.id) === value);
  const open = query !== null;
  const matches = useMemo(() => (query === null ? [] : products.filter((product) => matchesProduct(product, query))), [products, query]);
  const shown = matches.slice(0, MAX_RESULTS);

  useEffect(() => {
    // Typing right after a choice replaces the name instead of adding to it.
    if (!open && document.activeElement === input.current) input.current?.select();
  }, [open, value]);

  useEffect(() => {
    if (open) list.current?.querySelector('[aria-selected="true"]')?.scrollIntoView({ block: "nearest" });
  }, [open, active]);

  function search(text: string) {
    setQuery(text);
    setActive(0);
  }

  function choose(product: ProductRecord) {
    setQuery(null);
    onChange(String(product.id));
  }

  function handleKey(event: KeyboardEvent) {
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      if (!open) search("");
      else setActive(Math.max(0, Math.min(shown.length - 1, active + (event.key === "ArrowDown" ? 1 : -1))));
    } else if (event.key === "Enter" && open) {
      event.preventDefault();
      if (shown[active]) choose(shown[active]);
    } else if (event.key === "Escape") {
      setQuery(null);
    }
  }

  return (
    <div className="product-picker">
      <label>{label}
        <input
          ref={input}
          type="text"
          role="combobox"
          autoComplete="off"
          aria-expanded={open}
          aria-controls={listId}
          aria-activedescendant={open && shown[active] ? `${listId}-${shown[active].id}` : undefined}
          placeholder={chosen ? chosen.name : "اكتب اسم المنتج أو SKU"}
          value={query ?? chosen?.name ?? ""}
          onFocus={() => search("")}
          onClick={() => { if (!open) search(""); }}
          onBlur={() => setQuery(null)}
          onChange={(event) => search(event.target.value)}
          onKeyDown={handleKey}
        />
      </label>
      {open && (
        <ul id={listId} ref={list} role="listbox" aria-label={label} onMouseDown={(event) => event.preventDefault()}>
          {shown.map((product, index) => (
            <li key={product.id} id={`${listId}-${product.id}`} role="option" aria-selected={index === active} onClick={() => choose(product)}>
              <span>{product.name}</span>
              <small>{product.sku} — المخزون: {product.inventory_authority === "decimal" ? product.on_hand_label : product.stock_quantity}</small>
            </li>
          ))}
          {matches.length === 0 && <li className="muted" role="presentation">لا توجد منتجات تطابق البحث.</li>}
          {matches.length > shown.length && <li className="muted" role="presentation">يوجد {matches.length - shown.length} منتج آخر. اكتب أكثر لتضييق النتائج.</li>}
        </ul>
      )}
    </div>
  );
}
