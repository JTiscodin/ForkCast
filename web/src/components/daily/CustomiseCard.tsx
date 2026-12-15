"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import { Loader2, Minus, Plus, ShoppingBasket, SlidersHorizontal } from "lucide-react";
import { toast } from "sonner";

import { api } from "@/lib/api";
import type { CardItem, MenuCard } from "@/lib/types";
import { cn } from "@/lib/utils";
import { focusRing } from "@/lib/design";
import { formatINR } from "@/components/dish/dish-helpers";

type Option = CardItem & { group?: string };

/** Swap a card's sides (anything the restaurant sells) and its Instamart add-on, or drop them. */
export function CustomiseCard({ userId, card, onSaved }: { userId: number; card: MenuCard; onSaved: () => void }) {
  const [open, setOpen] = useState(false);
  const [opts, setOpts] = useState<{ sides: Option[]; addons: Option[] } | null>(null);
  const [qty, setQty] = useState<Record<string, number>>({});
  const [addQty, setAddQty] = useState<Record<string, number>>({});
  const [saving, setSaving] = useState(false);
  const [q, setQ] = useState("");
  const trigger = useRef<HTMLButtonElement>(null);
  const panel = useRef<HTMLDivElement>(null);
  const moved = useRef(false); // not on mount: every card renders this button

  // the button and the panel replace each other: move focus with them so it isn't dropped on the page
  useEffect(() => {
    if (open) {
      moved.current = true;
      panel.current?.focus();
    } else if (moved.current) trigger.current?.focus();
  }, [open]);

  useEffect(() => {
    if (!open || opts) return;
    api
      .cardOptions(userId, card.id)
      .then(setOpts)
      .catch((e) => {
        toast.error(e instanceof Error ? e.message : "Couldn't load the options");
        setOpen(false);
      });
  }, [open, opts, userId, card.id]);

  function start() {
    setQty(Object.fromEntries(card.items.filter((i) => i.side).map((i) => [i.id, i.quantity ?? 1])));
    setAddQty(Object.fromEntries(card.items.filter((i) => i.addon).map((i) => [i.id, i.quantity ?? 1])));
    setQ("");
    setOpen(true);
  }

  const main = card.items.filter((i) => !i.side && !i.addon);
  const total = useMemo(() => {
    if (!opts) return card.price;
    const sides = opts.sides.reduce((t, o) => t + o.price * (qty[o.id] ?? 0), 0);
    const add = opts.addons.reduce((t, a) => t + a.price * (addQty[a.id] ?? 0), 0);
    return main.reduce((t, i) => t + i.price * (i.quantity ?? 1), 0) + sides + add;
  }, [opts, qty, addQty, main, card.price]);

  async function save() {
    if (!opts) return;
    setSaving(true);
    try {
      // Only listed items: a current side or add-on that's no longer offered isn't shown or
      // counted in the total, and sending it makes the server refuse every save.
      await api.editCard(userId, card.id, {
        sides: opts.sides.filter((o) => (qty[o.id] ?? 0) > 0).map((o) => ({ id: o.id, quantity: qty[o.id] })),
        addons: opts.addons.filter((a) => (addQty[a.id] ?? 0) > 0).map((a) => ({ id: a.id, quantity: addQty[a.id] })),
      });
      toast.success("Updated");
      setOpen(false);
      onSaved();
    } catch (e) {
      toast.error(e instanceof Error ? e.message : "Couldn't save");
    } finally {
      setSaving(false);
    }
  }

  if (!open) {
    return (
      <button ref={trigger} type="button" onClick={start} className={cn(focusRing, "inline-flex w-fit items-center gap-1.5 rounded-full text-xs font-bold text-brand-600 hover:underline dark:text-brand-400")}>
        <SlidersHorizontal className="size-3.5" aria-hidden /> Change sides and add-ons
      </button>
    );
  }

  const shown = (opts?.sides ?? []).filter((o) => !q || o.name.toLowerCase().includes(q.toLowerCase()) || (qty[o.id] ?? 0) > 0);
  const groups = [...new Set(shown.map((o) => o.group ?? "Sides"))];

  return (
    <div
      ref={panel}
      tabIndex={-1}
      role="group"
      aria-label="Change sides and add-ons"
      className={cn(focusRing, "flex flex-col gap-3 rounded-xl border border-brand-500/40 bg-brand-500/5 p-3 text-[13px]")}
    >
      {!opts ? (
        <p className="flex items-center gap-2 text-muted-foreground">
          <Loader2 className="size-4 animate-spin" aria-hidden /> Loading the menu…
          <button type="button" onClick={() => setOpen(false)} className={cn(focusRing, "ml-auto rounded-lg px-3 py-1.5 font-bold")}>
            Cancel
          </button>
        </p>
      ) : (
        <>
          {opts.sides.length > 8 && (
            <input
              value={q}
              onChange={(e) => setQ(e.target.value)}
              placeholder="Search this restaurant's menu"
              aria-label="Search sides"
              className="h-9 rounded-lg border border-border bg-card px-3 text-sm"
            />
          )}
          <div className="flex max-h-72 flex-col gap-3 overflow-y-auto pr-1">
            {groups.map((g) => (
              <fieldset key={g} className="flex flex-col gap-1">
                <legend className="mb-1 text-xs font-bold text-muted-foreground">{g}</legend>
                {shown
                  .filter((o) => (o.group ?? "Sides") === g)
                  .map((o) => (
                    <Stepper key={o.id} item={o} n={qty[o.id] ?? 0} set={(n) => setQty((x) => ({ ...x, [o.id]: n }))} />
                  ))}
              </fieldset>
            ))}
            {!opts.sides.length && <p className="text-muted-foreground">This restaurant has nothing else that fits your diet.</p>}

            <fieldset className="flex flex-col gap-1">
              <legend className="mb-1 flex items-center gap-1 text-xs font-bold text-muted-foreground">
                <ShoppingBasket className="size-3.5" aria-hidden /> From Instamart (add any, or none)
              </legend>
              {!opts.addons.length && <p className="text-muted-foreground">No Instamart add-ons fit this meal right now.</p>}
              {opts.addons.map((a) => (
                <Stepper
                  key={a.id}
                  item={a}
                  n={addQty[a.id] ?? 0}
                  sub={a.addon_reason ? `To ${a.addon_reason}` : undefined}
                  set={(n) => setAddQty((x) => ({ ...x, [a.id]: n }))}
                />
              ))}
            </fieldset>
          </div>
          <div className="flex items-center gap-2 border-t border-border pt-2">
            <span className="flex-1 font-bold tabular-nums">
              New total {formatINR(total)}
              {total >= 1000 && <span className="block text-xs font-semibold text-danger">Swiggy orders must stay under ₹1000</span>}
            </span>
            <button type="button" onClick={() => setOpen(false)} className={cn(focusRing, "rounded-lg px-3 py-1.5 font-bold text-muted-foreground")}>
              Cancel
            </button>
            <button
              type="button"
              disabled={saving || total >= 1000}
              onClick={save}
              className={cn(focusRing, "inline-flex items-center gap-1.5 rounded-lg bg-brand-500 px-3 py-1.5 font-extrabold text-white disabled:opacity-50")}
            >
              {saving && <Loader2 className="size-3.5 animate-spin" aria-hidden />} Save
            </button>
          </div>
        </>
      )}
    </div>
  );
}

