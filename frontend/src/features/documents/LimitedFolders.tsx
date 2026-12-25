import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { type FormEvent, useState } from "react";
import { Button, Dialog, ErrorNote, Group, Row, Select } from "../../components/ui";
import { type AccessRule, api, type Person } from "../../lib/api";

function whoSees(rule: AccessRule, people: Person[]): string {
  const names = people.filter((person) => rule.people.includes(person.id)).map((person) => person.name || person.email);
  if (names.length === 0) return "Only editors and owners";
  return names.length > 3 ? `${names.slice(0, 3).join(", ")} and ${names.length - 3} more` : names.join(", ");
}

function EditRule({
  rule,
  folders,
  viewers,
  onSave,
  onOpen,
  onClose,
  busy,
  error,
}: {
  rule: AccessRule | null;
  folders: string[];
  viewers: Person[];
  onSave: (rule: AccessRule) => void;
  /** Removes the limit; only for a folder that has one. */
  onOpen?: () => void;
  onClose: () => void;
  busy: boolean;
  error: Error | null;
}) {
  const [folder, setFolder] = useState(rule?.folder ?? folders[0] ?? "");
  const [chosen, setChosen] = useState<string[]>(rule?.people ?? []);
  return (
    <Dialog
      open
      onClose={onClose}
      title={rule ? `Who can see ${rule.folder}?` : "Limit a Folder"}
      footer={
        <>
          {onOpen && (
            <Button className="mr-auto" busy={busy} onClick={onOpen}>
              Open to Everyone
            </Button>
          )}
          <Button onClick={onClose}>Cancel</Button>
          <Button type="submit" form="limit-folder" variant="primary" busy={busy}>
            {rule ? "Save" : "Limit"}
          </Button>
        </>
      }
    >
      <form
        id="limit-folder"
        className="space-y-5"
        onSubmit={(event: FormEvent) => {
          event.preventDefault();
          onSave({ folder, people: chosen });
        }}
      >
        {!rule && (
          <div>
            <label htmlFor="limited-folder" className="block px-1 text-sm font-medium text-slate">
              Folder
            </label>
            <Select
              id="limited-folder"
              className="mt-1 h-9"
              value={folder}
              onChange={(event) => setFolder(event.target.value)}
            >
              {folders.map((value) => (
                <option key={value} value={value}>
                  {value}
                </option>
              ))}
            </Select>
          </div>
        )}
        <Group
          title="Who can see it"
          footer="Editors and owners always can. People with the shared link and apps with an “ask” key never can."
        >
          {viewers.length === 0 && <Row label="Nobody else yet" detail="Add people under People to choose them here" />}
          {viewers.map((person) => (
            <label key={person.id} className="flex cursor-pointer items-center gap-3 px-4 py-3">
              <input
                type="checkbox"
                className="size-4 accent-[var(--color-accent)]"
                checked={chosen.includes(person.id)}
                onChange={(event) =>
                  setChosen(event.target.checked ? [...chosen, person.id] : chosen.filter((id) => id !== person.id))
                }
              />
              <span>{person.name || person.email}</span>
            </label>
          ))}
        </Group>
        <ErrorNote error={error} />
      </form>
    </Dialog>
  );
}

/** Owners decide which folders only some people get answers from. */
export function LimitedFolders({ kbId }: { kbId: string }) {
  const queryClient = useQueryClient();
  const [editing, setEditing] = useState<AccessRule | "new" | null>(null);
  const access = useQuery({ queryKey: ["access", kbId], queryFn: () => api.access(kbId) });
  const people = useQuery({ queryKey: ["people"], queryFn: api.people });
  const save = useMutation({
    mutationFn: (rules: AccessRule[]) => {
      const known = new Set(people.data?.map((person) => person.id)); // someone removed since stays removed
      return api.setAccess(
        kbId,
        rules.map(({ folder, people }) => ({ folder, people: people.filter((id) => known.has(id)) })),
      );
    },
    onSuccess: (saved) => {
      queryClient.setQueryData(["access", kbId], saved);
      setEditing(null);
    },
  });
  if (!access.data || !people.data) return <ErrorNote error={access.error ?? people.error} />;
  const { rules, folders } = access.data;
  const free = folders.filter((folder) => !rules.some((rule) => rule.folder === folder));
  const others = (folder: string) => rules.filter((rule) => rule.folder !== folder);
  if (rules.length === 0 && folders.length === 0) return null; // no folders, nothing to limit
  return (
    <>
      <Group
        title="Limited folders"
        className="mt-8 max-w-3xl"
        footer="Everyone who can ask gets answers from every folder not listed here. A limited folder is never used, cited or mentioned in anyone else's answers."
      >
        {rules.map((rule) => (
          <Row
            key={rule.folder}
            label={rule.folder}
            detail={
              rule.documents === 0 ? "Matches no document now. Was the folder renamed?" : whoSees(rule, people.data)
            }
          >
            <Button size="sm" aria-label={`Change ${rule.folder}`} onClick={() => setEditing(rule)}>
              Change…
            </Button>
          </Row>
        ))}
        {free.length > 0 && (
          <Row label={rules.length ? "Another folder" : "Every folder is open to everyone who can ask"}>
            <Button size="sm" onClick={() => setEditing("new")}>
              Limit a Folder…
            </Button>
          </Row>
        )}
      </Group>
      {editing && (
        <EditRule
          rule={editing === "new" ? null : editing}
          folders={free}
          viewers={people.data.filter((person) => person.role === "viewer")}
          onSave={(rule) => save.mutate([...others(rule.folder), rule])}
          onOpen={editing === "new" ? undefined : () => save.mutate(others(editing.folder))}
          onClose={() => {
            setEditing(null);
            save.reset();
          }}
          busy={save.isPending}
          error={save.error}
        />
      )}
    </>
  );
}
