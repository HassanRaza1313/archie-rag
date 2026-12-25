import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ChevronDown, Upload } from "lucide-react";
import { useEffect, useMemo, useState } from "react";
import { useNavigate, useParams } from "react-router-dom";
import {
  Button,
  cn,
  Dialog,
  ErrorNote,
  PageHeader,
  Select,
  Skeleton,
  SourceCard,
  StatusBadge,
} from "../../components/ui";
import { api, type Config, type ValidationResult } from "../../lib/api";
import {
  applyPreset,
  buildStages,
  changedFields,
  changeNote,
  type FieldSpec,
  getField,
  groupStages,
  plainError,
  primaryAction,
  type StageSpec,
  setField,
} from "../../lib/schema";
import { rangeProblem, SchemaField } from "./SchemaField";

const ENVIRONMENT = /unreachable|not available at|outside the allowed|does not exist/i;

const PRESET_NAMES: Record<string, string> = {
  balanced: "Balanced",
  high_accuracy: "Most careful",
  low_latency: "Fastest",
};

/** Source settings that only apply to some source types; every other field shows for all of them. */
const CONNECTORS = ["s3", "database", "confluence", "jira", "sharepoint", "google_drive", "notion"];
const SOURCE_FIELDS_FOR: Record<string, string[]> = {
  path: ["local_folder"],
  recursive: ["local_folder", "uploads"],
  include: ["local_folder", "uploads"],
  exclude: ["local_folder", "uploads"],
  url: ["website"],
  account: CONNECTORS,
  location: CONNECTORS,
  max_pages: ["website", ...CONNECTORS],
  file_types: ["local_folder", "uploads", "website", "s3", "sharepoint", "google_drive"],
};

export function sourceFieldShown(key: string, sourceType: string): boolean {
  return SOURCE_FIELDS_FOR[key]?.includes(sourceType) ?? true;
}

function UploadPanel({ kbId, types }: { kbId: string; types: string[] }) {
  const queryClient = useQueryClient();
  const [clash, setClash] = useState<File[]>([]); // chosen files, at least one of which has a name already in use
  const uploads = useQuery({ queryKey: ["uploads", kbId], queryFn: () => api.uploads(kbId) });
  const upload = useMutation({
    mutationFn: ({ files, replace }: { files: File[]; replace: boolean }) => api.upload(kbId, files, replace),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["uploads", kbId] }),
    onSettled: () => setClash([]),
  });
  const remove = useMutation({
    mutationFn: (name: string) => api.removeUpload(kbId, name),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["uploads", kbId] }),
  });
  const taken = new Set(uploads.data?.map((file) => file.name));
  const names = clash.filter((file) => taken.has(file.name)).map((file) => file.name);
  const choose = (files: File[]) =>
    files.some((file) => taken.has(file.name)) ? setClash(files) : upload.mutate({ files, replace: false });
  return (
    <div className="border-t border-rule py-5">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <div className="font-semibold">Uploaded files</div>
          <div className="text-sm text-slate">Build again after changing files, so answers follow.</div>
        </div>
        <label className="press inline-flex h-8 cursor-default items-center gap-2 rounded-[var(--radius-control)] shadow-[0_0_0_0.5px_var(--color-rule-strong)] bg-panel px-4 text-sm font-semibold hover:border-ink">
          <Upload className="size-4" aria-hidden /> Add files
          <input
            type="file"
            multiple
            accept={types.join(",")}
            className="sr-only"
            onChange={(event) => {
              if (event.target.files?.length) choose(Array.from(event.target.files));
              event.target.value = ""; // choosing the same file again must count as a change
            }}
          />
        </label>
      </div>
      <ErrorNote error={upload.error ?? remove.error} />
      <Dialog
        open={clash.length > 0}
        onClose={() => setClash([])}
        title={names.length === 1 ? `“${names[0]}” is already here` : `${names.length} of these files are already here`}
        footer={
          <>
            <Button onClick={() => setClash([])}>Cancel</Button>
            <Button onClick={() => upload.mutate({ files: clash, replace: false })} disabled={upload.isPending}>
              Keep Both
            </Button>
            <Button
              variant="primary"
              busy={upload.isPending}
              onClick={() => upload.mutate({ files: clash, replace: true })}
            >
              Replace
            </Button>
          </>
        }
      >
        <p className="text-base text-slate">
          Replace if this is a newer version. Two versions of one document can give contradicting answers.
        </p>
      </Dialog>
      <ul className="mt-4 grid gap-2 sm:grid-cols-2">
        {uploads.data?.map((file) => (
          <SourceCard as="li" key={file.name} title={file.name}>
            <span className="flex items-center justify-between gap-2">
              {(file.bytes / 1024).toFixed(1)} KB
              <Button
                size="sm"
                variant="ghost"
                aria-label={`Remove ${file.name}`}
                disabled={remove.isPending}
                onClick={() => remove.mutate(file.name)}
              >
                Remove
              </Button>
            </span>
          </SourceCard>
        ))}
      </ul>
      {uploads.data?.length === 0 && <p className="mt-3 text-sm text-slate">No files yet.</p>}
    </div>
  );
}

