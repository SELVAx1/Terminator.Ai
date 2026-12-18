import React from "react";
import { User } from "lucide-react";

interface UserAnswerBubbleProps {
  payload: Record<string, unknown>;
}

export const UserAnswerBubble: React.FC<UserAnswerBubbleProps> = ({ payload }) => {
  const text = String(payload.text ?? "");
  return (
    <div className="flex items-start justify-end gap-3">
      <div className="max-w-2xl rounded-2xl rounded-tr-sm border border-emerald-500/30 bg-emerald-500/10 px-4 py-2.5 text-sm text-emerald-50">
        <p className="whitespace-pre-wrap leading-relaxed">{text}</p>
      </div>
      <div className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg bg-slate-800 text-slate-300">
        <User className="h-4 w-4" />
      </div>
    </div>
  );
};
