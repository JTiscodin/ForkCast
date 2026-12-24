"use client";

import { useEffect, useRef, useState } from "react";
import { motion } from "framer-motion";
import { toast } from "sonner";

import { api, ApiError } from "@/lib/api";
import { Button } from "@/components/ui/button";
import { Loader2, ExternalLink, ShieldCheck } from "lucide-react";

/**
 * "Connect Swiggy" — kicks the backend OAuth flow and opens Swiggy's login in a
 * popup tab, then polls until connected. On success calls onConnected() so the
 * parent can flip to live mode.
 */
export function ConnectSwiggy({ onConnected }: { onConnected: () => void }) {
  const [phase, setPhase] = useState<"idle" | "running" | "failed">("idle");
  const pollRef = useRef<ReturnType<typeof setInterval> | null>(null);

  useEffect(() => {
    return () => {
      if (pollRef.current) clearInterval(pollRef.current);
    };
  }, []);

  const stopPolling = () => {
    if (pollRef.current) clearInterval(pollRef.current);
    pollRef.current = null;
  };

  const connect = async () => {
    stopPolling();   // "Connect" again after the tab was closed restarts cleanly
    setPhase("running");
    // opened synchronously in the click so the browser allows it; pointed at Swiggy
    // once the backend has the login URL. A tab we opened can close itself afterwards.
    const popup = window.open("about:blank", "swiggy-login");
    let sent = false;
    let misses = 0;
    const fail = (msg = "Swiggy sign-in didn't finish. Try again.") => {
      stopPolling();
      popup?.close();   // don't leave a blank tab behind
      setPhase("failed");
      toast.error(msg);
    };
    try {
      await api.authStart(Boolean(popup));
    } catch (e) {
      return fail(e instanceof ApiError && e.status === 0 ? e.message : undefined);
    }
    stopPolling();
    // poll status until connected / failed
    pollRef.current = setInterval(async () => {
      try {
        const s = await api.authStatus();
        misses = 0;
        if (popup && s.url && !sent) {
          sent = true;
          popup.location.href = s.url;
        }
        if (s.live) {
          stopPolling();
          popup?.close();
          setPhase("idle");   // re-armed in case the parent can't switch to live yet
          toast.success("Swiggy connected");
          onConnected();
        } else if (s.status !== "running") {
          // "failed", or "idle" after a server restart dropped the login: either way it won't finish
          fail();   // s.error is a raw server message
        } else if (popup?.closed) {
          // the user closed the tab: let them reopen it. Keep polling, since a
          // cross-origin login page can make an open tab look closed.
          setPhase("idle");
        }
      } catch (e) {
        if (++misses >= 8) fail(e instanceof Error ? e.message : undefined);   // ~12 s without an answer
      }
    }, 1500);
  };

  return (
    <div className="flex flex-col gap-4">
      {/* brand-50 tint panel — Swiggy-style quiet tip card */}
      <div className="flex items-start gap-3 rounded-lg border border-brand-100 bg-brand-50 p-3">
        <ShieldCheck strokeWidth={2.4} className="mt-0.5 size-5 shrink-0 text-brand-700" />
        <p className="text-sm leading-[1.4] text-muted-foreground">
          You sign in on Swiggy&apos;s own page; Forkcast never sees your password. We use the
          connection to read menus and your saved addresses, and to build a cart when you ask.
          Nothing is ordered until you confirm it, and you can pay on the Swiggy app or on delivery.
        </p>
      </div>

      <Button
        onClick={connect}
        disabled={phase === "running"}
        size="lg"
        className="w-full"
      >
        {phase === "running" ? (
          <>
            <Loader2 strokeWidth={2.4} className="size-4 animate-spin" />
            Waiting for Swiggy login…
          </>
        ) : (
          <>
            <ExternalLink strokeWidth={2.4} className="size-4" />
            Connect Swiggy
          </>
        )}
      </Button>

      {phase === "running" && (
        <motion.p
          initial={{ opacity: 0 }}
          animate={{ opacity: 1 }}
          className="text-center text-sm leading-[1.4] text-muted-foreground"
        >
          Log in on the Swiggy tab. It closes by itself when you&apos;re done.
        </motion.p>
      )}

    </div>
  );
}

export default ConnectSwiggy;
