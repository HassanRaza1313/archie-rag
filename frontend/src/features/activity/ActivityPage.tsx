import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { Link, useParams } from "react-router-dom";
import { TracePanel } from "../../components/TracePanel";
import {
  Button,
  buttonClass,
  Dialog,
  EmptyState,
  ErrorNote,
  Group,
  PageHeader,
  Row,
  Select,
  Skeleton,
  StatusBadge,
} from "../../components/ui";
import { api } from "../../lib/api";
import { formatMs, formatPercent, relativeTime } from "../../lib/format";
import { can, useMe } from "../account/auth";

const OUTCOMES: [string, string][] = [
  ["", "Every question"],
  ["answered", "Answered"],
  ["cache_hit", "Answered from memory"],
  ["abstained", "Declined"],
  ["error", "Errors"],
];

/** What is kept of people's questions here: take a copy, or delete all of it. */
function KeptQuestions({ kbId }: { kbId: string }) {
  const queryClient = useQueryClient();
  const me = useMe();
  const [confirming, setConfirming] = useState(false);
  const kb = useQuery({ queryKey: ["kb", kbId], queryFn: () => api.getKb(kbId) });
  const save = useMutation({ mutationFn: () => api.exportQuestions(kbId, kb.data?.name ?? "Chatbot") });
  const erase = useMutation({
    mutationFn: () => api.eraseQuestions(kbId),
    onSuccess: () => {
      setConfirming(false);
      void queryClient.invalidateQueries({ queryKey: ["traces", kbId] });
      void queryClient.invalidateQueries({ queryKey: ["stats", kbId] });
    },
  });
  return (
    <>
      <Group
        title="Kept questions"
        className="max-w-2xl"
        footer="What is kept, and for how long, is under Settings › Telemetry."
      >
        <Row label="Save a copy" detail="A spreadsheet of every question, its outcome and its rating">
          <Button size="sm" busy={save.isPending} onClick={() => save.mutate()}>
            Export
          </Button>
        </Row>
        {can(me.data, "owner") && (
          <Row label="Delete everything asked" detail="Questions, reused answers and conversations">
            <Button size="sm" onClick={() => setConfirming(true)}>
              Delete…
            </Button>
          </Row>
        )}
      </Group>
      <ErrorNote error={save.error} />
      <Dialog
        open={confirming}
        onClose={() => setConfirming(false)}
        title="Delete every kept question?"
        footer={
          <>
            <Button onClick={() => setConfirming(false)}>Cancel</Button>
            <Button variant="danger" busy={erase.isPending} onClick={() => erase.mutate()}>
              Delete All
            </Button>
          </>
        }
      >
        <p className="text-base text-slate">
          This can't be undone. Ratings, costs and answer times go too. The documents and settings stay. Backups made
          earlier still hold the questions.
        </p>
        <ErrorNote error={erase.error} />
      </Dialog>
    </>
  );
}

export function ActivityPage() {
  const { kbId = "" } = useParams();
  const [outcome, setOutcome] = useState("");
  const [traceId, setTraceId] = useState<string | null>(null);
  const stats = useQuery({ queryKey: ["stats", kbId], queryFn: () => api.stats(kbId), refetchInterval: 10_000 });
  const traces = useQuery({
    queryKey: ["traces", kbId, outcome],
    queryFn: () => api.traces(kbId, outcome || undefined),
    refetchInterval: 10_000,
  });
  const s = stats.data;

  return (
    <>
      <PageHeader
        title="Activity"
        description="Every question asked here, how it was answered, and how long it took. Open one to see exactly how Archie found its answer."
        actions={
          <Select aria-label="Show" value={outcome} onChange={(e) => setOutcome(e.target.value)} className="w-56">
            {OUTCOMES.map(([value, label]) => (
              <option key={value} value={value}>
                {label}
              </option>
            ))}
          </Select>
        }
      />
      <div className="space-y-8 px-5 pb-16 md:px-8">
        <ErrorNote error={stats.error ?? traces.error} />
        {s && s.requests > 0 && (
          <Group title="At a glance" className="max-w-2xl">
            <Row label="Typical answer time" detail={`Slowest 5%: ${formatMs(s.latency_p95_ms)}`}>
              {formatMs(s.latency_p50_ms)}
            </Row>
            <Row label="Answered from memory" detail="Repeated questions">
              {formatPercent(s.cache_hit_rate)}
            </Row>
            <Row label="Declined to answer" detail="Not in the documents">
              {formatPercent(s.abstain_rate)}
            </Row>
            <Row label="Errors" detail={s.requests === 1 ? "Last question" : `Last ${s.requests} questions`}>
              {formatPercent(s.error_rate)}
            </Row>
          </Group>
        )}
        {traces.isLoading && <Skeleton lines={5} />}
        {traces.data?.length === 0 && (
          <EmptyState title={outcome ? "No questions with this outcome" : "No questions yet"}>
            Questions asked in Ask appear here with their full explanation.
          </EmptyState>
        )}
        {traces.data && traces.data.length > 0 && (
          <div className="overflow-x-auto rounded-[var(--radius-group)] bg-panel shadow-[0_0_0_0.5px_var(--color-rule)] px-4">
            <table className="w-full text-left text-sm">
              <thead className="border-b border-rule text-xs text-slate">
                <tr>
                  <th className="py-2 pr-4 font-semibold">Question</th>
                  <th className="py-2 pr-4 font-semibold">Outcome</th>
                  <th className="py-2 pr-4 text-right font-semibold">Time</th>
                  <th className="py-2 pr-4 text-right font-semibold">Best match</th>
                  <th className="py-2 font-semibold">When</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-rule">
                {traces.data.map((trace) => (
                  <tr key={trace.id} className="hover:bg-plinth">
                    <td className="max-w-md py-3 pr-4">
                      <button
                        type="button"
                        onClick={() => setTraceId(trace.id)}
                        className="truncate text-left font-semibold hover:text-accent hover:underline"
                      >
                        {trace.query || <span className="font-normal text-slate">Question not kept</span>}
                      </button>
                    </td>
                    <td className="py-3 pr-4">
                      <StatusBadge status={trace.outcome} />
                    </td>
                    <td className="py-3 pr-4 text-right font-mono tabular-nums">{formatMs(trace.total_ms)}</td>
                    <td className="py-3 pr-4 text-right font-mono tabular-nums">
                      {trace.confidence === null ? "–" : `${Math.round(trace.confidence * 100)}%`}
                    </td>
                    <td className="py-3 text-slate">{relativeTime(trace.created_at)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
        {traces.data && (traces.data.length > 0 || outcome) && <KeptQuestions kbId={kbId} />}
      </div>
      <Dialog
        open={!!traceId}
        onClose={() => setTraceId(null)}
        title="How Archie found this"
        variant="side"
        footer={
          traces.data?.find((trace) => trace.id === traceId)?.query ? (
            <Link to={`${traceId}/compare`} className={buttonClass("secondary")}>
              Compare Answers…
            </Link>
          ) : undefined
        }
      >
        {traceId && <TracePanel traceId={traceId} />}
      </Dialog>
    </>
  );
}
