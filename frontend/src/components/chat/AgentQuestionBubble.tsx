import React from "react";
import { Bot } from "lucide-react";

interface AgentQuestionBubbleProps {
  payload: Record<string, unknown>;
  onQuickReply?: (text: string) => void;
  disabled?: boolean;
}

export const AgentQuestionBubble: React.FC<AgentQuestionBubbleProps> = ({
  payload,
  onQuickReply,
  disabled,
}) => {
  const prompt = String(payload.prompt ?? "");
  const quickReplies = Array.isArray(payload.quick_replies)
    ? (payload.quick_replies as string[])
    : [];

  return (
    <div className="flex items-start gap-3">
      <div className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg bg-emerald-500/15 text-emerald-400">
        <Bot className="h-4 w-4" />
      </div>
      <div className="max-w-2xl space-y-2.5 rounded-2xl rounded-tl-sm border border-slate-800 bg-slate-900 px-4 py-3 text-sm text-slate-100">
        <p className="leading-relaxed">{prompt}</p>
        {quickReplies.length > 0 && onQuickReply && (
          <div className="flex flex-wrap gap-2 pt-1">
            {quickReplies.map((reply) => (
              <button
                key={reply}
                type="button"
                disabled={disabled}
                onClick={() => onQuickReply(reply)}
                className="rounded-full border border-slate-700 bg-slate-950 px-3 py-1 text-xs font-medium text-emerald-300 transition hover:border-emerald-500/60 hover:bg-emerald-500/10 disabled:opacity-50"
              >
                {reply}
              </button>
            ))}
          </div>
        )}
      </div>
    </div>
  );
};
