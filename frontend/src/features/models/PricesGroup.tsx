import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { Button, ErrorNote, Field, Group, Row } from "../../components/ui";
import { api, type ModelPrice } from "../../lib/api";
import { formatCost } from "../../lib/format";
import { can, useMe } from "../account/auth";

function PriceRow({ item, owner }: { item: ModelPrice; owner: boolean }) {
  const queryClient = useQueryClient();
  const [editing, setEditing] = useState(false);
  const [input, setInput] = useState("");
  const [output, setOutput] = useState("");
  const save = useMutation({
    mutationFn: () =>
      api.setPrice({
        provider: item.provider,
        model: item.model,
        input: input.trim() ? Number(input) : null,
        output: output.trim() ? Number(output) : null,
      }),
    onSuccess: async () => {
      await queryClient.invalidateQueries({ queryKey: ["prices"] });
      setEditing(false);
    },
  });
  if (!editing) {
    const price = item.price
      ? `${formatCost(item.price.input)} in, ${formatCost(item.price.output)} out per million tokens`
      : "No price yet, so its cost isn't counted";
    return (
      <Row label={item.model} detail={`${item.provider_name} · ${price}`}>
        {owner && (
          <Button
            size="sm"
            aria-label={`Set the price of ${item.model}`}
            onClick={() => {
              setInput(item.price ? String(item.price.input) : "");
              setOutput(item.price ? String(item.price.output) : "");
              setEditing(true);
            }}
          >
            {item.price ? "Change…" : "Set Price…"}
          </Button>
        )}
      </Row>
    );
  }
  return (
    <form
      className="space-y-3 px-4 py-3"
      onSubmit={(event) => {
        event.preventDefault();
        save.mutate();
      }}
    >
      <p className="px-1 text-sm font-medium">{item.model}</p>
      <div className="grid grid-cols-2 gap-3">
        <Field
          label="Text sent ($ per million)"
          type="number"
          min="0"
          step="any"
          autoFocus
          value={input}
          onChange={(event) => setInput(event.target.value)}
        />
        <Field
          label="Text written ($ per million)"
          type="number"
          min="0"
          step="any"
          value={output}
          onChange={(event) => setOutput(event.target.value)}
        />
      </div>
      <ErrorNote error={save.error} />
      <div className="flex justify-end gap-2">
        <Button size="sm" onClick={() => setEditing(false)}>
          Cancel
        </Button>
        <Button size="sm" variant="primary" type="submit" busy={save.isPending}>
          Save
        </Button>
      </div>
    </form>
  );
}

/** Preferences > Prices: what paid models charge, so Archie can show what answers cost. Hidden with local models. */
export function PricesGroup() {
  const me = useMe();
  const prices = useQuery({ queryKey: ["prices"], queryFn: api.prices, enabled: can(me.data, "editor") });
  if (prices.error) return <ErrorNote error={prices.error} />;
  if (!prices.data?.length) return null;
  return (
    <Group
      title="Prices"
      footer="In US dollars, from your provider's price page as input and output tokens. Each answer shows its cost in Activity, and Status adds them up."
    >
      {prices.data.map((item) => (
        <PriceRow key={`${item.provider}/${item.model}`} item={item} owner={can(me.data, "owner")} />
      ))}
    </Group>
  );
}
