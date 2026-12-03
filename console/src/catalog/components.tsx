// The implementations of Sortyard's catalog components (spec/console-catalog.schema.json). Every
// model-written string is a Text prop rendered through <InertText>; a URL is a Url prop rendered
// through safeHttpUrl; neither passes through markdown or any raw-HTML sink (SY-DEC-023).
import { createComponentImplementation } from "@a2ui/react";
import { spec } from "@a2ui/web_core/v1_0";
import type { ReactNode } from "react";
import { z } from "zod";
import { Badge } from "../components/ui/badge";
import { Card } from "../components/ui/card";
import { InertText, literal, routeHref, safeHttpUrl } from "./text";

// The schema's TextValue and UrlValue: a literal string or a data-model path, and nothing else
// (no function call, which the library's DynamicString would also accept).
const Text = z.union([z.string(), z.object({ "@path": z.string() }).strict()]);
const Url = Text;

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

// The schema's ComponentId (nonempty) and the child list (an array of them, no data-bound template).
const ChildId = z.string().min(1);
const ChildList = z.array(ChildId);

const ids = (v: unknown) => (Array.isArray(v) ? (v as string[]) : []);

export const Column = define("Column", z.object({ children: ChildList }).strict(),
  ({ props, buildChild }) => <div className="flex flex-col gap-3">{ids(props.children).map((c) => buildChild(c))}</div>,
);

export const Row = define("Row", z.object({ children: ChildList }).strict(),
  ({ props, buildChild }) => (
    <div className="flex flex-row flex-wrap items-start gap-3">{ids(props.children).map((c) => buildChild(c))}</div>
  ),
);

export const CardComponent = define("Card", z.object({ child: ChildId }).strict(),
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

// The schema's Link param name pattern (spec/console-catalog.schema.json).
export const PARAM_NAME = /^[A-Za-z][A-Za-z0-9_]*$/;

// A value shown as its own literal text node, after the label, when no link could be made from it.
function Shown({ value }: { value: unknown }) {
  return literal(value) === "" ? null : (
    <>
      {" "}
      <span>
        <InertText value={value} />
      </span>
    </>
  );
}

export const Link = define(
  "Link",
  z
    .object({
      label: Text,
      route: Text.optional(),
      params: z.array(z.object({ name: z.string().regex(PARAM_NAME), value: Text }).strict()).optional(),
      url: Url.optional(),
    })
    .strict(),
  ({ props }) => {
    const params = ((props.params ?? []) as { name: string; value: unknown }[]).filter(
      (p) => typeof p?.name === "string" && PARAM_NAME.test(p.name),
    );
    const label = <InertText value={props.label} />;
    const link =
      literal(props.url) !== ""
        ? safeHttpUrl(props.url)
        : literal(props.route) !== ""
          ? routeHref(props.route, params)
          : null;
    // No link: nothing the model wrote is dropped; the label and every supplied url, route and
    // param value are shown as literal text.
    if (link === null) {
      return (
        <span>
          {label}
          <Shown value={props.url} />
          <Shown value={props.route} />
          {params.map((p, i) => (
            <Shown key={i} value={p.value} />
          ))}
        </span>
      );
    }
    const external = literal(props.url) !== "";
    const anchor = (
      <a href={link} className="text-sky-700 underline" {...(external ? { target: "_blank", rel: "noopener noreferrer" } : {})}>
        {label}
      </a>
    );
    // A url wins over a route; the route and params it leaves unused are shown, not dropped. An
    // internal route likewise shows every param its template does not use.
    const route = literal(props.route);
    const rest = external ? params : params.filter((p, i) => !(route.includes(`{${p.name}}`) && params.findIndex((q) => q.name === p.name) === i));
    if (!external && rest.length === 0) return anchor;
    if (external && route === "" && rest.length === 0) return anchor;
    return (
      <span>
        {anchor}
        {external ? <Shown value={props.route} /> : null}
        {rest.map((p, i) => (
          <Shown key={i} value={p.value} />
        ))}
      </span>
    );
  },
);
