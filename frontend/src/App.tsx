import { useState } from "react";
import { AccountSettingsView } from "./components/AccountSettingsView";
import { useApp } from "./context/AppContext";
import { MobileHeader } from "./components/MobileHeader";
import { MobileNav } from "./components/MobileNav";
import { ConversationChatView } from "./components/ConversationChatView";
import { ProjectWorkspace } from "./components/ProjectWorkspace";
import { Sidebar } from "./components/Sidebar";
import { AuthView } from "./components/AuthView";
import { LandingPage } from "./components/LandingPage";
import { HealthStatusWidget } from "./components/HealthStatusWidget";

function MainView() {
  const { state } = useApp();

  switch (state.view) {
    case "account-settings":
      return <AccountSettingsView />;
    case "general-chat":
      return <ConversationChatView scope="general" />;
    case "project":
    default:
      if (!state.project) {
        return <ConversationChatView scope="general" />;
      }
      return <ProjectWorkspace />;
  }
}

export default function App() {
  const { state } = useApp();
  const [showAuth, setShowAuth] = useState(false);

  if (!state.isAuthenticated) {
    if (!showAuth) {
      return <LandingPage onEnter={() => setShowAuth(true)} />;
    }
    return <AuthView />;
  }

  return (
    <div className="flex h-[100dvh] bg-[var(--chatly-bg)] text-[var(--chatly-text-primary)]">
      <Sidebar />
      <div className="flex min-w-0 flex-1 flex-col">
        <MobileHeader />
        
        {/* Top Right Health Indicator Widget */}
        <div className="fixed top-4 right-4 z-50">
          <HealthStatusWidget />
        </div>

        <main className="relative min-h-0 flex-1 overflow-hidden pb-[calc(4.25rem+env(safe-area-inset-bottom,0px))] lg:pb-0">
          <MainView />
        </main>
        <MobileNav />
      </div>
    </div>
  );
}
