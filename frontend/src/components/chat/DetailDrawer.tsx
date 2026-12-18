import React from "react";
import { X } from "lucide-react";
import { FootprintsPage } from "../../pages/FootprintsPage";
import { VerificationPage } from "../../pages/VerificationPage";
import { AgentActivityPage } from "../../pages/AgentActivityPage";

export type DetailTab = "footprints" | "verification" | "activity";

interface DetailDrawerProps {
  isOpen: boolean;
  activeTab: DetailTab;
  framework: string;
  campaignId?: string;
  onTabChange: (tab: DetailTab) => void;
  onClose: () => void;
}

export const DetailDrawer: React.FC<DetailDrawerProps> = ({
  isOpen,
  activeTab,
  framework,
  campaignId,
  onTabChange,
  onClose,
}) => {
  if (!isOpen) return null;

  const tabs: { id: DetailTab; label: string }[] = [
    { id: "footprints", label: "Footprint Explorer" },
    { id: "verification", label: "Verification & Reports" },
    { id: "activity", label: "Agent Activity" },
  ];

  return (
    <div className="fixed inset-0 z-40 flex justify-end bg-black/60">
      <div className="flex h-full w-full max-w-4xl flex-col border-l border-slate-800 bg-slate-950 shadow-2xl">
        <div className="flex items-center justify-between border-b border-slate-800 px-6 py-4">
          <div className="flex items-center gap-2">
            {tabs.map((tab) => (
              <button
                key={tab.id}
                type="button"
                onClick={() => onTabChange(tab.id)}
                className={`rounded-lg px-3 py-1.5 text-xs font-medium transition ${
                  activeTab === tab.id
                    ? "bg-emerald-500/15 text-emerald-400"
                    : "text-slate-400 hover:bg-slate-900 hover:text-slate-200"
                }`}
              >
                {tab.label}
              </button>
            ))}
          </div>
          <button
            type="button"
            onClick={onClose}
            className="rounded-lg p-1.5 text-slate-400 hover:bg-slate-900 hover:text-white"
          >
            <X className="h-4 w-4" />
          </button>
        </div>
        <div className="flex-1 overflow-y-auto p-6">
          {activeTab === "footprints" && <FootprintsPage />}
          {activeTab === "verification" && <VerificationPage />}
          {activeTab === "activity" && (
            <AgentActivityPage framework={framework} campaignId={campaignId} />
          )}
        </div>
      </div>
    </div>
  );
};
