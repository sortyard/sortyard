// The implementations of Sortyard's catalog components (spec/console-catalog.schema.json). Every
// model-written string is a Text prop rendered through <InertText>; a URL is a Url prop rendered
// through <UrlText>; neither passes through markdown or any raw-HTML sink (SY-DEC-023).
import { createComponentImplementation } from "@a2ui/react";
import { CommonSchemas, spec } from "@a2ui/web_core/v1_0";
import type { ReactNode } from "react";
import { z } from "zod";
import { Badge } from "../components/ui/badge";
import { Card } from "../components/ui/card";
import { InertText, UrlText, literal, routeHref } from "./text";

const Text = CommonSchemas.DynamicString; // the schema's TextValue
const Url = CommonSchemas.DynamicString; // the schema's UrlValue

// Props arrive resolved by the binder (Text and Url as plain strings); the zod schema is what the
// message processor validates a payload against.
type Props = { props: Record<string, any>; buildChild: (id: string) => ReactNode }; // eslint-disable-line @typescript-eslint/no-explicit-any
const define = (name: string, schema: z.ZodTypeAny, render: (p: Props) => ReactNode) =>
  createComponentImplementation({ name, schema: spec(schema as never, { mixins: [] }) } as never, ((p: Props) => render(p)) as never);

export const TONES = ["neutral", "info", "success", "warning", "danger"] as const;
type Tone = (typeof TONES)[number];
const TONE_VARIANT = { neutral: "default", info: "outline", success: "default", warning: "default", danger: "destructive" } as const;
const TONE_CLASS: Record<Tone, string> = {
  neutral: "",
  info: "border-sky-200 bg-sky-50 text-sky-800",
  success: "border-emerald-200 bg-emerald-50 text-emerald-800",
  warning: "border-amber-200 bg-amber-50 text-amber-900",
  danger: "",
};

const ids = (v: unknown) => (Array.isArray(v) ? (v as string[]) : []);

export const Column = define("Column", z.object({ children: CommonSchemas.ChildList }).strict(),
  ({ props, buildChild }) => <div className="flex flex-col gap-3">{ids(props.children).map((c) => buildChild(c))}</div>,
);

export const Row = define("Row", z.object({ children: CommonSchemas.ChildList }).strict(),
  ({ props, buildChild }) => (
    <div className="flex flex-row flex-wrap items-start gap-3">{ids(props.children).map((c) => buildChild(c))}</div>
  ),
);

export const CardComponent = define("Card", z.object({ child: CommonSchemas.Child }).strict(),
  ({ props, buildChild }) => <Card className="p-4">{typeof props.child === "string" ? buildChild(props.child) : null}</Card>,
);

export const Heading = define("Heading", z.object({ text: Text, level: z.union([z.literal(1), z.literal(2), z.literal(3)]).optional() }).strict(),
  ({ props }) => {
    const body = <InertText value={props.text} />;
    if (props.level === 1) return <h2 className="text-xl font-semibold">{body}</h2>;
    if (props.level === 3) return <h4 className="text-sm font-semibold">{body}</h4>;
    return <h3 className="text-base font-semibold">{body}</h3>;
  },
);

export const TextComponent = define("Text", z.object({ text: Text }).strict(), ({ props }) => (
  <p className="whitespace-pre-wrap break-words text-sm text-slate-700">
    <InertText value={props.text} />
  </p>
));

export const Stat = define("Stat", z.object({ label: Text, value: Text, delta: Text.optional() }).strict(),
  ({ props }) => (
    <div className="flex flex-col gap-0.5">
      <span className="text-xs text-slate-500">
        <InertText value={props.label} />
      </span>
      <span className="break-words text-2xl font-semibold">
        <InertText value={props.value} />
      </span>
      {literal(props.delta) !== "" ? (
        <span className="break-words text-xs text-slate-600">
          <InertText value={props.delta} />
        </span>
      ) : null}
    </div>
  ),
);

export const BadgeComponent = define("Badge", z.object({ text: Text, tone: z.enum(TONES).optional() }).strict(),
  ({ props }) => {
    const tone: Tone = (TONES as readonly string[]).includes(props.tone as string) ? (props.tone as Tone) : "neutral";
    return (
      <Badge variant={TONE_VARIANT[tone]} className={TONE_CLASS[tone]}>
        <InertText value={props.text} />
      </Badge>
    );
  },
);

export const Link = define(
  "Link",
  z
      .object({
        label: Text,
        route: Text.optional(),
        params: z.array(z.object({ name: z.string(), value: Text }).strict()).optional(),
        url: Url.optional(),
      })
      .strict(),
  ({ props }) => {
    if (literal(props.url) !== "") return <UrlText value={props.url}>{literal(props.label)}</UrlText>;
    const params = ((props.params ?? []) as { name: string; value: unknown }[]).map((p) => ({ name: p.name, value: p.value }));
    const href = routeHref(props.route, params);
    const label = <InertText value={props.label} />;
    if (href === null) return <span>{label}</span>;
    return (
      <a href={href} className="text-sky-700 underline">
        {label}
      </a>
    );
  },
);
