"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import gsap from "gsap";
import { useGSAP } from "@gsap/react";
import { AnimatePresence, motion } from "framer-motion";
import { toast } from "sonner";
import {
  Ban,
  CheckCircle2,
  ChevronRight,
  Clock,
  ExternalLink,
  CloudRain,
  CloudSun,
  Leaf,
  Loader2,
  MapPin,
  Send,
  Settings,
  ShieldAlert,
  ShoppingBasket,
  Snowflake,
  Star,
  Sun,
  ThumbsDown,
  ThumbsUp,
  ShoppingBag,
  Wallet,
  Zap,
  ChefHat,
  Paperclip,
  Plus,
  Sparkles,
  X,
} from "lucide-react";

import { api, ApiError } from "@/lib/api";
import { clearSession } from "@/lib/session";
import type {
  SwiggyAddress,
  CardItem,
  ChatAnswer,
  DailySlot,
  DietPlanProposal,
  MemoryBullet,
  MenuCard,
  OrderOutcome,
  TodayView as Today,
} from "@/lib/types";
import { cn } from "@/lib/utils";
import { focusRing, mealStyle } from "@/lib/design";
import { fadeUp, prefersReducedMotion } from "@/lib/motion";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Skeleton } from "@/components/ui/skeleton";
import { ThinkingOrb } from "thinking-orbs";
import { LottiePlayer } from "@/components/ui/LottiePlayer";
import { enablePush, msUntil, pushOn, remindersOn } from "@/lib/reminders";
import Image from "next/image";
import { TastePanel } from "./TastePanel";
import { CustomiseCard } from "./CustomiseCard";
import { BowlIllustration } from "@/components/ui/illustrations";
import { DishImage } from "@/components/dish/DishImage";
import { DietMarker } from "@/components/dish/DishCard";
import { formatINR } from "@/components/dish/dish-helpers";

gsap.registerPlugin(useGSAP);

const ROLE_LABEL: Record<MenuCard["role"], string> = {
  usual: "Your usual",
  gap: "Fixes your gap",
  new: "Try something new",
  budget: "Budget pick",
  chat: "From chat",
};
const ROLE_STYLE: Record<MenuCard["role"], { icon: typeof Star; cls: string }> =
  {
    usual: {
      icon: Star,
      cls: "bg-amber-100 text-amber-800 dark:bg-amber-400/15 dark:text-amber-300",
    },
    gap: {
      icon: Zap,
      cls: "bg-emerald-100 text-emerald-800 dark:bg-emerald-400/15 dark:text-emerald-300",
    },
    new: {
      icon: Sparkles,
      cls: "bg-violet-100 text-violet-800 dark:bg-violet-400/15 dark:text-violet-300",
    },
    budget: {
      icon: Wallet,
      cls: "bg-sky-100 text-sky-800 dark:bg-sky-400/15 dark:text-sky-300",
    },
    chat: {
      icon: Sparkles,
      cls: "bg-brand-500/10 text-brand-600 dark:text-brand-400",
    },
  };
const MACROS: { key: string; label: string; unit: string }[] = [
  { key: "kcal", label: "Energy", unit: "kcal" },
  { key: "protein", label: "Protein", unit: "g" },
  { key: "carbs", label: "Carbs", unit: "g" },
  { key: "fat", label: "Fat", unit: "g" },
  { key: "fibre", label: "Fibre", unit: "g" },
];
const MICROS = ["iron", "b12", "vitd", "calcium", "sodium", "sugar"];
const MICRO_LABEL: Record<string, string> = { b12: "B12", vitd: "Vitamin D" };
const MICRO_UNIT: Record<string, string> = {
  iron: "mg",
  b12: "µg",
  vitd: "µg",
  calcium: "mg",
  sodium: "mg",
  sugar: "g",
};
const LIMITS = new Set(["sodium", "sugar"]);
const DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];

/** "2026-12-24" -> "24 Dec" (local date, no time-zone shift) */
function dayMonth(iso: string) {
  const [y, m, d] = iso.split("-").map(Number);
  return new Date(y, m - 1, d).toLocaleDateString("en-IN", {
    day: "numeric",
    month: "short",
  });
}

function greeting(h: number) {
  return h < 12 ? "Good morning" : h < 17 ? "Good afternoon" : "Good evening";
}

/**
 * Service attribution required by the Swiggy builders brand guidelines: one badge
 * per service, visible from discovery through confirmation, exact spelling.
 * Compact size: logo 24px, text 14px, 8px gap and clear space, solid backing.
 */
const BRAND = {
  // shortcut: wordmark files, w = width at 24px high; the guidelines want Swiggy's square logos (w: 24), swap them in when downloaded
  food: { name: "Swiggy", src: "/brand/swiggy.png", w: 82 },
  instamart: { name: "Instamart", src: "/brand/instamart.png", w: 63 },
} as const;
type Platform = keyof typeof BRAND;
function PoweredBy({ platform }: { platform: Platform }) {
  const b = BRAND[platform];
  return (
    // wraps rather than clips: a card can be narrower than the badge
    <span className="inline-flex max-w-full flex-wrap items-center gap-2 rounded-lg bg-white p-2 text-sm font-semibold text-neutral-700">
      {/* decorative: the text beside it already names the service */}
      <Image src={b.src} alt="" width={b.w} height={24} className="h-6 w-auto" />
      Powered by {b.name}
    </span>
  );
}

/** Swiggy's rating mark: white star in a solid green circle. */
function RatingDot() {
  return (
    <span
      className="inline-flex size-[18px] shrink-0 items-center justify-center rounded-full bg-rating"
      aria-hidden
    >
      <Star className="size-2.5 fill-white text-white" strokeWidth={2.6} />
    </span>
  );
}

function Ring({
  value,
  target,
  label,
  unit,
}: {
  value: number;
  target: number;
  label: string;
  unit: string;
}) {
  const size = 52;
  const stroke = 5;
  const r = (size - stroke) / 2;
  const c = 2 * Math.PI * r;
  const pct = Math.min(1, value / Math.max(target, 1));
  return (
    <div className="flex flex-col items-center gap-1">
      <div className="relative" style={{ width: size, height: size }}>
        <svg width={size} height={size} className="-rotate-90" aria-hidden>
          <circle
            cx={size / 2}
            cy={size / 2}
            r={r}
            fill="none"
            strokeWidth={stroke}
            className="stroke-muted"
          />
          <motion.circle
            cx={size / 2}
            cy={size / 2}
            r={r}
            fill="none"
            strokeWidth={stroke}
            strokeLinecap="round"
            className="stroke-brand-500"
            strokeDasharray={c}
            initial={{ strokeDashoffset: c }}
            animate={{ strokeDashoffset: c * (1 - pct) }}
            transition={{ duration: 0.9, ease: [0.22, 1, 0.36, 1] }}
          />
        </svg>
        <span className="absolute inset-0 flex items-center justify-center text-xs font-extrabold tabular-nums">
          {Math.round(pct * 100)}%
        </span>
      </div>
      <span className="text-[11px] font-bold text-foreground/80">{label}</span>
      <span
        className="text-[11px] tabular-nums text-muted-foreground"
        aria-label={`${label} ${Math.round(value)} of ${Math.round(
          target
        )} ${unit}`}
      >
        {Math.round(value)}/{Math.round(target)}
        {unit === "g" ? "g" : ""}
      </span>
    </div>
  );
}

function MicroBar({
  k,
  value,
  target,
}: {
  k: string;
  value: number;
  target: number;
}) {
  const pct = Math.min(100, Math.round((value / Math.max(target, 1)) * 100));
  const over = LIMITS.has(k) && value > target;
  return (
    <div className="flex flex-col gap-1">
      <div className="flex justify-between text-xs">
        <span className="font-semibold capitalize">{MICRO_LABEL[k] ?? k}</span>
        <span className="tabular-nums text-muted-foreground">
          ~{Math.round(value)} / {Math.round(target)} {MICRO_UNIT[k] ?? ""}
        </span>
      </div>
      <div
        className="h-1.5 overflow-hidden rounded-full bg-muted"
        role="progressbar"
        aria-label={MICRO_LABEL[k] ?? k}
        aria-valuenow={pct}
        aria-valuemin={0}
        aria-valuemax={100}
      >
        <div
          className={cn(
            "h-full rounded-full transition-[width] duration-700",
            over ? "bg-danger" : "bg-brand-500"
          )}
          style={{ width: `${pct}%` }}
        />
      </div>
    </div>
  );
}

const CHECKOUT = {
  food: "https://www.swiggy.com/checkout",
  instamart: "https://www.swiggy.com/instamart",
};
// Swiggy's wording rule for cash-on-delivery orders: never cash-only, always offer the app too
const PAY =
  "pay on the Swiggy app any time till your order reaches you, or pay on delivery";

