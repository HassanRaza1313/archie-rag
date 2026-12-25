import { useMutation, useQuery } from "@tanstack/react-query";
import { ArrowLeft } from "lucide-react";
import { useState } from "react";
import { Link, useParams } from "react-router-dom";
import {
  Badge,
  Button,
  buttonClass,
  ErrorNote,
  PageHeader,
  Select,
  Skeleton,
  StatusBadge,
  TextArea,
} from "../../components/ui";
import { api, type Trial } from "../../lib/api";
import { formatCost, formatMs, relativeTime } from "../../lib/format";
import { Answer, centreOf, type Preview, QuickLook, Sources } from "../chat/ChatPage";

type Choice = { version: number; model: string }; // model: "" for the settings' own, else JSON of [provider, model]
type Option = { value: string; label: string };

function Side({
  name,
  choice,
  onChoice,
  versions,
  models,
  note,
  trial,
  pending,
  error,
  onOpen,
}: {
  name: string;
  choice: Choice;
  onChoice: (choice: Choice) => void;
  versions: Option[];
  models: Option[];
  note?: string;
  trial?: Trial;
  pending: boolean;
  error: unknown;
  onOpen: (preview: Preview) => void;
}) {
  const message = trial && {
    id: name,
    role: "assistant" as const,
    text: trial.answer,
    sources: trial.sources,
    citations: trial.citations,
    claims: trial.claims,
  };
  return (
    <section
      aria-label={name}
      className="min-w-0 rounded-[var(--radius-group)] bg-panel p-4 shadow-[0_0_0_0.5px_var(--color-rule)]"
    >
      <div className="grid gap-2">
        <Select
          aria-label={`${name}: settings`}
          value={String(choice.version)}
          onChange={(event) => onChoice({ ...choice, version: Number(event.target.value) })}
        >
          {versions.map((option) => (
            <option key={option.value} value={option.value}>
              {option.label}
            </option>
          ))}
        </Select>
        <Select
          aria-label={`${name}: AI model`}
          value={choice.model}
          onChange={(event) => onChoice({ ...choice, model: event.target.value })}
        >
          <option value="">The model in these settings</option>
          {models.map((option) => (
            <option key={option.value} value={option.value}>
              {option.label}
            </option>
          ))}
        </Select>
      </div>
      {note && <p className="mt-2 text-xs text-slate">{note}</p>}
      <div className="mt-4 border-t border-rule pt-4" aria-live="polite" aria-busy={pending}>
        {pending ? (
          <Skeleton lines={5} />
        ) : trial && message ? (
          <>
            <div className="mb-3 flex flex-wrap items-center gap-2 text-sm text-slate">
              <StatusBadge status={trial.outcome} />
              {trial.verify === "fail" && <Badge tone="warn">Some claims have no source</Badge>}
              <span>
                {[trial.model, formatMs(trial.total_ms), trial.cost === null ? null : formatCost(trial.cost)]
                  .filter(Boolean)
                  .join(" · ")}
              </span>
            </div>
            {trial.error ? (
              <ErrorNote error={new Error(trial.error)} />
            ) : (
              <>
                <Answer
                  message={message}
                  onCite={(label, from) => {
                    const source = trial.sources.find((item) => item.label === label);
                    if (source) onOpen({ source, from: centreOf(from) });
                  }}
                />
                <Sources message={message} onOpen={(source, from) => onOpen({ source, from: centreOf(from) })} />
              </>
            )}
          </>
        ) : error ? (
          <ErrorNote error={error} />
        ) : (
          <p className="text-sm text-slate">The answer will appear here.</p>
        )}
      </div>
    </section>
  );
}