function Stepper({ item, n, sub, set }: { item: Option; n: number; sub?: string; set: (n: number) => void }) {
  return (
    <div className={cn("flex items-center gap-2 rounded-lg px-2 py-1.5", n > 0 && "bg-card")}>
      <span className="min-w-0 flex-1">
        <span className="font-semibold">{item.name}</span>
        <span className="ml-1 text-muted-foreground tabular-nums">{formatINR(item.price)}</span>
        {sub && <span className="block text-xs text-muted-foreground">{sub}</span>}
      </span>
      <span className="flex shrink-0 items-center gap-1">
        {n > 0 && (
          <>
            <button type="button" aria-label={`One less ${item.name}`} onClick={() => set(n - 1)} className={cn(focusRing, "rounded-md border border-border p-1")}>
              <Minus className="size-3" aria-hidden />
            </button>
            <span className="w-4 text-center font-bold tabular-nums">{n}</span>
          </>
        )}
        <button
          type="button"
          aria-label={`Add ${item.name}`}
          disabled={n >= 6}
          onClick={() => set(n + 1)}
          className={cn(focusRing, "rounded-md border border-border p-1 disabled:opacity-40", n === 0 && "border-brand-500 text-brand-600 dark:text-brand-400")}
        >
          <Plus className="size-3" aria-hidden />
        </button>
      </span>
    </div>
  );
}
