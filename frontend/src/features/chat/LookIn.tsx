import { useQuery } from "@tanstack/react-query";
import { Select } from "../../components/ui";
import { api, type LookIn } from "../../lib/api";

export const lookInName = (value: LookIn) => ("folder" in value ? value.folder : value.kind);

/** Limits questions to one folder or kind of document; absent when there is nothing to choose between. */
export function LookInPicker({
  kbId,
  value,
  onChange,
}: {
  kbId: string;
  value: LookIn | null;
  onChange: (value: LookIn | null) => void;
}) {
  const choices = useQuery({ queryKey: ["choices", kbId], queryFn: () => api.choices(kbId) });
  const { folders = [], kinds = [] } = choices.data ?? {};
  if (!folders.length && !kinds.length && !value) return null;
  // A choice the last build removed stays visible, so nobody wonders why answers stopped.
  const known = value ? (("folder" in value ? folders : kinds) as string[]).includes(lookInName(value)) : true;
  return (
    <div className="flex min-w-0 items-center gap-1.5">
      <label htmlFor="look-in" className="shrink-0">
        Look in
      </label>
      <Select
        id="look-in"
        className="h-6 w-auto max-w-48 truncate pr-6 pl-2 text-xs"
        value={value ? JSON.stringify(value) : ""}
        onChange={(event) => onChange(event.target.value ? (JSON.parse(event.target.value) as LookIn) : null)}
      >
        <option value="">Everything</option>
        {value && !known && <option value={JSON.stringify(value)}>{lookInName(value)} (no longer here)</option>}
        {folders.length > 0 && (
          <optgroup label="Folders">
            {folders.map((folder) => (
              <option key={folder} value={JSON.stringify({ folder })}>
                {folder}
              </option>
            ))}
          </optgroup>
        )}
        {kinds.length > 0 && (
          <optgroup label="Kinds of document">
            {kinds.map((kind) => (
              <option key={kind} value={JSON.stringify({ kind })}>
                {kind}
              </option>
            ))}
          </optgroup>
        )}
      </Select>
    </div>
  );
}
