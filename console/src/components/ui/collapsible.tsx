// shadcn Collapsible's API (Collapsible, CollapsibleTrigger, CollapsibleContent) on plain React state
// instead of @radix-ui/react-collapsible, which would add ~5 KB gzip and its licence notices to a
// bundle held under its cap (DECISIONS.md, SY-DEC-023). Same data-slot / data-state / aria-expanded
// contract the copied-in Trace styles read.
import * as React from "react";

type Ctx = { open: boolean; toggle: () => void };
const CollapsibleContext = React.createContext<Ctx>({ open: false, toggle: () => {} });

function Collapsible({
  open: controlled,
  defaultOpen = false,
  onOpenChange,
  ...props
}: Omit<React.ComponentProps<"div">, "onChange"> & {
  open?: boolean;
  defaultOpen?: boolean;
  onOpenChange?: (open: boolean) => void;
}) {
  const [inner, setInner] = React.useState(defaultOpen);
  const open = controlled ?? inner;
  const toggle = () => {
    if (controlled === undefined) setInner(!open);
    onOpenChange?.(!open);
  };
  return (
    <CollapsibleContext.Provider value={{ open, toggle }}>
      <div data-slot="collapsible" data-state={open ? "open" : "closed"} {...props} />
    </CollapsibleContext.Provider>
  );
}

function CollapsibleTrigger({ onClick, ...props }: React.ComponentProps<"button">) {
  const { open, toggle } = React.useContext(CollapsibleContext);
  return (
    <button
      type="button"
      data-slot="collapsible-trigger"
      data-state={open ? "open" : "closed"}
      aria-expanded={open}
      onClick={(e) => {
        onClick?.(e);
        toggle();
      }}
      {...props}
    />
  );
}

function CollapsibleContent(props: React.ComponentProps<"div">) {
  const { open } = React.useContext(CollapsibleContext);
  return <div data-slot="collapsible-content" data-state={open ? "open" : "closed"} hidden={!open} {...props} />;
}

export { Collapsible, CollapsibleTrigger, CollapsibleContent };