function MealCard({
  card,
  slotOrder,
  dryRun,
  addressLabel,
  userId,
  onOrder,
  onFeedback,
  onChanged,
}: {
  card: MenuCard;
  /** the meal's cart (dry run) or order, whichever card it was */
  slotOrder: DailySlot["ordered"];
  dryRun: boolean;
  addressLabel: string;
  userId: number;
  /** true: the price changed since the preview and nothing was ordered, so review again */
  onOrder: (c: MenuCard, addressId?: string, expectedTotal?: number) => Promise<boolean>;
  onFeedback: (c: MenuCard, type: string) => Promise<void>;
  onChanged: () => void;
}) {
  const [confirming, setConfirming] = useState(false);
  const [busy, setBusy] = useState(false);
  // live orders confirm against Swiggy's real cart: items, payable, address, payment
  const [summary, setSummary] = useState<OrderOutcome | null>(null);
  // where this order goes; empty = the saved default address
  const [addrs, setAddrs] = useState<SwiggyAddress[]>([]);
  const [addrId, setAddrId] = useState("");
  useEffect(() => {
    if (confirming && !addrs.length)
      api
        .addresses()
        .then((r) => setAddrs(r.addresses))
        .catch(() => {});
  }, [confirming, addrs.length]);
  const panelRef = useRef<HTMLDivElement>(null);
  const orderRef = useRef<HTMLButtonElement>(null);
  const moved = useRef(false); // not on mount: every card renders an order button
  // the order button and its panel replace each other: move focus with them so it isn't dropped on the page
  useEffect(() => {
    if (confirming) {
      moved.current = true;
      // chat's "Review order" opens a card that may be off screen
      panelRef.current?.scrollIntoView({
        block: "nearest",
        behavior: prefersReducedMotion() ? "auto" : "smooth",
      });
      panelRef.current?.querySelector("button")?.focus({ preventScroll: true });
    } else if (moved.current)
      // once ordered there is no order button: focus the card, whose status now says so
      (orderRef.current ?? document.getElementById(`card-${card.id}`))?.focus({ preventScroll: true });
  }, [confirming, card.id]);
  // the button is disabled while Swiggy answers, which drops focus: give it back for the next step
  useEffect(() => {
    if (confirming && !busy && document.activeElement === document.body)
      panelRef.current?.querySelector("button")?.focus({ preventScroll: true });
  }, [confirming, busy]);
  const total =summary?.orders.reduce(
    (t, o) => t + (o.status === "failed" ? 0 : o.amount),
    0
  );
  const main = card.items[0];
  const grocery = main.source === "instamart";
  const platforms = (["food", "instamart"] as const).filter((p) =>
    card.items.some((i) => i.source === p)
  );
  const sides = grocery ? [] : card.items.slice(1).filter((i) => !i.addon);
  const addons = card.items.filter((i) => i.addon);
  const title = grocery
    ? card.items
        .filter((i) => !i.addon)
        .map((i) => i.name)
        .join(" + ")
    : main.name;
  const rating = (main as CardItem & { rating?: number }).rating;
  const warnings = card.reasons.filter(
    (r) => r.startsWith("Above") || r.startsWith("Severe")
  );
  const why = card.reasons.find(
    (r) => !warnings.includes(r) && !r.startsWith("add ")
  );
  const veg = card.items.every((i) => i.veg);
  const role = ROLE_STYLE[card.role];
  // This card is the meal's cart/order; or another card of the meal was really ordered.
  const picked = slotOrder?.card_id === card.id;
  const placed = slotOrder?.status === "placed" || slotOrder?.status === "unknown";
  // a cart (dry run) can be swapped for another card or ordered for real; a placed order can't
  const canOrder = !placed && !(picked && dryRun);
  const badges = (
    <div className="flex flex-wrap gap-2">
      {platforms.map((p) => (
        <PoweredBy key={p} platform={p} />
      ))}
    </div>
  );
  return (
    <article
      id={`card-${card.id}`}
      tabIndex={-1}
      data-reveal
      className={cn(
        "group/meal flex h-full flex-col overflow-hidden rounded-2xl border border-border/60 bg-card shadow-soft transition-shadow hover:shadow-layered",
        picked && "border-rating ring-2 ring-rating",
        placed && !picked && "opacity-60"
      )}
    >
      {/* the photo carries the two things people scan for: rating and price */}
      <div className="relative aspect-[4/3] overflow-hidden bg-muted">
        <div className="absolute inset-0 transition-transform duration-500 ease-out group-hover/meal:scale-105">
          <DishImage
            src={main.image_url}
            alt={title}
            sizes="(min-width: 1280px) 280px, 50vw"
          />
        </div>
        <div
          aria-hidden
          className="absolute inset-x-0 bottom-0 h-2/5 bg-gradient-to-t from-black/70 to-transparent"
        />
        {typeof rating === "number" && !grocery && (
          <span className="absolute left-2.5 top-2.5 inline-flex items-center gap-1 rounded-full bg-white px-2 py-0.5 text-xs font-extrabold text-neutral-900 shadow-soft">
            <RatingDot /> {rating.toFixed(1)}
          </span>
        )}
        <p className="absolute bottom-2.5 right-3 font-heading text-2xl font-extrabold leading-none tracking-[-0.02em] text-white tabular-nums">
          {formatINR(card.price)}
        </p>
      </div>

      <div className="flex flex-1 flex-col gap-3 p-4">
        <div className="flex flex-col gap-1">
          <span
            className={cn(
              "mb-1 inline-flex w-fit items-center gap-1 rounded-full px-2 py-0.5 text-xs font-bold",
              role.cls
            )}
          >
            <role.icon className="size-3" aria-hidden /> {ROLE_LABEL[card.role]}
          </span>
          <h3 className="flex items-start gap-1.5 font-heading text-[17px] font-extrabold leading-snug tracking-[-0.01em]">
            <span className="mt-[5px] shrink-0">
              <DietMarker veg={veg} />
            </span>
            <span>{title}</span>
          </h3>
          <p className="text-sm leading-snug text-muted-foreground">
            {grocery ? "Instamart, delivered in minutes" : main.restaurant_name}
          </p>
        </div>

        {(sides.length > 0 || addons.length > 0) && (
          <ul
            className="flex flex-col divide-y divide-border/70 rounded-xl border border-border/70 text-[13px]"
            aria-label="Comes with"
          >
            {sides.map((s) => (
              <li key={s.id} className="flex items-center gap-2 px-3 py-2">
                <Plus
                  className="size-3.5 shrink-0 text-brand-500"
                  strokeWidth={3}
                  aria-hidden
                />
                <span className="min-w-0 flex-1 font-semibold">
                  {s.name}
                  {(s.quantity ?? 1) > 1 && (
                    <span className="font-normal text-muted-foreground">
                      {" "}
                      ×{s.quantity}
                    </span>
                  )}
                </span>
                <span className="shrink-0 tabular-nums text-muted-foreground">
                  {formatINR(s.price * (s.quantity ?? 1))}
                </span>
              </li>
            ))}
            {addons.map((addon) => (
              <li key={addon.id} className="flex items-center gap-2 px-3 py-2" title={addon.addon_reason}>
                <ShoppingBasket className="size-3.5 shrink-0 text-meal-snack" aria-hidden />
                <span className="min-w-0 flex-1 leading-tight">
                  <span className="block font-semibold">
                    {addon.name}
                    {(addon.quantity ?? 1) > 1 && <span className="font-normal text-muted-foreground"> ×{addon.quantity}</span>}
                  </span>
                  <span className="text-xs text-muted-foreground">
                    From Instamart
                    {addon.addon_reason ? `, to ${addon.addon_reason}` : ""}
                  </span>
                </span>
                <span className="shrink-0 tabular-nums text-muted-foreground">{formatINR(addon.price * (addon.quantity ?? 1))}</span>
              </li>
            ))}
          </ul>
        )}

        {/* not while ordering: the order would use the edited card, not the price just confirmed */}
        {!grocery && !picked && !placed && !confirming && (
          <CustomiseCard userId={userId} card={card} onSaved={onChanged} />
        )}
        {why && !why.startsWith("We'll ask") && (
          <p className="flex items-start gap-1.5 text-[13px] leading-snug text-muted-foreground">
            <Sparkles
              className="mt-0.5 size-3.5 shrink-0 text-brand-500"
              aria-hidden
            />
            {why}
          </p>
        )}
        {main.note && (
          <p
            className="inline-flex w-fit items-center gap-1 rounded-full bg-rating/10 px-2 py-0.5 text-xs font-bold text-rating"
            title={`Sent to the restaurant with your order: ${main.note}`}
          >
            <ChefHat className="size-3.5" aria-hidden /> We&apos;ll ask:{" "}
            {main.note}
          </p>
        )}
        {warnings.length > 0 && (
          <div className="flex flex-wrap gap-1.5">
            {warnings.map((w) => (
              <span
                key={w}
                title={w}
                className={cn(
                  "inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[11px] font-bold",
                  w.startsWith("Severe")
                    ? "bg-danger/10 text-danger"
                    : "bg-amber-100 text-amber-800 dark:bg-amber-400/15 dark:text-amber-300"
                )}
              >
                {w.startsWith("Severe") ? (
                  <ShieldAlert className="size-3" aria-hidden />
                ) : (
                  <Wallet className="size-3" aria-hidden />
                )}
                <span className="sr-only">{w}</span>
                <span aria-hidden>
                  {w.startsWith("Severe")
                    ? grocery
                      ? "Check label"
                      : "Confirm allergens"
                    : "Over today's cap"}
                </span>
              </span>
            ))}
          </div>
        )}

        {/* pushed to the bottom so nutrition, button and footer line up across a row of cards */}
        <div className="mt-auto flex flex-col gap-3 pt-1">
          <dl className="grid grid-cols-3 overflow-hidden rounded-xl bg-muted/60 text-center">
            {(
              [
                ["kcal", "kcal", ""],
                ["protein", "protein", "g"],
                ["carbs", "carbs", "g"],
              ] as const
            ).map(([k, label, unit]) => (
              <div key={k} className="flex flex-col py-1.5">
                {/* label first for screen readers, value shown on top */}
                <dt className="order-2 text-[11px] text-muted-foreground">
                  {label}
                </dt>
                <dd className="order-1 text-sm font-extrabold tabular-nums">
                  {Math.round(card.nutrients[k] ?? 0)}
                  {unit}
                </dd>
              </div>
            ))}
          </dl>
          <div>
            {confirming ? (
              // polite: the final price replaces the button's text, and must be heard before it's confirmed
              <div ref={panelRef} aria-live="polite" className="flex flex-col gap-2">
                <div className="flex gap-2">
                  <button
                    type="button"
                    disabled={busy}
                    onClick={async () => {
                      setBusy(true);
                      if (!dryRun && !summary) {
                        try {
                          const r = await api.orderCard(
                            userId,
                            card.id,
                            true,
                            addrId || undefined
                          );
                          // the first order is the meal; without it the server won't order the add-on either
                          if (r.orders[0].status === "failed")
                            toast.error(
                              `Swiggy can't take this order: ${r.orders[0].error ?? "try another pick"}`
                            );
                          else setSummary(r);
                        } catch (e) {
                          toast.error(
                            e instanceof Error
                              ? e.message
                              : "Couldn't get the price from Swiggy"
                          );
                        }
                        setBusy(false);
                        return;
                      }
                      const review = await onOrder(card, addrId || undefined, total);
                      setBusy(false);
                      setSummary(null); // back to "Get the final price"
                      if (!review) setConfirming(false);
                    }}
                    className={cn(
                      focusRing,
                      "flex flex-1 items-center justify-center gap-1.5 rounded-lg bg-rating px-3 py-2 text-sm font-extrabold uppercase tracking-wide text-white transition active:scale-95 disabled:opacity-80"
                    )}
                  >
                    {busy && (
                      <Loader2 className="size-4 animate-spin" aria-hidden />
                    )}
                    {busy
                      ? dryRun
                        ? "Adding to cart…"
                        : summary
                        ? "Placing order…"
                        : "Getting the final price…"
                      : total !== undefined
                      ? `Place order · ${formatINR(total)}`
                      : dryRun
                      ? `Add to cart · ${formatINR(card.price)}`
                      : "Get the final price"}
                  </button>
                  {!busy && (
                    <button
                      type="button"
                      onClick={() => {
                        setConfirming(false);
                        setSummary(null);
                      }}
                      className={cn(
                        focusRing,
                        "rounded-lg px-3 text-sm font-bold text-muted-foreground hover:text-foreground"
                      )}
                    >
                      Cancel
                    </button>
                  )}
                </div>
                {!summary ? (
                  badges
                ) : (
                  <ul
                    className="flex flex-col gap-2 rounded-lg bg-muted/60 p-2 text-xs"
                    aria-label="Order summary"
                  >
                    {main.note && (
                      <li className="text-rating">
                        Note to restaurant: {main.note}
                      </li>
                    )}
                    {summary.orders.map((o) => (
                      <li
                        key={o.platform}
                        className="flex flex-wrap items-center justify-between gap-2"
                      >
                        <span>
                          {o.platform === "food"
                            ? main.restaurant_name
                            : "Instamart"}
                        </span>
                        <span className="font-bold tabular-nums">
                          {o.status === "failed"
                            ? "unavailable"
                            : `${formatINR(o.amount)} to pay`}
                        </span>
                        <span className="basis-full">
                          <PoweredBy platform={o.platform} />
                        </span>
                      </li>
                    ))}
                  </ul>
                )}
                {addrs.length > 1 ? (
                  <label className="flex items-center gap-2 text-xs font-semibold">
                    <MapPin
                      className="size-3.5 shrink-0 text-brand-500"
                      aria-hidden
                    />
                    Deliver to
                    <select
                      value={addrId}
                      disabled={busy}
                      onChange={(e) => {
                        setAddrId(e.target.value);
                        setSummary(null);
                      }}
                      className="min-w-0 flex-1 rounded-lg border border-border bg-card px-2 py-1.5 text-xs"
                    >
                      <option value="">{addressLabel}</option>
                      {addrs.map((a) => (
                        <option key={a.id} value={a.id}>
                          {a.addressTag || a.addressCategory || "Address"}
                          {a.addressLine ? ` · ${a.addressLine}` : ""}
                        </option>
                      ))}
                    </select>
                  </label>
                ) : (
                  <p className="flex items-center gap-1.5 text-xs text-muted-foreground">
                    <MapPin className="size-3.5" aria-hidden /> Deliver to{" "}
                    {addressLabel}
                  </p>
                )}
                <p
                  className="text-[11px] leading-snug text-muted-foreground"
                  role="note"
                >
                  {dryRun
                    ? "Puts this in your Swiggy cart, replacing what's in it. Nothing is ordered until you check out on Swiggy, where delivery fee and taxes are added."
                    : `Places a real order. You can ${PAY}. It replaces what's in your Swiggy cart.`}
                </p>
              </div>
            ) : (
              <div className="flex flex-col gap-1.5">
                {picked && (
                  <p className="flex flex-wrap items-center justify-between gap-2 rounded-xl bg-rating/10 px-3 py-2 text-sm font-bold text-rating">
                    <span className="flex items-center gap-1.5">
                      <CheckCircle2 className="size-4" aria-hidden />
                      {slotOrder?.status === "unknown"
                        ? "Sent to Swiggy: check the Swiggy app to see if it went through"
                        : placed
                        ? "Ordered"
                        : "In your Swiggy cart"}
                    </span>
                    {/* the meal and an Instamart add-on are two carts, each with its own checkout */}
                    {!placed &&
                      platforms.map((p) => (
                        <a
                          key={p}
                          href={CHECKOUT[p]}
                          target="_blank"
                          rel="noopener noreferrer"
                          className={cn(
                            focusRing,
                            "inline-flex items-center gap-0.5 rounded text-xs font-extrabold underline-offset-2 hover:underline"
                          )}
                        >
                          Check out
                          {platforms.length > 1 && ` on ${BRAND[p].name}`}
                          <ExternalLink className="size-3" aria-hidden />
                          <span className="sr-only">(opens Swiggy)</span>
                        </a>
                      ))}
                  </p>
                )}
                {placed && !picked && (
                  <p className="rounded-xl bg-muted px-3 py-2 text-center text-xs font-semibold text-muted-foreground">
                    {slotOrder?.status === "unknown"
                      ? "Another pick for this meal was sent to Swiggy"
                      : "You ordered another pick for this meal"}
                  </p>
                )}
                {canOrder && (
                  <button
                    ref={orderRef}
                    type="button"
                    data-order // chat's "Review order" starts the order here
                    disabled={busy}
                    onClick={() => setConfirming(true)}
                    className={cn(
                      focusRing,
                      "flex w-full items-center justify-center gap-2 rounded-xl px-4 py-2.5 text-sm font-extrabold transition active:scale-[0.98] disabled:opacity-60",
                      // another card already fills the cart: switching is the quieter choice
                      slotOrder && dryRun
                        ? "border border-brand-500 text-brand-600 hover:bg-brand-500/10 dark:text-brand-400"
                        : "bg-brand-500 text-white hover:bg-brand-600"
                    )}
                  >
                    {busy ? (
                      <Loader2 className="size-4 animate-spin" aria-hidden />
                    ) : (
                      <ShoppingBag className="size-4" aria-hidden />
                    )}
                    {/* outside the order panel, busy means a feedback tap is saving (a swap can take a minute) */}
                    {busy
                      ? "Saving…"
                      : !dryRun
                      ? "Order now"
                      : slotOrder
                      ? "Swap into cart"
                      : "Add to cart"}
                  </button>
                )}
                <div className="flex flex-wrap items-center justify-between gap-x-2 gap-y-1.5">
                  {badges}
                  <div
                    role="group"
                    aria-label="Teach Forkcast"
                    className="flex"
                  >
                    {(
                      [
                        [
                          "up",
                          ThumbsUp,
                          "More like this",
                          "hover:bg-rating/10 hover:text-rating",
                        ],
                        [
                          "down",
                          ThumbsDown,
                          "Less like this",
                          "hover:bg-warning/10 hover:text-warning",
                        ],
                        [
                          "not_today",
                          Clock,
                          "Not today, swap it",
                          "hover:bg-muted hover:text-foreground",
                        ],
                        [
                          "never",
                          Ban,
                          "Never show this",
                          "hover:bg-danger/10 hover:text-danger",
                        ],
                      ] as const
                    )
                      // a meal with a cart or an order isn't rebuilt, so "swap it" would do nothing
                      .filter(([t]) => !(slotOrder && t === "not_today"))
                      .map(([t, Icon, label, hover]) => (
                      <button
                        key={t}
                        type="button"
                        aria-label={label}
                        title={label}
                        disabled={busy}
                        onClick={async () => {
                          setBusy(true);
                          await onFeedback(card, t);
                          setBusy(false);
                        }}
                        className={cn(
                          focusRing,
                          "inline-flex size-11 items-center justify-center rounded-lg text-muted-foreground transition active:scale-90 disabled:opacity-40",
                          hover
                        )}
                      >
                        <Icon className="size-4" aria-hidden />
                      </button>
                    ))}
                  </div>
                </div>
              </div>
            )}
          </div>
        </div>
      </div>
    </article>
  );
}