function DeleteChatbot({ kbId, name }: { kbId: string; name: string }) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const [confirming, setConfirming] = useState(false);
  const remove = useMutation({
    mutationFn: () => api.deleteKb(kbId),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["kbs"] });
      navigate("/", { replace: true });
    },
  });
  return (
    <>
      <Button variant="danger" size="sm" onClick={() => setConfirming(true)} className="w-full lg:w-auto">
        Delete Chatbot…
      </Button>
      <Dialog
        open={confirming}
        onClose={() => setConfirming(false)}
        title={`Delete ${name}?`}
        footer={
          <>
            <Button onClick={() => setConfirming(false)}>Cancel</Button>
            <Button variant="danger" busy={remove.isPending} onClick={() => remove.mutate()}>
              Delete
            </Button>
          </>
        }
      >
        <p className="text-base text-slate">
          Its settings, history and search index are removed. Your documents are not touched. This can't be undone.
        </p>
        <ErrorNote error={remove.error} />
      </Dialog>
    </>
  );
}

function StageRail({
  stages,
  active,
  onSelect,
  changed,
  problems,
}: {
  stages: StageSpec[];
  active: string;
  onSelect: (key: string) => void;
  changed: Set<string>;
  problems: Set<string>;
}) {
  return (
    <nav
      aria-label="Settings by stage"
      className="flex gap-5 overflow-x-auto pb-2 lg:flex-col lg:gap-5 lg:overflow-visible"
    >
      {groupStages(stages).map((group) => (
        <div key={group.title} className="shrink-0">
          <div className="px-3 text-sm font-semibold text-slate">{group.title}</div>
          <div className="px-3 pb-1.5 text-xs text-slate">{group.note}</div>
          <div className="flex gap-0.5 rounded-[var(--radius-group)] bg-panel p-1 shadow-[0_0_0_0.5px_var(--color-rule)] lg:flex-col">
            {group.stages.map((stage) => {
              const edited = [...changed].some((path) => path.startsWith(`${stage.key}.`));
              const broken = problems.has(stage.key);
              return (
                <button
                  key={stage.key}
                  type="button"
                  onClick={() => onSelect(stage.key)}
                  aria-current={active === stage.key ? "page" : undefined}
                  className={cn(
                    "flex h-8 shrink-0 cursor-default items-center gap-2 rounded-md px-2.5 text-left text-sm whitespace-nowrap",
                    active === stage.key ? "bg-accent text-accent-ink" : "text-ink hover:bg-plinth",
                  )}
                >
                  <span className="lg:flex-1">{stage.title}</span>
                  {broken && (
                    <span className={cn("text-xs font-medium", active === stage.key ? "" : "text-bad")}>
                      Needs a fix
                    </span>
                  )}
                  {!broken && edited && (
                    <span className={cn("text-xs font-medium", active === stage.key ? "" : "text-accent")}>Edited</span>
                  )}
                </button>
              );
            })}
          </div>
        </div>
      ))}
    </nav>
  );
}

