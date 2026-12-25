import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { type FormEvent, useState } from "react";
import { Button, Dialog, ErrorNote, Field, Group, Row, Select } from "../../components/ui";
import { api, type SignInKind, type SignInService } from "../../lib/api";
import { CopyField } from "../chat/ShareSheet";

const KINDS: Record<SignInKind, { label: string; where: string; address?: string; hint?: string }> = {
  google: {
    label: "Google",
    where: "In Google Cloud, open Google Auth Platform › Clients and create a Web application client.",
  },
  microsoft: {
    label: "Microsoft",
    where: "In Microsoft Entra, register an app with a Web redirect address, then add a client secret.",
    address: "Directory (tenant) ID",
    hint: "1a2b3c4d-0000-1111-2222-333344445555",
  },
  okta: {
    label: "Okta",
    where: "In Okta, create an app integration: OIDC, Web Application.",
    address: "Okta address",
    hint: "acme.okta.com",
  },
  other: {
    label: "Other (OpenID Connect)",
    where: "In your sign-in service, create a web client that uses the authorization code flow.",
    address: "Service address (issuer)",
    hint: "https://login.acme.com",
  },
};

function AddService({ onClose }: { onClose: () => void }) {
  const queryClient = useQueryClient();
  const [kind, setKind] = useState<SignInKind>("google");
  const [form, setForm] = useState({ address: "", clientId: "", secret: "", domains: "" });
  const info = KINDS[kind];
  const add = useMutation({
    mutationFn: () =>
      api.addSignInService({
        kind,
        address: form.address,
        client_id: form.clientId,
        client_secret: form.secret,
        app_url: window.location.origin,
        domains: form.domains
          .toLowerCase()
          .split(/[\s,]+/)
          .map((domain) => domain.replace(/^@/, ""))
          .filter(Boolean),
      }),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["sign-in-services"] });
      void queryClient.invalidateQueries({ queryKey: ["audit"] });
      onClose();
    },
  });
  const field = (key: keyof typeof form) => ({
    value: form[key],
    onChange: (event: { target: { value: string } }) => setForm({ ...form, [key]: event.target.value }),
  });
  return (
    <Dialog
      open
      onClose={onClose}
      title="Add a Sign-In Service"
      footer={
        <>
          <Button onClick={onClose}>Cancel</Button>
          <Button type="submit" form="add-service" variant="primary" busy={add.isPending}>
            Add
          </Button>
        </>
      }
    >
      <form
        id="add-service"
        className="space-y-4"
        onSubmit={(event: FormEvent) => {
          event.preventDefault();
          add.mutate();
        }}
      >
        <div>
          <label htmlFor="service-kind" className="block px-1 text-sm font-medium text-slate">
            Service
          </label>
          <Select
            id="service-kind"
            className="mt-1 h-9"
            value={kind}
            onChange={(event) => {
              setKind(event.target.value as SignInKind);
              add.reset();
            }}
          >
            {(Object.keys(KINDS) as SignInKind[]).map((value) => (
              <option key={value} value={value}>
                {KINDS[value].label}
              </option>
            ))}
          </Select>
        </div>
        <div>
          <p className="px-1 text-sm text-slate">{info.where} Give it this redirect address:</p>
          <CopyField label="Redirect address" value={`${window.location.origin}/api/auth/sso/callback`} />
        </div>
        {info.address && <Field label={info.address} required placeholder={info.hint} {...field("address")} />}
        <Field label="Client ID" required autoComplete="off" {...field("clientId")} />
        <Field label="Client secret" type="password" required autoComplete="off" {...field("secret")} />
        <div>
          <Field label="Let these email domains join (optional)" placeholder="acme.com" {...field("domains")} />
          <p className="mt-1.5 px-1 text-xs text-slate">
            Anyone there can then ask questions without an invitation. Leave empty to admit only people you add.
          </p>
        </div>
        <ErrorNote error={add.error} />
      </form>
    </Dialog>
  );
}

function ServiceRow({ service }: { service: SignInService }) {
  const queryClient = useQueryClient();
  const [confirming, setConfirming] = useState(false);
  const remove = useMutation({
    mutationFn: () => api.removeSignInService(service.id),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["sign-in-services"] });
      void queryClient.invalidateQueries({ queryKey: ["audit"] });
    },
  });
  const label = service.kind === "other" ? new URL(service.issuer).host : service.name;
  return (
    <>
      <Row
        label={label}
        detail={service.domains.length ? `Anyone at ${service.domains.join(", ")} can join` : "Only people you add"}
      >
        <Button size="sm" onClick={() => setConfirming(true)}>
          Remove…
        </Button>
      </Row>
      <Dialog
        open={confirming}
        onClose={() => setConfirming(false)}
        title={`Remove ${label}?`}
        footer={
          <>
            <Button onClick={() => setConfirming(false)}>Cancel</Button>
            <Button variant="danger" busy={remove.isPending} onClick={() => remove.mutate()}>
              Remove
            </Button>
          </>
        }
      >
        <p className="text-base text-slate">
          People who signed in this way keep their accounts, but need a new sign-in link from you to set a password.
        </p>
        <ErrorNote error={remove.error} />
      </Dialog>
    </>
  );
}

/** Google, Microsoft, Okta or another service that people sign in with instead of a password. */
export function SignInServices() {
  const [adding, setAdding] = useState(false);
  const services = useQuery({ queryKey: ["sign-in-services"], queryFn: api.signInServices });
  return (
    <>
      <Group
        title="Sign-in services"
        footer="People sign in with the account they already have at work. Someone who leaves should be removed here too: being signed in lasts up to 14 days."
      >
        {services.data?.map((service) => (
          <ServiceRow key={service.id} service={service} />
        ))}
        <Row label={services.data?.length ? "Another service" : "Google, Microsoft, Okta and others"}>
          <Button size="sm" onClick={() => setAdding(true)}>
            Add Service…
          </Button>
        </Row>
      </Group>
      <ErrorNote error={services.error} />
      {adding && <AddService onClose={() => setAdding(false)} />}
    </>
  );
}