/** Post-meal rating (spec 1.7): 4-5 stars teach "more like this", 1-2 "less". */
function RateMeal({
  slot,
  onRate,
}: {
  slot: DailySlot;
  onRate: (cardId: number, stars: number) => Promise<boolean>;
}) {
  const cardId = slot.ordered!.card_id;
  // a cart is checked out on Swiggy by the user, and "unknown" may not have gone through: ask, don't assume
  const sure = slot.ordered!.status === "placed";
  const storeKey = `forkcast.rated.${cardId}`; // "forkcast." keys are cleared on sign-out; card ids can be reused after that
  const [done, setDone] = useState(() => {
    try {
      return localStorage.getItem(storeKey) === "1";
    } catch {
      return false;
    }
  });
  if (done) return null;
  const finish = () => {
    setDone(true);
    try {
      localStorage.setItem(storeKey, "1");
    } catch {
      /* rating still sent; only the reminder may reappear */
    }
  };
  const name =
    slot.cards.find((c) => c.id === cardId)?.items[0].name ?? "your meal";
  return (
    <div className="flex flex-wrap items-center gap-2 rounded-2xl bg-card p-3 text-sm shadow-soft">
      <span className="font-bold">
        {sure ? `How was ${name}?` : `Did you get ${name}? How was it?`}
      </span>
      <span className="flex" role="group" aria-label="Rate this meal">
        {[1, 2, 3, 4, 5].map((n) => (
          <button
            key={n}
            type="button"
            aria-label={`${n} star${n > 1 ? "s" : ""}`}
            onClick={async () => {
              if (await onRate(cardId, n)) finish(); // failed: keep asking
            }}
            className={cn(
              focusRing,
              "group/star rounded p-0.5 text-muted-foreground transition hover:text-rating active:scale-90"
            )}
          >
            <Star className="size-5 transition group-hover/star:fill-rating" />
          </button>
        ))}
      </span>
      {!sure && (
        <button
          type="button"
          onClick={finish}
          className={cn(
            focusRing,
            "rounded-lg px-2 py-1 text-xs font-bold text-muted-foreground hover:text-foreground"
          )}
        >
          Didn&apos;t get it
        </button>
      )}
    </div>
  );
}

function Nudge({
  slot,
  onLog,
}: {
  slot: DailySlot;
  onLog: (kind: string, text?: string) => Promise<void>;
}) {
  const [text, setText] = useState("");
  // the nudge stays up until today reloads: a second tap would log the meal twice
  const [busy, setBusy] = useState(false);
  const log = async (kind: string, t?: string) => {
    setBusy(true);
    await onLog(kind, t);
    setBusy(false);
  };
  return (
    <div className="flex flex-wrap items-center gap-2 rounded-2xl bg-card p-3 text-sm shadow-soft">
      <span className="font-bold">
        What did you have for {slot.slot === "snack" ? "your snack" : slot.slot}?
      </span>
      <Input
        aria-label="Dish name (optional)"
        placeholder="Dish (optional)"
        value={text}
        onChange={(e) => setText(e.target.value)}
        className="h-8 w-40"
      />
      <Button
        size="sm"
        variant="outline"
        disabled={busy}
        onClick={() => log("elsewhere", text)}
      >
        Ordered elsewhere
      </Button>
      <Button size="sm" variant="outline" disabled={busy} onClick={() => log("home", text)}>
        Ate at home
      </Button>
      <Button size="sm" variant="ghost" disabled={busy} onClick={() => log("skipped")}>
        Skipped
      </Button>
    </div>
  );
}