/** Ask one question twice, with different settings or models, and read the answers side by side. */
export function ComparePage() {
  const { kbId = "", traceId = "" } = useParams();
  const trace = useQuery({ queryKey: ["trace", traceId], queryFn: () => api.trace(traceId) });
  const kb = useQuery({ queryKey: ["kb", kbId], queryFn: () => api.getKb(kbId) });
  const versions = useQuery({ queryKey: ["versions", kbId], queryFn: () => api.versions(kbId) });
  const available = useQuery({ queryKey: ["setup-models", "balanced"], queryFn: () => api.setupModels("balanced") });
  const [question, setQuestion] = useState<string>();
  const [choices, setChoices] = useState<Partial<Record<"left" | "right", Choice>>>({});
  const [preview, setPreview] = useState<Preview | null>(null);

  const ask = (choice: Choice) => {
    const [provider, model] = choice.model ? (JSON.parse(choice.model) as [string, string]) : [];
    return api.tryOut(kbId, { query, version: choice.version, provider, model });
  };
  const leftTrial = useMutation({ mutationFn: ask });
  const rightTrial = useMutation({ mutationFn: ask });

  if (trace.isLoading || kb.isLoading || versions.isLoading) {
    return (
      <div className="p-8">
        <Skeleton lines={6} />
      </div>
    );
  }
  const failed = trace.error ?? kb.error ?? versions.error;
  if (failed || !trace.data || !kb.data || !versions.data) {
    return (
      <div className="p-8">
        <ErrorNote error={failed} />
      </div>
    );
  }

  const query = (question ?? trace.data.query).trim();
  const current = kb.data.active_version;
  const left = choices.left ?? { version: trace.data.config_version, model: "" };
  const right = choices.right ?? { version: current, model: "" };
  const built = versions.data.find((item) => item.version === kb.data.built_version);
  const versionOptions = versions.data.map((item) => ({
    value: String(item.version),
    label: `Settings v${item.version} · ${item.version === current ? "in use now" : relativeTime(item.created_at)}`,
  }));
  const modelOptions = [
    ...(available.data?.installed ?? []).map((model) => ({ value: JSON.stringify(["ollama", model]), label: model })),
    ...(available.data?.answer_options ?? []).map((option) => ({
      value: JSON.stringify([option.provider, option.model]),
      label: `${option.model} on ${option.name}`,
    })),
  ];
  const noteFor = (version: number) => {
    const chosen = versions.data.find((item) => item.version === version);
    return built && chosen && chosen.index_hash !== built.index_hash
      ? `Documents stay as read in the last build (v${built.version}); only the answering settings of v${version} apply.`
      : undefined;
  };
  const same = left.version === right.version && left.model === right.model;
  const busy = leftTrial.isPending || rightTrial.isPending;

  return (
    <>
      <PageHeader
        title="Compare Answers"
        description="Ask the same question with two settings or models. Nothing here is saved or counted in Activity."
        actions={
          <Link to={`/kb/${kbId}/manage/activity`} className={buttonClass("secondary")}>
            <ArrowLeft className="size-4" aria-hidden /> Activity
          </Link>
        }
      />
      <div className="space-y-5 px-5 pb-16 md:px-8">
        <form
          className="max-w-3xl"
          onSubmit={(event) => {
            event.preventDefault();
            leftTrial.mutate(left);
            rightTrial.mutate(right);
          }}
        >
          <label htmlFor="compare-question" className="mb-1.5 block text-sm font-semibold">
            Question
          </label>
          <TextArea
            id="compare-question"
            rows={2}
            maxLength={4000}
            value={question ?? trace.data.query}
            onChange={(event) => setQuestion(event.target.value)}
          />
          <div className="mt-3 flex flex-wrap items-center gap-3">
            <Button type="submit" variant="primary" busy={busy} disabled={!query}>
              Ask Both
            </Button>
            {same && <span className="text-sm text-slate">Both sides are the same. Choose what should differ.</span>}
          </div>
        </form>
        <div className="grid gap-4 lg:grid-cols-2">
          <Side
            name="First answer"
            choice={left}
            onChoice={(choice) => {
              setChoices({ ...choices, left: choice });
              leftTrial.reset();
            }}
            versions={versionOptions}
            models={modelOptions}
            note={noteFor(left.version)}
            trial={leftTrial.data}
            pending={leftTrial.isPending}
            error={leftTrial.error}
            onOpen={setPreview}
          />
          <Side
            name="Second answer"
            choice={right}
            onChoice={(choice) => {
              setChoices({ ...choices, right: choice });
              rightTrial.reset();
            }}
            versions={versionOptions}
            models={modelOptions}
            note={noteFor(right.version)}
            trial={rightTrial.data}
            pending={rightTrial.isPending}
            error={rightTrial.error}
            onOpen={setPreview}
          />
        </div>
      </div>
      <QuickLook preview={preview} pageBase={`/api/kbs/${kbId}`} onClose={() => setPreview(null)} />
    </>
  );
}