function fieldProblems(fields: FieldSpec[], draft: Config, server: ValidationResult | null): Map<string, string> {
  const map = new Map<string, string>();
  for (const error of server?.errors ?? []) {
    map.set(error.loc.slice(0, 2).join("."), plainError(error.msg));
  }
  for (const field of fields) {
    const problem = rangeProblem(field, getField(draft, field.stage, field.key));
    if (problem) map.set(`${field.stage}.${field.key}`, problem);
  }
  return map;
}

export function SetupPage() {
  const { kbId = "" } = useParams();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const schema = useQuery({ queryKey: ["schema"], queryFn: api.schema, staleTime: Number.POSITIVE_INFINITY });
  const kb = useQuery({ queryKey: ["kb", kbId], queryFn: () => api.getKb(kbId) });
  const builtConfig = useQuery({
    queryKey: ["config", kbId, kb.data?.built_version],
    queryFn: () => api.configVersion(kbId, kb.data?.built_version as number),
    enabled: !!kb.data?.built_version,
  });
  const [draft, setDraft] = useState<Config | null>(null);
  const [activeStage, setActiveStage] = useState("source");
  const [showAdvanced, setShowAdvanced] = useState(false);
  const [validation, setValidation] = useState<ValidationResult | null>(null);
  const [saved, setSaved] = useState<string | null>(null);

  useEffect(() => {
    if (kb.data && draft === null) setDraft(kb.data.config);
  }, [kb.data, draft]);

  // Validate as the user edits (debounced), so what the page shows always matches the current draft.
  useEffect(() => {
    if (!draft) return;
    setValidation(null);
    const timer = window.setTimeout(() => {
      api.validate(kbId, draft).then(setValidation, () => undefined);
    }, 600);
    return () => window.clearTimeout(timer);
  }, [draft, kbId]);

  const stages = useMemo(() => (schema.data ? buildStages(schema.data.schema) : []), [schema.data]);
  const allFields = useMemo(() => stages.flatMap((stage) => stage.fields), [stages]);
  const indexStages = useMemo(() => new Set(schema.data?.index_stages ?? []), [schema.data]);
  const unsaved = useMemo(() => changedFields(kb.data?.config, draft ?? undefined), [kb.data, draft]);
  const problems = useMemo(
    () => (draft ? fieldProblems(allFields, draft, validation) : new Map<string, string>()),
    [allFields, draft, validation],
  );
  const problemStages = new Set([...problems.keys()].map((path) => path.split(".")[0] ?? ""));
  const differsFromBuilt = useMemo(() => {
    if (!builtConfig.data || !draft) return false;
    return [...changedFields(builtConfig.data, draft)].some((path) => indexStages.has(path.split(".")[0] ?? ""));
  }, [builtConfig.data, draft, indexStages]);

  // Environment problems (model server down, folder not allowed) block building, never saving.
  const environmental = [...problems.values()].filter((message) => ENVIRONMENT.test(message)).length;
  let action = primaryAction({
    problems: problems.size - environmental,
    unsaved,
    indexStages,
    status: kb.data?.status,
  });
  if (environmental && (action.kind === "save-rebuild" || action.kind === "build")) {
    action = {
      kind: "blocked",
      label: action.label,
      reason: `Fix ${environmental} problem${environmental === 1 ? "" : "s"} first`,
    };
  }

  const save = useMutation({
    mutationFn: async (thenBuild: boolean) => {
      if (unsaved.size) await api.saveConfig(kbId, draft as Config);
      if (thenBuild) return (await api.startBuild(kbId)).job_id;
      return null;
    },
    onSuccess: async (jobId) => {
      await queryClient.invalidateQueries({ queryKey: ["kb", kbId] });
      if (jobId) {
        navigate(`/kb/${kbId}/manage/builds/${jobId}`);
        return;
      }
      setDraft((await api.getKb(kbId)).config);
      setSaved("Saved. The next question uses these settings.");
    },
  });
  const preset = useMutation({
    mutationFn: (name: string) => api.preset(name),
    onSuccess: (config) => draft && setDraft(applyPreset(draft, config)),
  });

  if (schema.isLoading || kb.isLoading || !draft) {
    return (
      <div className="px-5 py-10 md:px-10">
        <Skeleton lines={5} />
      </div>
    );
  }
  if (schema.error || kb.error) {
    return (
      <div className="p-10">
        <ErrorNote error={schema.error ?? kb.error} />
      </div>
    );
  }

  const stage = stages.find((item) => item.key === activeStage) ?? stages[0];
  if (!stage) return null;
  const sourceType = String(getField(draft, "source", "type") ?? "");
  const shown = stage.fields.filter((field) => field.stage !== "source" || sourceFieldShown(field.key, sourceType));
  const essentials = shown.filter((field) => field.tier === "essential");
  const advanced = shown.filter((field) => field.tier === "advanced");
  const field = (item: FieldSpec) => (
    <SchemaField
      key={item.key}
      field={item}
      value={getField(draft, item.stage, item.key)}
      provider={String(getField(draft, item.stage, "provider") ?? "")}
      kbId={kbId}
      sourceType={sourceType}
      changed={unsaved.has(`${item.stage}.${item.key}`)}
      note={
        schema.data && kb.data && unsaved.has(`${item.stage}.${item.key}`)
          ? changeNote(
              schema.data.notes,
              `${item.stage}.${item.key}`,
              getField(draft, item.stage, item.key),
              getField(kb.data.config, item.stage, item.key),
              stage.rebuild,
            )
          : null
      }
      error={problems.get(`${item.stage}.${item.key}`)}
      onChange={(value) => {
        setSaved(null);
        setDraft(setField(draft, item.stage, item.key, value));
      }}
    />
  );
  const warnings = validation?.warnings ?? [];

  return (
    <div className="flex min-h-full flex-col">
      <PageHeader
        title={
          <span className="flex flex-wrap items-center gap-3">
            Settings <StatusBadge status={kb.data?.status} />
          </span>
        }
        description={
          kb.data?.status === "draft"
            ? "The recommended settings are already on. You can build now, or tune any stage first."
            : "Settings grouped by what they change. Every setting explains itself."
        }
        actions={
          <Select
            aria-label="Start from a preset"
            value=""
            onChange={(event) => event.target.value && preset.mutate(event.target.value)}
            className="w-56"
          >
            <option value="">Start from a preset…</option>
            {schema.data?.presets.map((item) => (
              <option key={item.name} value={item.name}>
                {PRESET_NAMES[item.name] ?? item.name}
              </option>
            ))}
          </Select>
        }
      />
      {differsFromBuilt && (
        <div className="mx-5 mb-3 rounded-[var(--radius-group)] bg-warn-soft px-4 py-3 text-sm text-warn md:mx-8">
          These settings change how documents are read. Chat keeps using the current version until you rebuild.
        </div>
      )}
      <div className="grid flex-1 gap-6 px-5 pb-10 md:px-8 lg:grid-cols-[14rem_minmax(0,1fr)] lg:gap-8">
        <div className="space-y-5">
          <StageRail
            stages={stages}
            active={stage.key}
            onSelect={(key) => {
              setActiveStage(key);
              setShowAdvanced(false);
            }}
            changed={unsaved}
            problems={problemStages}
          />
          <DeleteChatbot kbId={kbId} name={kb.data?.name ?? "this chatbot"} />
        </div>
        <section aria-labelledby="stage-title" className="min-w-0">
          <div className="flex flex-wrap items-baseline justify-between gap-3 px-1 pb-3">
            <div>
              <h2 id="stage-title" className="font-display text-xl font-semibold tracking-tight">
                {stage.title}
              </h2>
              <p className="mt-1 text-sm text-slate">{stage.summary}</p>
            </div>
            <span className={cn("text-xs font-medium", stage.rebuild ? "text-warn" : "text-ok")}>
              {stage.rebuild ? "Changes need a rebuild" : "Changes apply to the next question"}
            </span>
          </div>
          {warnings
            .filter((warning) => warning.stage === stage.key)
            .map((warning) => (
              <p
                key={warning.msg}
                className="mb-3 rounded-[var(--radius-group)] bg-warn-soft px-4 py-2.5 text-sm text-ink"
              >
                {warning.msg}
              </p>
            ))}
          {essentials.length > 0 && (
            <div className="divide-y divide-rule rounded-[var(--radius-group)] bg-panel px-4 shadow-[0_0_0_0.5px_var(--color-rule)]">
              {essentials.map(field)}
            </div>
          )}
          {essentials.length === 0 && (
            <p className="rounded-[var(--radius-group)] bg-panel px-4 py-4 text-sm text-slate shadow-[0_0_0_0.5px_var(--color-rule)]">
              The defaults suit most collections. Open the advanced settings to tune.
            </p>
          )}
          {advanced.length > 0 && (
            <div className="mt-4">
              <button
                type="button"
                aria-expanded={showAdvanced}
                onClick={() => setShowAdvanced((value) => !value)}
                className="flex h-9 cursor-default items-center gap-1.5 px-1 text-sm font-medium text-accent"
              >
                <ChevronDown
                  className={cn(
                    "size-4 transition-transform duration-200 ease-[var(--ease-out)]",
                    !showAdvanced && "-rotate-90",
                  )}
                />
                {showAdvanced ? "Hide Advanced" : `Advanced (${advanced.length})`}
              </button>
              {showAdvanced && (
                <div className="settle divide-y divide-rule rounded-[var(--radius-group)] bg-panel px-4 shadow-[0_0_0_0.5px_var(--color-rule)]">
                  {advanced.map(field)}
                </div>
              )}
            </div>
          )}
          {stage.key === "source" && getField(draft, "source", "type") === "uploads" && (
            <UploadPanel kbId={kbId} types={getField(draft, "source", "file_types") as string[]} />
          )}
        </section>
      </div>
      <div className="sticky bottom-0 flex flex-wrap items-center justify-between gap-3 border-t border-rule bg-panel/85 px-5 py-2.5 backdrop-blur-xl md:px-8">
        <p className="text-sm text-slate" aria-live="polite">
          {action.kind === "blocked"
            ? `${action.reason}. Look for “Needs a fix” in the list.`
            : (saved ??
              (unsaved.size
                ? `${unsaved.size} unsaved change${unsaved.size === 1 ? "" : "s"}`
                : kb.data?.built_version
                  ? `Version ${kb.data.active_version} · built from version ${kb.data.built_version}`
                  : "Not built yet"))}
        </p>
        <div className="flex items-center gap-2">
          <ErrorNote error={save.error ?? preset.error} />
          {unsaved.size > 0 && (
            <Button variant="ghost" onClick={() => setDraft(kb.data?.config ?? draft)}>
              Discard Changes
            </Button>
          )}
          {action.kind !== "none" && (
            <Button
              variant="primary"
              busy={save.isPending}
              disabled={action.kind === "blocked" || kb.data?.status === "building"}
              onClick={() => save.mutate(action.kind === "save-rebuild" || action.kind === "build")}
            >
              {action.label}
            </Button>
          )}
        </div>
      </div>
    </div>
  );
}