export function TodayView({
  userId,
  onEditProfile,
  onShowProfile,
  section = "today",
  addressLabel = "your saved Swiggy address",
}: {
  userId: number;
  onEditProfile: () => void;
  onShowProfile: () => void;
  section?: "today" | "you";
  addressLabel?: string;
}) {
  const [data, setData] = useState<Today | null>(null);
  const [memory, setMemory] = useState<{
    facts: string[];
    bullets: MemoryBullet[];
  }>({ facts: [], bullets: [] });
  const [chat, setChat] = useState<
    ({ role: "you" | "bot"; text: string } & Omit<ChatAnswer, "reply">)[]
  >([]);
  const [msg, setMsg] = useState("");
  const [thinking, setThinking] = useState(false);
  const [plan, setPlan] = useState<DietPlanProposal | null>(null);
  const [armLive, setArmLive] = useState(false);
  const [cartBar, setCartBar] = useState<{
    title: string;
    outcome: OrderOutcome;
  } | null>(null);
  const [due, setDue] = useState<DailySlot["slot"] | null>(null);
  const [loadFailed, setLoadFailed] = useState(false);
  const [busyLabel, setBusyLabel] = useState("Thinking…");
  const rootRef = useRef<HTMLDivElement>(null);

  // Meal-time reminder: when a meal's window opens, show a banner and (if allowed) a notification with its top pick.
  useEffect(() => {
    if (!data) return;
    const timers = data.slots
      .filter((s) => !s.ordered && s.cards.length)
      .map((s) => {
        const ms = msUntil(s.window[0]);
        if (ms === null) return 0;
        return window.setTimeout(() => {
          setDue(s.slot);
          if (!remindersOn() || pushOn()) return; // push already notifies from the server
          const top = s.cards[0];
          let n: Notification;
          try {
            n = new Notification(`${mealStyle(s.slot).label} time`, {
              body: `${top.items[0].name} · ${formatINR(
                top.price
              )}. Deliver to ${addressLabel}?`,
              tag: `forkcast-${s.slot}`,
              icon: "/brand/forkcast.png",
            });
          } catch {
            return; // Android Chrome only notifies from a service worker; the banner still shows
          }
          n.onclick = () => {
            window.focus();
            document
              .getElementById(`slot-${s.slot}`)
              ?.scrollIntoView({
                behavior: prefersReducedMotion() ? "auto" : "smooth",
              });
            n.close();
          };
        }, ms);
      });
    return () => timers.forEach((t) => t && clearTimeout(t));
  }, [data, addressLabel]);
  const chatEnd = useRef<HTMLDivElement>(null);
  const chatInput = useRef<HTMLInputElement>(null);
  const chatPanel = useRef<HTMLElement>(null);
  const [chatOpen, setChatOpen] = useState(false);
  const openedFrom = useRef<HTMLElement | null>(null);
  // dialog focus: into the message box on open, back to what opened it on close
  useEffect(() => {
    if (chatOpen) {
      openedFrom.current = document.activeElement as HTMLElement | null;
      chatInput.current?.focus();
    } else {
      openedFrom.current?.focus();
    }
  }, [chatOpen]);
  const [armDelete, setArmDelete] = useState(false);

  const loadSeq = useRef(0);
  const loadedOn = useRef(""); // the day these meals were loaded
  const load = useCallback(async () => {
    const seq = ++loadSeq.current;
    try {
      const [t, m] = await Promise.all([api.today(userId), api.memory(userId)]);
      if (seq !== loadSeq.current) return;
      loadedOn.current = new Date().toDateString();
      setData(t);
      setMemory(m);
      setLoadFailed(false);
    } catch (e) {
      if (seq !== loadSeq.current) return;
      setLoadFailed(true);
      toast.error(e instanceof Error ? e.message : "Couldn't load today");
    }
  }, [userId]);

  useEffect(() => {
    load();
    // a tab left open overnight would still offer yesterday's meals to order
    const onVisible = () => {
      if (document.hidden || !loadedOn.current || loadedOn.current === new Date().toDateString()) return;
      loadedOn.current = "";
      setData(null);
      load();
    };
    document.addEventListener("visibilitychange", onVisible);
    return () => document.removeEventListener("visibilitychange", onVisible);
  }, [load]);

  // a reminder opens /#slot-<meal>; the browser's own jump to it ran before the meals were on the page
  const jumped = useRef(false);
  useEffect(() => {
    if (!data || jumped.current) return;
    jumped.current = true;
    document.getElementById(window.location.hash.slice(1))?.scrollIntoView({
      behavior: prefersReducedMotion() ? "auto" : "smooth",
    });
  }, [data]);

  // the server's push key can change (a reset disk makes a new one): renew this browser's subscription each visit
  useEffect(() => {
    if (remindersOn() && pushOn()) enablePush(userId).catch(() => {});
  }, [userId]);

  useEffect(() => {
    chatEnd.current?.scrollIntoView({
      behavior: prefersReducedMotion() ? "auto" : "smooth",
      block: "nearest",
    });
    // a tapped suggestion or "Add" disappears or is disabled: without this, focus (and Esc) leaves the dialog
    if (chatOpen && document.activeElement === document.body)
      chatPanel.current?.focus();
  }, [chat, thinking, plan, chatOpen]);

  useEffect(() => {
    if (!cartBar) return;
    const t = setTimeout(() => setCartBar(null), 10000);
    return () => clearTimeout(t);
  }, [cartBar]);

  // One gentle entrance per day's data; no ambient loops (they read as noise).
  useGSAP(
    () => {
      if (data) fadeUp("[data-reveal]", { y: 12, stagger: 0.035 });
    },
    { scope: rootRef, dependencies: [data?.date] }
  );

  async function order(card: MenuCard, addressId?: string, expectedTotal?: number) {
    try {
      const r = await api.orderCard(userId, card.id, false, addressId, expectedTotal);
      const failed = r.orders.filter((o) => o.status === "failed");
      // show the new cart/order on the cards now: the card's busy state ends when this returns,
      // and waiting for load() left every card of the meal on "Add to cart" in between.
      // today() reports the meal's newest non-failed record, which is the last one here.
      const ok = r.orders.findLast((o) => o.status !== "failed");
      if (ok)
        setData(
          (d) =>
            d && {
              ...d,
              slots: d.slots.map((s) =>
                s.cards.some((c) => c.id === card.id)
                  ? {
                      ...s,
                      ordered: {
                        card_id: card.id,
                        status: ok.status,
                        platform: ok.platform,
                      },
                    }
                  : s
              ),
            }
        );
      for (const o of failed) {
        toast.error(
          `${o.platform === "food" ? "Restaurant" : "Instamart"}: ${
            r.mode === "dry_run"
              ? "couldn't add to your Swiggy cart"
              : "order not placed"
          }. ${o.error ?? ""}`,
          {
            action: o.fallback_url
              ? {
                  label: "Open Swiggy",
                  onClick: () => window.open(o.fallback_url!, "_blank", "noopener"),
                }
              : undefined,
          }
        );
      }
      // a timeout after sending: it may have gone through, so no "placed" bar and no retry button
      if (r.orders.some((o) => o.status === "unknown"))
        toast.warning(
          "Sent to Swiggy: check the Swiggy app to see if it went through"
        );
      else if (failed.length < r.orders.length)
        setCartBar({ title: card.items[0].name, outcome: r });
      load();
      return !ok && failed.some((o) => o.error?.startsWith("The total changed"));
    } catch (e) {
      // no answer: a real order may still have gone through, so never say "try again"
      if (e instanceof ApiError && (e.status === 0 || e.status >= 500) && data?.profile.mode === "live")
        toast.warning(
          "We couldn't confirm this order: check the Swiggy app to see if your order went through before ordering again"
        );
      else toast.error(e instanceof Error ? e.message : "Order failed");
      load();
      return false;
    }
  }

  async function feedback(card: MenuCard, type: string) {
    try {
      await api.feedback(userId, card.id, type);
      const dish = card.items[0].name;
      if (type === "never" || type === "not_today") {
        await api.regenerate(
          userId,
          data?.slots.find((s) => s.cards.some((c) => c.id === card.id))?.slot
        );
      }
      toast.success(
        {
          up: `Got it, more like ${dish}`,
          down: `Got it, less like ${dish}`,
          not_today: `Swapped ${dish} out for today`,
          never: `${dish} won't be shown again`,
        }[type] ?? "Noted",
        type === "up" || type === "down"
          ? {
              description: "See it under You",
              action: { label: "Open", onClick: onShowProfile },
            }
          : undefined
      );
      await load(); // the card stays busy until its replacement is on screen
    } catch (e) {
      toast.error(e instanceof Error ? e.message : "Couldn't save");
    }
  }

  async function rate(cardId: number, stars: number) {
    try {
      await api.feedback(userId, cardId, "rating", stars);
      toast.success(
        stars >= 4
          ? "Thanks! We'll suggest more like this"
          : stars <= 2
          ? "Noted, we'll steer away from it"
          : "Thanks for rating"
      );
      load();
      return true;
    } catch (e) {
      toast.error(e instanceof Error ? e.message : "Couldn't save rating");
      return false;
    }
  }

  async function logMeal(slot: string, kind: string, text = "") {
    try {
      await api.logMeal(userId, slot, kind, text);
      toast.success("Logged");
      await load();
    } catch (e) {
      toast.error(e instanceof Error ? e.message : "Couldn't log that");
    }
  }

  async function send(text?: string) {
    const m = (text ?? msg).trim();
    if (!m || thinking) return;
    setMsg("");
    setChat((c) => [...c, { role: "you", text: m }]);
    setBusyLabel(/\b(?:in|near|at|around)\s+\S/i.test(m) ? "Looking it up…" : "Thinking…");
    setThinking(true);
    try {
      const { reply, ...found } = await api.agent(userId, m);
      setChat((c) => [...c, { role: "bot", text: reply, ...found }]);
      load();
    } catch (e) {
      setChat((c) => [
        ...c,
        {
          role: "bot",
          text: e instanceof Error ? e.message : "Something went wrong",
        },
      ]);
    } finally {
      setThinking(false);
    }
  }

  // Chat's "Review order": the card's own order button takes over (preview or Add to cart, then the user's tap)
  function reviewOrder(id: number) {
    const card = document.getElementById(`card-${id}`);
    const start = card?.querySelector<HTMLButtonElement>("[data-order]:not(:disabled)");
    setChatOpen(false);
    // already ordered or in the cart: just show it, its status says so
    if (!start)
      return card?.scrollIntoView({
        behavior: prefersReducedMotion() ? "auto" : "smooth",
        block: "center",
      });
    openedFrom.current = null; // focus goes to the card's order panel, not back to the chat's opener
    start.click(); // opens the confirm step; nothing is ordered from chat
  }

  // Diet plan upload: read it, show what was understood in chat, change nothing until confirmed
  async function uploadPlan(file?: File) {
    if (!file) return;
    if (file.size > 5 * 1024 * 1024)
      return void toast.error("The file must be under 5 MB");
    setChatOpen(true);
    setPlan(null);
    setChat((c) => [...c, { role: "you", text: `Uploaded ${file.name}` }]);
    setBusyLabel("Reading your diet plan…");
    setThinking(true);
    try {
      const data = await new Promise<string>((resolve, reject) => {
        const r = new FileReader();
        r.onload = () => resolve(String(r.result).split(",")[1] ?? "");
        r.onerror = () => reject(new Error("Couldn't read that file"));
        r.readAsDataURL(file);
      });
      setPlan(
        (await api.readDietPlan(userId, file.type || "text/plain", data))
          .proposal
      );
    } catch (e) {
      setChat((c) => [
        ...c,
        {
          role: "bot",
          text: e instanceof Error ? e.message : "Couldn't read that file",
        },
      ]);
    } finally {
      setThinking(false);
    }
  }

  async function applyPlan() {
    if (!plan) return;
    setBusyLabel("Applying your plan…");
    setThinking(true);
    try {
      await api.applyDietPlan(userId, plan);
      setPlan(null);
      setChat((c) => [
        ...c,
        {
          role: "bot",
          text: "Done. Your preferences follow the plan now, and I'm rebuilding today's meals around it.",
        },
      ]);
      await load();
    } catch (e) {
      toast.error(e instanceof Error ? e.message : "Couldn't apply the plan");
    } finally {
      setThinking(false);
    }
  }

  async function setMode(next: "live" | "dry_run") {
    setArmLive(false);
    try {
      await api.saveDailyProfile(userId, { mode: next });
      toast(
        next === "live"
          ? `Real orders on: you confirm each one, then ${PAY}`
          : "Cart only: Forkcast fills your Swiggy cart and you check out"
      );
      load();
    } catch (e) {
      toast.error(e instanceof Error ? e.message : "Couldn't change that");
    }
  }

  async function editMemory(
    b: MemoryBullet,
    change: { delete?: boolean; weight?: number }
  ) {
    try {
      setMemory(
        await api.editMemory(userId, {
          dimension: b.dimension,
          key: b.key,
          ...change,
        })
      );
      load();
    } catch (e) {
      toast.error(e instanceof Error ? e.message : "Couldn't save that change");
    }
  }

  if (!data && loadFailed) {
    return (
      <div className="mx-auto flex w-full max-w-md flex-col items-center gap-3 px-4 py-24 text-center">
        <BowlIllustration className="size-24" />
        <p className="font-heading text-lg font-extrabold">
          Couldn&apos;t load today&apos;s meals
        </p>
        <p className="text-sm text-muted-foreground">
          Forkcast or Swiggy didn&apos;t answer. Check your connection and try
          again.
        </p>
        <Button
          onClick={() => {
            setLoadFailed(false);
            load();
          }}
        >
          Try again
        </Button>
      </div>
    );
  }

  if (!data) {
    // Swiggy-style shimmer of the real layout, not a spinner
    return (
      <div
        className="mx-auto grid w-full max-w-[1680px] gap-6 px-4 py-6 lg:grid-cols-[1fr_340px] lg:px-8 2xl:grid-cols-[1fr_380px] 2xl:gap-8"
        aria-busy="true"
      >
        <div className="flex flex-col gap-6">
          <div
            className="flex items-center gap-3 rounded-2xl bg-card p-4 shadow-soft"
            aria-hidden
          >
            <ThinkingOrb state="composing" size={64} color="#FF7A3D" />
            <div>
              <p className="font-extrabold">
                Picking today&apos;s meals from restaurants near you
              </p>
              <p className="text-sm text-muted-foreground">
                The first plan reads menus from Swiggy and can take two to three
                minutes. After that it opens instantly.
              </p>
            </div>
          </div>
          <p className="sr-only" role="status">
            Finding meals near you on Swiggy
          </p>
          <Skeleton className="h-16 w-2/3 rounded-xl" />
          <div className="flex gap-6">
            {[0, 1, 2, 3].map((i) => (
              <Skeleton key={i} className="size-24 rounded-full" />
            ))}
          </div>
          <div className="grid gap-5 sm:grid-cols-2 xl:grid-cols-4">
            {[0, 1, 2, 3].map((i) => (
              <div key={i} className="flex flex-col gap-2">
                <Skeleton className="aspect-[4/3] rounded-2xl" />
                <Skeleton className="h-4 w-3/4" />
                <Skeleton className="h-4 w-1/2" />
              </div>
            ))}
          </div>
        </div>
        <Skeleton className="hidden h-96 rounded-2xl lg:block" />
      </div>
    );
  }

  const n = data.nutrition;
  const now = new Date();
  const hhmm = now.toTimeString().slice(0, 5);
  const currentSlot = data.slots.find(
    (s) => s.window[0] <= hhmm && hhmm <= s.window[1]
  )?.slot;
  const upcoming =
    currentSlot ?? data.slots.find((s) => s.window[0] > hhmm)?.slot;
  const overrides = Object.entries(data.profile.weekday_overrides);
  const WeatherIcon = data.weather.rain
    ? CloudRain
    : data.weather.hot
    ? Sun
    : data.season === "winter"
    ? Snowflake
    : CloudSun;
  const live = data.profile.mode === "live";

  const info: { icon: React.ReactNode; label: string; value: string }[] = [
    {
      icon: <Wallet className="size-4 text-brand-500" />,
      label: "Today's budget",
      value:
        data.budget.remaining < 0
          ? `${formatINR(-data.budget.remaining)} over budget until ${dayMonth(data.budget.cycle_end)}`
          : `${formatINR(data.budget.daily_cap)} · ${formatINR(
              data.budget.remaining
            )} left until ${dayMonth(data.budget.cycle_end)}`,
    },
    {
      icon: <Zap className="size-4 text-rating" />,
      label: "Protein so far",
      value: `${Math.round(n.today.protein ?? 0)} of ${Math.round(
        n.targets.protein
      )}g`,
    },
    {
      icon: <Leaf className="size-4 text-diet-veg" />,
      label: "Diet today",
      value: (() => {
        const cap = (d: string) =>
          d === "nonveg" ? "Non-veg" : d[0].toUpperCase() + d.slice(1);
        const todayIdx = (now.getDay() + 6) % 7; // JS Sunday=0 -> Mon=0 like the backend
        const todayRule = data.profile.weekday_overrides[String(todayIdx)];
        if (todayRule) return `${cap(data.diet)} · your ${DAYS[todayIdx]} rule`;
        const others = overrides
          .map(([d, v]) => `${DAYS[+d]}: ${cap(v)}`)
          .join(", ");
        return `${cap(data.diet)}${others ? ` · ${others}` : ""}`;
      })(),
    },
    {
      icon: <WeatherIcon className="size-4 text-meal-dinner" />,
      label: "Weather",
      value: `${
        data.weather.rain
          ? "Rainy"
          : data.weather.hot
          ? "Hot"
          : data.season[0].toUpperCase() + data.season.slice(1)
      }${data.profile.city ? ` in ${data.profile.city}` : ""}`,
    },
  ];

  // only the newest result list can "add N": the server resolves N against the latest search
  const lastResults = chat.findLastIndex((m) => !!m.results?.length);
  const liked = memory.bullets.filter(
    (b) => !b.blocked && b.weight > 0 && b.dimension === "dish"
  );
  const deleteAccount = (
    <div className="text-sm">
      {armDelete ? (
        <span className="flex flex-wrap items-center gap-2">
          <span className="font-bold text-danger">
            Erase everything Forkcast stores about you?
          </span>
          <button
            type="button"
            onClick={async () => {
              try {
                await api.deleteAccount(userId);
                clearSession();
                window.location.reload();
              } catch (e) {
                toast.error(
                  e instanceof Error ? e.message : "Couldn't delete your data"
                );
              }
            }}
            className={cn(
              focusRing,
              "rounded-full bg-danger px-2.5 py-1 font-bold text-white"
            )}
          >
            Delete my data
          </button>
          <button
            type="button"
            autoFocus // the link it replaces had focus; Cancel is the safe choice
            onClick={() => setArmDelete(false)}
            className={cn(
              focusRing,
              "rounded-full px-2 py-1 text-muted-foreground hover:text-foreground"
            )}
          >
            Cancel
          </button>
        </span>
      ) : (
        <button
          type="button"
          onClick={() => setArmDelete(true)}
          className={cn(
            focusRing,
            "rounded text-muted-foreground underline-offset-2 hover:text-danger hover:underline"
          )}
        >
          Delete my account and data
        </button>
      )}
    </div>
  );

  if (section === "you") {
    return (
      <div className="mx-auto flex w-full max-w-5xl flex-col gap-6 px-4 py-6 lg:px-6">
        <header className="flex flex-wrap items-end justify-between gap-3">
          <div>
            <h1 className="font-heading text-[28px] font-extrabold leading-tight tracking-[-0.03em] sm:text-[32px]">
              What Forkcast knows about you
            </h1>
            <p className="mt-1 max-w-xl text-sm text-muted-foreground">
              Every pick is shaped by this page. Fix anything that looks wrong
              and tomorrow&apos;s plan changes with it.
            </p>
          </div>
          <Button variant="outline" onClick={onEditProfile}>
            <Settings /> Diet, allergies and budget
          </Button>
        </header>
        <section className="rounded-2xl bg-card p-5 shadow-soft">
          <TastePanel
            wide
            facts={memory.facts}
            bullets={memory.bullets}
            onEdit={editMemory}
          />
        </section>
        <section className="flex flex-col gap-2 rounded-2xl bg-card p-5 shadow-soft">
          <h2 className="font-heading text-lg font-extrabold">Your data</h2>
          <p className="max-w-xl text-sm text-muted-foreground">
            Forkcast stores your preferences, the plans it showed you and what
            you ordered through it. Deleting your account erases all of it. Your
            Swiggy account and its orders are not affected.
          </p>
          {deleteAccount}
        </section>
      </div>
    );
  }

  return (
    <div
      ref={rootRef}
      className="mx-auto grid w-full max-w-[1680px] gap-8 px-4 py-6 lg:grid-cols-[1fr_340px] lg:px-8 2xl:grid-cols-[1fr_380px]"
    >
      <main className="flex min-w-0 flex-col gap-8">
        {/* Hero: navy banner with an orange corner; greeting, controls and the ask bar live in it */}
        <div
          data-reveal
          className="relative flex flex-col gap-5 overflow-hidden rounded-2xl bg-[#03081F] p-5 text-white sm:p-8"
        >
          <span
            aria-hidden
            className="pointer-events-none absolute -right-24 -top-28 size-72 rounded-full bg-brand-500"
          />
          <span
            aria-hidden
            className="pointer-events-none absolute -bottom-32 right-24 size-56 rounded-full bg-brand-500/15"
          />
          <header className="relative flex flex-wrap items-end justify-between gap-4">
            <div className="min-w-0">
              <p className="flex items-center gap-1 text-sm font-semibold text-white/70">
                {greeting(now.getHours())}
                {data.profile.city && (
                  <>
                    <span aria-hidden>·</span>
                    <MapPin className="size-3.5" aria-hidden />
                    {data.profile.city}
                  </>
                )}
              </p>
              <h1 className="text-[28px] font-extrabold leading-tight tracking-[-0.03em] sm:text-[32px]">
                {upcoming === "snack"
                  ? "What's your snack today?"
                  : upcoming
                  ? `What's for ${mealStyle(
                      upcoming
                    ).label.toLowerCase()} today?`
                  : "That's a wrap for today"}
              </h1>
            </div>
            <div className="flex items-center gap-2">
              {/* Going live spends real money: it takes a second, explicit tap */}
              {armLive ? (
                <span className="flex items-center gap-1 rounded-full bg-card p-1 text-xs font-bold text-foreground shadow-soft">
                  <span className="px-2 text-danger">
                    Place real orders you pay for?
                  </span>
                  <button
                    type="button"
                    onClick={() => setMode("live")}
                    className={cn(
                      focusRing,
                      "rounded-full bg-danger px-2.5 py-1 text-white"
                    )}
                  >
                    Turn on
                  </button>
                  <button
                    type="button"
                    autoFocus // the switch it replaces had focus; Cancel is the safe choice
                    onClick={() => setArmLive(false)}
                    className={cn(
                      focusRing,
                      "rounded-full px-2.5 py-1 text-muted-foreground hover:text-foreground"
                    )}
                  >
                    Cancel
                  </button>
                </span>
              ) : (
                <button
                  type="button"
                  role="switch"
                  aria-checked={live}
                  aria-label="Place real orders"
                  title={
                    live
                      ? "Forkcast places real orders"
                      : "Forkcast only fills your Swiggy cart; you check out"
                  }
                  onClick={() => (live ? setMode("dry_run") : setArmLive(true))}
                  className={cn(
                    focusRing,
                    "flex items-center gap-2 rounded-full bg-card py-1 pl-3 pr-1 text-xs font-bold text-foreground shadow-soft"
                  )}
                >
                  <span
                    className={live ? "text-danger" : "text-muted-foreground"}
                  >
                    {live ? "Real orders" : "Cart only"}
                  </span>
                  <span
                    className={cn(
                      "relative h-5 w-9 rounded-full transition-colors",
                      live ? "bg-danger" : "bg-muted"
                    )}
                  >
                    <span
                      className={cn(
                        "absolute top-0.5 size-4 rounded-full bg-white shadow transition-[left]",
                        live ? "left-[18px]" : "left-0.5"
                      )}
                    />
                  </span>
                </button>
              )}
              <button
                type="button"
                aria-label="Edit preferences"
                onClick={onEditProfile}
                className={cn(
                  focusRing,
                  "rounded-full bg-card p-2 text-foreground shadow-soft transition hover:bg-muted"
                )}
              >
                <Settings className="size-4" />
              </button>
            </div>
          </header>

          {/* Ask bar: chat is the fastest way to bend today's plan, so it sits up top */}
          <form
            onSubmit={(e) => {
              e.preventDefault();
              const v = (
                e.currentTarget.elements.namedItem("ask") as HTMLInputElement
              ).value.trim();
              setChatOpen(true);
              if (v) {
                // a reply is still coming: keep the text in the chat box instead of dropping it
                if (thinking) setMsg(v);
                else send(v);
                e.currentTarget.reset();
              }
            }}
            className="relative flex items-center gap-2 rounded-full bg-card p-1.5 pl-5 text-foreground shadow-layered transition focus-within:ring-2 focus-within:ring-brand-500"
          >
            <ThinkingOrb
              state="breathing"
              size={20}
              color="#FF7A3D"
              dotSize={1.5}
              aria-hidden
              className="shrink-0"
            />
            <input
              name="ask"
              aria-label="Ask Forkcast"
              placeholder="Ask Forkcast anything about today's meals"
              className="min-w-0 flex-1 bg-transparent py-2 text-[15px] outline-none placeholder:text-muted-foreground"
            />
            <label
              title="Upload your diet plan (photo, PDF or text)"
              className={cn(
                "flex shrink-0 cursor-pointer items-center gap-1.5 rounded-full border border-border px-3 py-2 text-sm font-bold text-foreground/80 transition hover:border-brand-500 hover:text-brand-600 focus-within:outline-2 focus-within:outline-offset-2 focus-within:outline-brand-500",
                ""
              )}
            >
              <Paperclip className="size-4" aria-hidden />
              <span className="hidden sm:inline">Diet plan</span>
              <input
                type="file"
                accept="image/png,image/jpeg,image/webp,application/pdf,text/plain"
                className="sr-only"
                aria-label="Upload your diet plan"
                onChange={(e) => {
                  uploadPlan(e.target.files?.[0]);
                  e.target.value = "";
                }}
              />
            </label>
            <button
              type="submit"
              className={cn(
                focusRing,
                "shrink-0 rounded-full bg-brand-500 px-6 py-2 text-sm font-extrabold text-white transition hover:bg-brand-600 active:scale-95"
              )}
            >
              Ask
            </button>
          </form>
        </div>

        {/* "What's on your mind?"-style slot row: round dish photos, jump to the slot */}
        <nav
          data-reveal
          aria-label="Meals today"
          className="grid grid-cols-2 gap-3 sm:grid-cols-4"
        >
          {data.slots.map((s) => {
            const img = s.cards[0]?.items[0];
            const now_ = s.slot === currentSlot;
            return (
              <a
                key={s.slot}
                href={`#slot-${s.slot}`}
                className={cn(
                  focusRing,
                  "group/chip flex min-w-0 flex-col overflow-hidden rounded-2xl shadow-soft ring-offset-2 ring-offset-background transition hover:-translate-y-0.5 hover:shadow-layered",
                  now_
                    ? "ring-[3px] ring-brand-500"
                    : s.ordered
                    ? "ring-[3px] ring-rating"
                    : ""
                )}
              >
                <span className="relative block h-24 overflow-hidden bg-muted sm:h-28">
                  {img ? (
                    <DishImage src={img.image_url} alt="" sizes="96px" />
                  ) : (
                    <BowlIllustration className="size-full p-4" />
                  )}
                  {s.ordered && (
                    <span className="absolute inset-0 flex items-center justify-center bg-black/40">
                      <CheckCircle2 className="size-7 text-white" aria-hidden />
                    </span>
                  )}
                </span>
                <span className="bg-[#03081F] px-3 py-2 leading-tight">
                  <span className="block text-sm font-extrabold text-brand-400">
                    {mealStyle(s.slot).label}
                  </span>
                  <span className="block text-xs text-white/75">
                    {now_
                      ? "Now"
                      : s.ordered
                      ? s.ordered.status === "dry_run"
                        ? "In your cart"
                        : s.ordered.status === "unknown"
                        ? "Sent to Swiggy"
                        : "Ordered"
                      : `${s.window[0]}–${s.window[1]}`}
                  </span>
                </span>
              </a>
            );
          })}
        </nav>

        <section
          data-reveal
          aria-label="Today at a glance"
          className="grid grid-cols-1 gap-x-6 gap-y-3 rounded-2xl bg-card p-4 shadow-soft sm:grid-cols-2"
        >
          {info.map((i) => (
            <div key={i.label} className="flex min-w-0 items-center gap-3">
              <span className="flex size-9 shrink-0 items-center justify-center rounded-full bg-muted">
                {i.icon}
              </span>
              <span className="min-w-0">
                <span className="block text-xs font-semibold text-muted-foreground">
                  {i.label}
                </span>
                <span className="block text-sm font-extrabold">{i.value}</span>
              </span>
            </div>
          ))}
        </section>

        {(() => {
          const s = data.slots.find(
            (x) => x.slot === due && !x.ordered && x.cards.length
          );
          if (!s) return null;
          const top = s.cards[0];
          return (
            <div
              role="status"
              className="flex flex-wrap items-center gap-3 rounded-2xl border-2 border-brand-500/40 bg-brand-500/10 p-4"
            >
              <Clock className="size-5 shrink-0 text-brand-500" aria-hidden />
              <p className="min-w-0 flex-1 text-sm">
                <span className="font-extrabold">
                  {mealStyle(s.slot).label} time.
                </span>{" "}
                Top pick: {top.items[0].name} · {formatINR(top.price)},
                delivered to {addressLabel}.
              </p>
              <a
                href={`#slot-${s.slot}`}
                onClick={() => setDue(null)}
                className={cn(
                  focusRing,
                  "rounded-full bg-brand-500 px-4 py-2 text-sm font-extrabold text-white hover:bg-brand-600"
                )}
              >
                See {mealStyle(s.slot).label.toLowerCase()} picks
              </a>
              <button
                type="button"
                aria-label="Dismiss reminder"
                onClick={() => setDue(null)}
                className={cn(
                  focusRing,
                  "rounded-full p-3 text-muted-foreground hover:bg-muted"
                )}
              >
                <X className="size-4" aria-hidden />
              </button>
            </div>
          );
        })()}
        {data.slots.map((s) => (
          <section
            key={s.slot}
            id={`slot-${s.slot}`}
            className="flex scroll-mt-6 flex-col gap-4"
          >
            <div
              data-reveal
              className="flex flex-wrap items-baseline gap-x-3 gap-y-1 border-b border-border pb-3"
            >
              <h2 className="text-xl font-extrabold tracking-[-0.02em]">
                {mealStyle(s.slot).label}
              </h2>
              <span className="text-sm text-muted-foreground">
                {s.window[0]}–{s.window[1]}
              </span>
              {s.slot === currentSlot && (
                <span className="text-sm font-bold text-brand-500">● Now</span>
              )}
              {s.ordered && (
                <span className="ml-auto inline-flex items-center gap-1 text-sm font-bold text-rating">
                  <CheckCircle2 className="size-4" aria-hidden />
                  {s.ordered.status === "unknown"
                    ? "Sent to Swiggy: check the Swiggy app to see if it went through"
                    : s.ordered.status === "placed"
                    ? "Ordered"
                    : "In your Swiggy cart"}
                </span>
              )}
            </div>

            {s.nudge && !s.ordered && (
              <Nudge slot={s} onLog={(k, t) => logMeal(s.slot, k, t)} />
            )}
            {s.ordered && hhmm > s.window[1] && (
              <RateMeal slot={s} onRate={rate} />
            )}

            {s.cards.length === 0 ? (
              <div className="flex items-center gap-3 rounded-2xl bg-card p-4 text-sm text-muted-foreground shadow-soft">
                <LottiePlayer
                  path="/animations/cooking-pot.json"
                  className="size-14 shrink-0"
                />
                Nothing nearby fits your rules for this meal right now.
              </div>
            ) : (
              <div className="grid gap-x-5 gap-y-7 sm:grid-cols-2 xl:grid-cols-4">
                {s.cards.map((c) => (
                  <MealCard
                    // a mode switch resets an open order panel: a live price summary must not survive into cart-only
                    key={`${c.id}-${live}`}
                    card={c}
                    slotOrder={s.ordered}
                    dryRun={!live}
                    addressLabel={addressLabel}
                    userId={userId}
                    onOrder={order}
                    onFeedback={feedback}
                    onChanged={load}
                  />
                ))}
              </div>
            )}

            {s.excluded.length > 0 && (
              <details className="rounded-xl bg-card px-4 py-2.5 text-sm shadow-soft">
                <summary
                  className={cn(
                    focusRing,
                    "flex cursor-pointer items-center gap-1.5 font-bold text-danger"
                  )}
                >
                  <ShieldAlert className="size-4" /> Hidden for your allergies (
                  {s.excluded.length})
                </summary>
                <ul className="mt-2 flex flex-col gap-1">
                  {s.excluded.map((e) => (
                    <li key={e.id} className="flex justify-between gap-2">
                      <span>{e.items[0]?.name}</span>
                      <span className="shrink-0 text-xs text-danger">
                        contains {e.allergen_hit}
                      </span>
                    </li>
                  ))}
                </ul>
                <p className="mt-1 text-xs text-muted-foreground">
                  Kept off your plan because of your allergies. Change them
                  under Diet, allergies and budget.
                </p>
              </details>
            )}
          </section>
        ))}
      </main>

      <aside className="flex flex-col gap-5 lg:sticky lg:top-4 lg:max-h-[calc(100dvh-2rem)] lg:self-start lg:overflow-y-auto">
        <section
          aria-label="Budget and rollover"
          className="flex shrink-0 flex-col gap-3 overflow-hidden rounded-2xl bg-card p-4 shadow-soft"
        >
          <div className="-mx-4 -mt-4 flex items-center justify-between bg-[#03081F] px-4 py-3 text-white">
            <h2 className="flex items-center gap-2 font-extrabold">
              <Wallet className="size-4 text-brand-400" aria-hidden />
              Food budget · {dayMonth(data.budget.cycle_start)} to{" "}
              {dayMonth(data.budget.cycle_end)}
            </h2>
            <span className="text-xs text-white/70">
              {data.budget.days_left} day{data.budget.days_left === 1 ? "" : "s"}{" "}
              left
            </span>
          </div>
          <p className="flex items-baseline justify-between rounded-xl bg-brand-500 px-3 py-2.5 text-white">
            <span className="text-sm font-bold">
              {data.budget.remaining < 0 ? "Over budget by" : "Left to spend"}
            </span>
            <span className="font-heading text-2xl font-extrabold tracking-[-0.02em] tabular-nums">
              {formatINR(Math.abs(data.budget.remaining))}
            </span>
          </p>
          <p className="-mt-1 text-xs text-muted-foreground">
            of {formatINR(data.budget.monthly + data.budget.rollover)} this
            month
          </p>
          <div
            className="h-2 overflow-hidden rounded-full bg-muted"
            role="img"
            aria-label={`${formatINR(data.budget.spent)} spent`}
          >
            <div
              className="h-full rounded-full bg-brand-500"
              style={{
                width: `${Math.min(
                  100,
                  (data.budget.spent /
                    Math.max(1, data.budget.monthly + data.budget.rollover)) *
                    100
                )}%`,
              }}
            />
          </div>
          <dl className="grid grid-cols-2 gap-2 text-sm">
            <div className="rounded-xl bg-muted/60 p-2.5">
              <dt className="text-xs text-muted-foreground">For today</dt>
              <dd className="font-extrabold tabular-nums">
                {formatINR(data.budget.daily_cap)}
              </dd>
            </div>
            <div className="rounded-xl bg-muted/60 p-2.5">
              <dt className="text-xs text-muted-foreground">
                Spent so far
              </dt>
              <dd className="font-extrabold tabular-nums">
                {formatINR(data.budget.spent)}
              </dd>
            </div>
          </dl>
          {/* Rollover: unspent budget carries into next month (a virtual ledger, no money held) */}
          <div className="flex items-start gap-2.5 rounded-xl bg-rating/10 p-3">
            <LottiePlayer
              path="/animations/coin-drop.json"
              loop={false}
              className="-my-1 size-10 shrink-0"
            />
            <div className="text-sm">
              <p className="font-extrabold text-rating">
                {data.budget.rollover > 0
                  ? `${formatINR(
                      data.budget.rollover
                    )} rolled over from last month`
                  : "Rollover savings"}
              </p>
              <p className="text-xs text-foreground/75">
                {data.budget.saved_so_far > 0
                  ? `${formatINR(
                      data.budget.saved_so_far
                    )} unspent so far. Whatever is left on the last day is added to next month's budget.`
                  : "Spend less than your budget and the rest is added to next month."}
              </p>
            </div>
          </div>
        </section>

        <section className="flex flex-col gap-4 rounded-2xl bg-card p-4 shadow-soft">
          <h2 className="font-extrabold">Today&apos;s nutrition</h2>
          <div className="grid grid-cols-5 gap-1">
            {MACROS.map((m) => (
              <Ring
                key={m.key}
                label={m.label}
                unit={m.unit}
                value={n.today[m.key] ?? 0}
                target={n.targets[m.key]}
              />
            ))}
          </div>
          <div className="flex flex-col gap-2 border-t border-border pt-3">
            <h3 className="text-sm font-extrabold">
              This week · daily average
            </h3>
            {n.days_logged === 0 ? (
              <p className="text-xs text-muted-foreground">
                No meals logged yet. Unlogged meals count as unknown, not
                missed.
              </p>
            ) : (
              MICROS.map((k) => (
                <MicroBar
                  key={k}
                  k={k}
                  value={n.week_avg[k] ?? 0}
                  target={n.targets[k]}
                />
              ))
            )}
            <p className="text-[11px] text-muted-foreground">
              Estimates from the{" "}
              <a
                href="https://doi.org/10.1016/j.cdnut.2024.103790"
                target="_blank"
                rel="noopener noreferrer"
                className="underline"
              >
                Indian Nutrient Databank
              </a>
            </p>
          </div>
        </section>

        {/* Taste teaser: the full, editable profile lives on the You tab */}
        <section className="flex flex-col gap-3 rounded-2xl bg-card p-4 shadow-soft">
          <div className="flex items-baseline justify-between">
            <h2 className="font-extrabold">Your taste</h2>
            <span className="text-xs text-muted-foreground">
              {liked.length} learned
            </span>
          </div>
          {liked.length === 0 ? (
            <p className="text-sm text-muted-foreground">
              Order or rate a meal and Forkcast starts learning.
            </p>
          ) : (
            <ul className="flex flex-wrap gap-1.5">
              {liked.slice(0, 6).map((b) => (
                <li
                  key={b.id}
                  className="rounded-full bg-brand-50 px-2.5 py-1 text-[13px] font-semibold capitalize text-brand-700"
                >
                  {b.key.replace(/_/g, " ")}
                </li>
              ))}
            </ul>
          )}
          <button
            type="button"
            onClick={onShowProfile}
            className={cn(
              focusRing,
              "flex items-center justify-between rounded-xl bg-muted px-3 py-2 text-sm font-bold transition hover:bg-brand-50 hover:text-brand-700"
            )}
          >
            See and edit everything{" "}
            <ChevronRight className="size-4" aria-hidden />
          </button>
        </section>
      </aside>

      {/* Chat: a full panel, not a sidebar card — it's how people change today's plan */}
      <AnimatePresence>
        {chatOpen && (
          <>
            <motion.div
              key="scrim"
              initial={{ opacity: 0 }}
              animate={{ opacity: 1 }}
              exit={{ opacity: 0 }}
              onClick={() => setChatOpen(false)}
              className="fixed inset-0 z-[55] bg-black/30"
              aria-hidden
            />
            <motion.section
              ref={chatPanel}
              role="dialog"
              aria-modal="true"
              aria-label="Chat with Forkcast"
              // focusable so a click on text inside keeps focus (and Esc) in the dialog
              tabIndex={-1}
              onKeyDown={(e) => {
                if (e.key === "Escape") setChatOpen(false);
                if (e.key !== "Tab") return;
                // keep Tab inside the dialog: the page behind it is covered
                const f = e.currentTarget.querySelectorAll<HTMLElement>(
                  "a[href], button:not([disabled]), input:not([disabled]), iframe"
                );
                const first = f[0];
                const last = f[f.length - 1];
                const at = document.activeElement;
                if (e.shiftKey && (at === first || at === e.currentTarget)) {
                  e.preventDefault();
                  last?.focus();
                } else if (!e.shiftKey && at === last) {
                  e.preventDefault();
                  first?.focus();
                }
              }}
              initial={{ x: "100%" }}
              animate={{ x: 0 }}
              exit={{ x: "100%" }}
              transition={{ type: "spring", stiffness: 380, damping: 38 }}
              className="fixed inset-y-0 right-0 z-[60] flex w-full max-w-md flex-col gap-3 border-l border-border bg-card p-4 shadow-layered outline-none"
            >
              <div className="flex items-center justify-between gap-2">
                <h2 className="flex items-center gap-2 font-heading text-lg font-extrabold">
                  <ThinkingOrb
                    state={thinking ? "searching" : "breathing"}
                    size={32}
                    color="#FF7A3D"
                    dotSize={1.5}
                    aria-hidden
                  />{" "}
                  Ask Forkcast
                </h2>
                <button
                  type="button"
                  aria-label="Close chat"
                  onClick={() => setChatOpen(false)}
                  className={cn(focusRing, "rounded-full p-3 hover:bg-muted")}
                >
                  <X className="size-5" aria-hidden />
                </button>
              </div>
              <p className="text-xs text-muted-foreground">
                Ask for a craving or the best spot for a dish anywhere, log what
                you ate at home, or tell me what to stop suggesting. I never
                place orders; you do.
              </p>
              <div
                className="flex min-h-0 flex-1 flex-col gap-2 overflow-y-auto text-sm"
                aria-live="polite"
              >
                {chat.length === 0 && (
                  <div className="flex flex-wrap gap-1.5">
                    {[
                      "Something spicy under ₹250",
                      "Best rasmalai near me",
                      "I had dal and 2 roti at home",
                      "What am I low on?",
                      "Stop suggesting paneer",
                    ].map((q) => (
                      <button
                        key={q}
                        type="button"
                        onClick={() => send(q)}
                        className={cn(
                          focusRing,
                          "rounded-full border border-border px-2.5 py-1 text-xs font-semibold transition hover:border-brand-500 hover:text-brand-500 active:scale-95"
                        )}
                      >
                        {q}
                      </button>
                    ))}
                  </div>
                )}
                <AnimatePresence initial={false}>
                  {chat.map((c, i) => (
                    <motion.div
                      key={i}
                      initial={{ opacity: 0, y: 6 }}
                      animate={{ opacity: 1, y: 0 }}
                      className={cn(
                        "flex max-w-[92%] flex-col gap-2",
                        c.role === "you" ? "self-end" : "self-start"
                      )}
                    >
                      <div
                        className={cn(
                          "flex items-end gap-2",
                          c.role === "you" && "self-end"
                        )}
                      >
                        {c.role === "bot" && (
                          <ThinkingOrb
                            state="breathing"
                            size={20}
                            color="#FF7A3D"
                            dotSize={1.5}
                            paused={i !== chat.length - 1}
                            aria-hidden
                            className="mb-1 shrink-0"
                          />
                        )}
                        <p
                          className={cn(
                            "w-fit whitespace-pre-line rounded-2xl px-3 py-2 leading-snug [overflow-wrap:anywhere]",
                            c.role === "you"
                              ? "rounded-br-sm bg-brand-500 text-white"
                              : "rounded-bl-sm bg-muted"
                          )}
                        >
                          {c.text}
                        </p>
                      </div>
                      {/* only once the card is on today's list (load() runs after each reply) */}
                      {data.slots.some((s) =>
                        s.cards.some((x) => x.id === c.order_card_id)
                      ) && (
                        <button
                          type="button"
                          onClick={() => reviewOrder(c.order_card_id!)}
                          className={cn(
                            focusRing,
                            "inline-flex w-fit items-center gap-1.5 rounded-lg bg-brand-500 px-3 py-1.5 text-xs font-extrabold text-white transition hover:bg-brand-600 active:scale-95"
                          )}
                        >
                          <ShoppingBag className="size-3.5" aria-hidden />
                          Review order
                        </button>
                      )}
                      {c.places && (
                        <ol
                          className="flex flex-col gap-2"
                          aria-label="Places to visit"
                        >
                          {c.places.map((p) => (
                            <li
                              key={`${p.name}|${p.area}`}
                              className="flex items-start gap-3 rounded-xl border border-border bg-card p-3 shadow-soft"
                            >
                              <MapPin
                                className="mt-0.5 size-4 shrink-0 text-brand-500"
                                aria-hidden
                              />
                              <span className="min-w-0 flex-1">
                                <span className="block text-sm font-extrabold leading-tight">
                                  {p.name}
                                </span>
                                <span className="block text-xs text-muted-foreground">
                                  {[p.area, p.price].filter(Boolean).join(" · ")}
                                </span>
                                {p.known_for && (
                                  <span className="mt-1 block text-xs leading-snug">
                                    {p.known_for}
                                  </span>
                                )}
                              </span>
                              <a
                                href={p.maps_url}
                                target="_blank"
                                rel="noopener noreferrer"
                                className={cn(
                                  focusRing,
                                  "shrink-0 rounded-lg border border-border px-2.5 py-1.5 text-xs font-extrabold transition hover:border-brand-500 hover:text-brand-600"
                                )}
                              >
                                Map
                                <span className="sr-only">
                                  {" "}
                                  for {p.name} (opens Google Maps)
                                </span>
                              </a>
                            </li>
                          ))}
                        </ol>
                      )}
                      {(c.sources || c.maps_url) && (
                        <p className="flex flex-wrap items-center gap-x-2 gap-y-1 text-[11px] text-muted-foreground">
                          {c.sources && (
                            <span className="flex flex-wrap gap-x-1.5">
                              Sources:
                              {c.sources.map((src) => (
                                <a
                                  key={src.uri}
                                  href={src.uri}
                                  target="_blank"
                                  rel="noopener noreferrer"
                                  className="rounded underline underline-offset-2 hover:text-foreground"
                                >
                                  {src.title}
                                </a>
                              ))}
                            </span>
                          )}
                          {c.maps_url && (
                            <a
                              href={c.maps_url}
                              target="_blank"
                              rel="noopener noreferrer"
                              className="rounded font-bold text-brand-600 underline-offset-2 hover:underline dark:text-brand-400"
                            >
                              Search on Google Maps
                            </a>
                          )}
                        </p>
                      )}
                      {c.suggest_html && (
                        // Google's search chips must accompany grounded answers; sandboxed, no scripts
                        <iframe
                          title="Related Google searches"
                          srcDoc={`<base target="_blank">${c.suggest_html}`}
                          sandbox="allow-popups allow-popups-to-escape-sandbox"
                          loading="lazy"
                          className="h-14 w-full rounded-lg border-0"
                        />
                      )}
                      {c.results && (
                        <ol
                          className="flex flex-col gap-2"
                          aria-label={
                            c.maps_url ? "Delivers to you instead" : "Results"
                          }
                        >
                          {c.maps_url && (
                            <li className="pt-1 text-xs font-extrabold text-muted-foreground">
                              Want it delivered? These come to you:
                            </li>
                          )}
                          {c.results.map((r) => (
                            <li
                              key={r.index}
                              className="flex items-center gap-3 rounded-xl border border-border bg-card p-2 shadow-soft"
                            >
                              <span className="relative size-14 shrink-0 overflow-hidden rounded-lg bg-muted">
                                <DishImage
                                  src={r.image_url}
                                  alt=""
                                  sizes="56px"
                                />
                              </span>
                              <span className="min-w-0 flex-1">
                                <span className="flex items-start gap-1.5 text-sm font-extrabold leading-tight">
                                  <span className="mt-0.5">
                                    <DietMarker veg={r.veg} />
                                  </span>
                                  {r.name}
                                </span>
                                <span className="mt-0.5 flex flex-wrap items-center gap-x-1.5 text-xs text-muted-foreground">
                                  {r.rating ? (
                                    <span className="flex items-center gap-1 font-bold text-foreground">
                                      <RatingDot /> {r.rating.toFixed(1)}
                                    </span>
                                  ) : null}
                                  <span>
                                    {r.source === "instamart"
                                      ? "Instamart"
                                      : r.restaurant}
                                  </span>
                                </span>
                                <span className="text-xs font-bold tabular-nums">
                                  {formatINR(r.price)}
                                </span>
                              </span>
                              {/* "add N" resolves against the latest search, so only its list can add */}
                              {i === lastResults && (
                                <button
                                  type="button"
                                  disabled={thinking}
                                  onClick={() => send(`add ${r.index + 1}`)}
                                  aria-label={`Add ${r.name} to today's meals`}
                                  className={cn(
                                    focusRing,
                                    "shrink-0 rounded-lg border border-rating px-3 py-1.5 text-xs font-extrabold text-rating transition hover:bg-rating hover:text-white active:scale-95 disabled:opacity-50"
                                  )}
                                >
                                  Add
                                </button>
                              )}
                            </li>
                          ))}
                          <li className="flex flex-wrap gap-2">
                            {[...new Set(c.results.map((r) => r.source))].map((p) => (
                              <PoweredBy key={p} platform={p} />
                            ))}
                          </li>
                        </ol>
                      )}
                    </motion.div>
                  ))}
                </AnimatePresence>
                {plan && (
                  <div
                    className="flex flex-col gap-2 self-start rounded-2xl rounded-bl-sm border border-brand-500/30 bg-brand-50 p-3 text-sm"
                    role="group"
                    aria-label="Diet plan found"
                  >
                    <p className="font-extrabold">
                      Here&apos;s what I read from your plan
                    </p>
                    {plan.summary && (
                      <p className="text-foreground/80">{plan.summary}</p>
                    )}
                    <dl className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1">
                      {(
                        [
                          ["Diet", plan.diet_type],
                          ["Goal", plan.goal?.replace(/_/g, " ")],
                          ["Allergies", plan.allergies.join(", ")],
                          ["Eat more", plan.prefer.join(", ")],
                          ["Avoid", plan.avoid.join(", ")],
                        ] as const
                      )
                        .filter(([, v]) => v)
                        .map(([k, v]) => (
                          <div key={k} className="contents">
                            <dt className="font-bold text-muted-foreground">
                              {k}
                            </dt>
                            <dd className="capitalize">{v}</dd>
                          </div>
                        ))}
                    </dl>
                    <p className="text-xs text-muted-foreground">
                      Applying updates your preferences and rebuilds
                      today&apos;s meals. General wellness only, not medical
                      advice.
                    </p>
                    <div className="flex gap-2">
                      <Button size="sm" onClick={applyPlan} disabled={thinking}>
                        Use this plan
                      </Button>
                      <Button
                        size="sm"
                        variant="ghost"
                        onClick={() => setPlan(null)}
                      >
                        Discard
                      </Button>
                    </div>
                  </div>
                )}
                {thinking && (
                  <div className="flex items-center gap-2.5 self-start text-sm text-muted-foreground">
                    <ThinkingOrb
                      state={
                        busyLabel.startsWith("Reading") ? "weaving" : "searching"
                      }
                      size={32}
                      color="#FF7A3D"
                      dotSize={1.5}
                    />
                    {busyLabel}
                  </div>
                )}
                <div ref={chatEnd} />
              </div>
              <form
                className="flex gap-2"
                onSubmit={(e) => {
                  e.preventDefault();
                  send();
                }}
              >
                <label
                  title="Upload your diet plan (photo, PDF or text)"
                  className={cn(
                    "flex shrink-0 cursor-pointer items-center gap-1.5 rounded-xl border border-border px-3 py-2 text-sm font-bold text-foreground/80 transition hover:border-brand-500 hover:text-brand-600 focus-within:outline-2 focus-within:outline-offset-2 focus-within:outline-brand-500",
                    "px-2.5"
                  )}
                >
                  <Paperclip className="size-4" aria-hidden />
                  <span className="sr-only">Diet plan</span>
                  <input
                    type="file"
                    accept="image/png,image/jpeg,image/webp,application/pdf,text/plain"
                    className="sr-only"
                    aria-label="Upload your diet plan"
                    onChange={(e) => {
                      uploadPlan(e.target.files?.[0]);
                      e.target.value = "";
                    }}
                  />
                </label>
                <Input
                  ref={chatInput}
                  aria-label="Message"
                  placeholder="Ask for a craving or log a meal"
                  value={msg}
                  onChange={(e) => setMsg(e.target.value)}
                />
                <Button
                  size="icon"
                  type="submit"
                  aria-label="Send"
                  disabled={thinking}
                >
                  <Send />
                </Button>
              </form>
            </motion.section>
          </>
        )}
      </AnimatePresence>
      <button
          type="button"
          onClick={() => setChatOpen(true)}
          className={cn(
            focusRing,
            "fixed bottom-5 right-5 z-40 flex items-center gap-2 rounded-full bg-foreground py-3 pl-3 pr-5 font-bold text-background shadow-layered transition hover:scale-[1.03] active:scale-95",
            cartBar && "bottom-64 sm:bottom-44", // clears the bar, badges and all
            chatOpen && "hidden"
          )}
        >
          <ThinkingOrb
            state="working"
            size={20}
            color="#FF7A3D"
            dotSize={1.5}
            aria-hidden
          />{" "}
          Ask Forkcast
        </button>

      {/* Swiggy's green cart bar: the one piece of feedback an order needs */}
      <AnimatePresence>
        {cartBar && (
          <motion.div
            role="status"
            initial={{ y: 80, opacity: 0 }}
            animate={{ y: 0, opacity: 1 }}
            exit={{ y: 80, opacity: 0 }}
            transition={{ type: "spring", stiffness: 420, damping: 34 }}
            className="fixed inset-x-4 bottom-4 z-50 mx-auto flex max-w-xl flex-wrap items-center justify-between gap-3 rounded-xl bg-rating px-4 py-3 text-white shadow-layered"
          >
            <LottiePlayer
              path="/animations/delivery-bike.json"
              className="-my-2 size-14 shrink-0"
            />
            <span className="min-w-0 flex-1">
              <span className="line-clamp-2 text-sm font-extrabold">
                {cartBar.outcome.mode === "dry_run"
                  ? "Added to your Swiggy cart"
                  : "Order placed"}{" "}
                · {cartBar.title}
              </span>
              <span className="block text-xs text-white/85">
                {cartBar.outcome.orders
                  .filter((o) => o.status !== "failed")
                  .map(
                    (o) =>
                      `${o.platform === "food" ? "Restaurant" : "Instamart"} ${formatINR(o.amount)}`
                  )
                  .join(" + ")}{" "}
                to pay
                {cartBar.outcome.mode === "dry_run" && " · not ordered yet"}
              </span>
            </span>
            <a
              href={
                cartBar.outcome.mode !== "dry_run"
                  ? "https://www.swiggy.com/my-account/orders"
                  : cartBar.outcome.orders.some(
                      (o) => o.status !== "failed" && o.platform === "food"
                    )
                  ? CHECKOUT.food
                  : CHECKOUT.instamart
              }
              target="_blank"
              rel="noopener noreferrer"
              className={cn(
                focusRing,
                "flex shrink-0 items-center text-sm font-extrabold uppercase tracking-wide"
              )}
            >
              {cartBar.outcome.mode === "dry_run" ? "View cart" : "Track order"}{" "}
              <ChevronRight className="size-4" aria-hidden />
            </a>
            {cartBar.outcome.mode !== "dry_run" && (
              <span className="basis-full text-xs">You can {PAY}.</span>
            )}
            <span className="flex basis-full flex-wrap gap-2">
              {cartBar.outcome.orders
                .filter((o) => o.status !== "failed")
                .map((o) => (
                  <PoweredBy key={o.platform} platform={o.platform} />
                ))}
            </span>
          </motion.div>
        )}
      </AnimatePresence>
    </div>
  );
}

export default TodayView;
