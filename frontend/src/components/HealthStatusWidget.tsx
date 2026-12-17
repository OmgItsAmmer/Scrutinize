import { useState, useRef, useEffect } from "react";
import { useApp } from "../context/AppContext";

export function HealthStatusWidget() {
  const { state, refreshHealth } = useApp();
  const [isOpen, setIsOpen] = useState(false);
  const [isRefreshing, setIsRefreshing] = useState(false);
  const containerRef = useRef<HTMLDivElement>(null);

  // Close dropdown on outside click
  useEffect(() => {
    function handleClickOutside(event: MouseEvent) {
      if (containerRef.current && !containerRef.current.contains(event.target as Node)) {
        setIsOpen(false);
      }
    }
    document.addEventListener("mousedown", handleClickOutside);
    return () => document.removeEventListener("mousedown", handleClickOutside);
  }, []);

  const handleManualRefresh = async (e: React.MouseEvent) => {
    e.stopPropagation();
    setIsRefreshing(true);
    try {
      await refreshHealth();
    } finally {
      setTimeout(() => setIsRefreshing(false), 500);
    }
  };

  const checks = state.health?.checks ?? {};
  const checkKeys = Object.keys(checks);
  const okCount = checkKeys.filter((k) => checks[k]?.status === "ok").length;
  const totalChecks = checkKeys.length;

  let lightState: "green" | "yellow" | "red" = "red";
  let statusText = "Service Offline";

  if (!state.apiConnected) {
    lightState = "red";
    statusText = "Service Offline";
  } else if (state.health?.status === "ok" && (totalChecks === 0 || okCount === totalChecks)) {
    lightState = "green";
    statusText = "All Systems Operational";
  } else if (okCount > 0 || state.health?.status === "degraded") {
    lightState = "yellow";
    statusText = "Degraded Performance";
  } else {
    lightState = "red";
    statusText = "Service Offline";
  }

  // Client-centric service descriptions matching Scrutinize terminology
  const clientServices = [
    {
      id: "api",
      title: "Core AI & Chat Engine",
      status: state.apiConnected ? "ok" : "error",
      description: state.apiConnected
        ? "AI reasoning & chat generation active"
        : "Main assistant service is unreachable",
    },
    {
      id: "database",
      title: "Projects & Workspace Storage",
      status: checks.database?.status ?? (state.apiConnected ? "unknown" : "error"),
      description:
        checks.database?.status === "ok"
          ? "Workspace & account data synchronized"
          : "Workspace data storage unavailable",
    },
    {
      id: "redis",
      title: "File Uploads & Background Tasks",
      status: checks.redis?.status ?? (state.apiConnected ? "unknown" : "error"),
      description:
        checks.redis?.status === "ok"
          ? "Document & audio upload queue active"
          : "Background file processing is delayed",
    },
    {
      id: "qdrant",
      title: "Knowledge Search & Document Index",
      status: checks.qdrant?.status ?? (state.apiConnected ? "unknown" : "error"),
      description:
        checks.qdrant?.status === "ok"
          ? "Semantic search & vector retrieval active"
          : "Deep document search & indexing unavailable",
    },
  ];

  return (
    <div ref={containerRef} className="relative inline-block text-left z-50">
      {/* Light Glass Trigger Pill Button matching Scrutinize theme */}
      <button
        type="button"
        onClick={() => setIsOpen((prev) => !prev)}
        aria-label="Toggle service status detail"
        aria-expanded={isOpen}
        className="glass-panel glass-panel-hover flex items-center gap-2 px-3 py-1 rounded-full cursor-pointer transition-all shadow-[var(--app-shadow-soft)]"
      >
        <div className="relative flex h-2.5 w-2.5 items-center justify-center">
          {lightState === "green" && (
            <>
              <span className="absolute inline-flex h-full w-full animate-ping rounded-full bg-emerald-400 opacity-75" />
              <span className="relative inline-flex h-2 w-2 rounded-full bg-emerald-500 shadow-[0_0_8px_rgba(16,185,129,0.7)]" />
            </>
          )}
          {lightState === "yellow" && (
            <>
              <span className="absolute inline-flex h-full w-full animate-ping rounded-full bg-amber-400 opacity-75" />
              <span className="relative inline-flex h-2 w-2 rounded-full bg-amber-500 shadow-[0_0_8px_rgba(245,158,11,0.7)]" />
            </>
          )}
          {lightState === "red" && (
            <>
              <span className="absolute inline-flex h-full w-full animate-ping rounded-full bg-rose-400 opacity-75" />
              <span className="relative inline-flex h-2 w-2 rounded-full bg-rose-500 shadow-[0_0_8px_rgba(244,63,94,0.7)]" />
            </>
          )}
        </div>

        <span className="text-[11px] font-medium text-[var(--app-text)] hidden sm:inline">
          {statusText}
        </span>

        <svg
          className={`w-3 h-3 text-[var(--app-text-muted)] transition-transform duration-200 ${
            isOpen ? "rotate-180" : ""
          }`}
          fill="none"
          viewBox="0 0 24 24"
          stroke="currentColor"
          strokeWidth={2}
        >
          <path strokeLinecap="round" strokeLinejoin="round" d="M19 9l-7 7-7-7" />
        </svg>
      </button>

      {/* Expanded Light Glass Card Dropdown */}
      {isOpen && (
        <div className="glass-panel absolute right-0 mt-2 w-80 sm:w-96 rounded-2xl p-4 shadow-[var(--app-shadow)] animate-slide-in-right z-50 bg-white/80 backdrop-blur-2xl border border-white/80">
          {/* Panel Header */}
          <div className="flex items-center justify-between border-b border-black/5 pb-2.5 mb-3">
            <div className="flex items-center gap-2">
              <div className="relative flex h-2 w-2">
                {lightState === "green" && <span className="h-2 w-2 rounded-full bg-emerald-500" />}
                {lightState === "yellow" && <span className="h-2 w-2 rounded-full bg-amber-500" />}
                {lightState === "red" && <span className="h-2 w-2 rounded-full bg-rose-500" />}
              </div>
              <h3 className="font-semibold text-xs tracking-wider uppercase text-[var(--app-text)]">
                System Health
              </h3>
            </div>

            <button
              type="button"
              onClick={handleManualRefresh}
              title="Refresh status"
              className="p-1 rounded-lg text-[var(--app-text-muted)] hover:text-[var(--app-text)] hover:bg-black/5 transition-colors cursor-pointer"
            >
              <svg
                className={`w-3.5 h-3.5 ${isRefreshing ? "animate-spin text-sky-500" : ""}`}
                fill="none"
                viewBox="0 0 24 24"
                stroke="currentColor"
                strokeWidth={2}
              >
                <path
                  strokeLinecap="round"
                  strokeLinejoin="round"
                  d="M4 4v5h.582m15.356 2A8.001 8.001 0 004.582 9m0 0H9m11 11v-5h-.581m0 0a8.003 8.003 0 01-15.357-2m15.357 2H15"
                />
              </svg>
            </button>
          </div>

          {/* Client-Centric Service List */}
          <div className="space-y-2">
            {clientServices.map((svc) => {
              const isOk = svc.status === "ok";
              const isError = svc.status === "error";

              return (
                <div
                  key={svc.id}
                  className="flex items-start justify-between p-2.5 rounded-xl bg-white/60 border border-white/80 shadow-xs hover:bg-white/80 transition-all"
                >
                  <div className="flex flex-col min-w-0 pr-2">
                    <span className="font-medium text-xs text-[var(--app-text)]">{svc.title}</span>
                    <span className="text-[11px] text-[var(--app-text-muted)] mt-0.5 leading-snug">
                      {svc.description}
                    </span>
                  </div>

                  <div className="shrink-0 pt-0.5">
                    {isOk && (
                      <span className="inline-flex items-center gap-1 text-[10px] font-medium text-emerald-700 bg-emerald-500/10 px-2 py-0.5 rounded-full border border-emerald-500/20">
                        <span className="w-1.5 h-1.5 rounded-full bg-emerald-500" />
                        Operational
                      </span>
                    )}
                    {isError && (
                      <span className="inline-flex items-center gap-1 text-[10px] font-medium text-rose-700 bg-rose-500/10 px-2 py-0.5 rounded-full border border-rose-500/20">
                        <span className="w-1.5 h-1.5 rounded-full bg-rose-500" />
                        Unavailable
                      </span>
                    )}
                    {!isOk && !isError && (
                      <span className="inline-flex items-center gap-1 text-[10px] font-medium text-amber-700 bg-amber-500/10 px-2 py-0.5 rounded-full border border-amber-500/20">
                        <span className="w-1.5 h-1.5 rounded-full bg-amber-500" />
                        Degraded
                      </span>
                    )}
                  </div>
                </div>
              );
            })}
          </div>

          {/* Client Notice Footer */}
          {lightState !== "green" && (
            <div className="mt-3 pt-2.5 border-t border-black/5 text-[11px] leading-relaxed text-[var(--app-text-soft)] bg-amber-500/10 rounded-xl p-2.5 border border-amber-500/20">
              <span className="font-semibold text-amber-900 block mb-0.5">
                Notice:
              </span>
              Some capabilities like document search or file uploads may fail while background services recover. The system will automatically attempt to reconnect.
            </div>
          )}
        </div>
      )}
    </div>
  );
}
