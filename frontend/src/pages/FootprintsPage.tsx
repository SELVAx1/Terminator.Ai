import React, { useEffect, useState } from "react";
import { useAuth } from "../context/AuthContext";
import { api } from "../services/api";
import { Footprint } from "../types/terminator";
import { StatusBadge } from "../components/common/StatusBadge";

export const FootprintsPage: React.FC = () => {
  const { session } = useAuth();
  const [footprints, setFootprints] = useState<Footprint[]>([]);
  const [matchFilter, setMatchFilter] = useState<string>("all");

  useEffect(() => {
    if (!session?.access_token) return;
    api.listFootprints(session.access_token).then(setFootprints).catch(() => {});
  }, [session?.access_token]);

  const visible =
    matchFilter === "all"
      ? footprints
      : footprints.filter((f) => f.match_classification === matchFilter);

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-4">
        <div>
          <h1 className="text-2xl font-bold text-white">Digital Footprint Explorer</h1>
          <p className="mt-1 text-sm text-slate-400">
            Inspect discovered profiles, posts, comments, confidence scores, and PII classifications.
          </p>
        </div>
        <select
          value={matchFilter}
          onChange={(e) => setMatchFilter(e.target.value)}
          className="rounded-lg border border-slate-700 bg-slate-900 px-3 py-2 text-xs text-white"
        >
          <option value="all">All Classifications</option>
          <option value="confirmed_match">Confirmed Match</option>
          <option value="possible_match">Possible Match</option>
          <option value="requires_user_review">Requires Review</option>
          <option value="false_positive">False Positive</option>
        </select>
      </div>

      <div className="overflow-hidden rounded-xl border border-slate-800 bg-slate-900/70">
        {visible.length === 0 ? (
          <div className="p-8 text-center text-sm text-slate-400">
            No footprints matching filter. Run a discovery campaign to populate results.
          </div>
        ) : (
          <table className="w-full text-left text-sm">
            <thead className="border-b border-slate-800 bg-slate-900 text-xs uppercase text-slate-400">
              <tr>
                <th className="px-4 py-3">Type</th>
                <th className="px-4 py-3">Preview</th>
                <th className="px-4 py-3">Match</th>
                <th className="px-4 py-3">Confidence</th>
                <th className="px-4 py-3">Strategy</th>
                <th className="px-4 py-3">Status</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-800">
              {visible.map((fp) => (
                <tr key={fp.id} className="hover:bg-slate-800/40">
                  <td className="px-4 py-3 font-medium text-white">{fp.content_type}</td>
                  <td className="px-4 py-3 text-slate-300">
                    <div>{fp.redacted_preview ?? fp.source_url}</div>
                    <div className="text-xs text-slate-500">{fp.pii_categories.join(", ")}</div>
                  </td>
                  <td className="px-4 py-3 text-slate-300">{fp.match_classification}</td>
                  <td className="px-4 py-3 font-mono text-emerald-300">
                    {(fp.confidence_score * 100).toFixed(0)}%
                  </td>
                  <td className="px-4 py-3 text-xs text-slate-400">{fp.removal_strategy}</td>
                  <td className="px-4 py-3">
                    <StatusBadge status={fp.status} />
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </div>
    </div>
  );
};
