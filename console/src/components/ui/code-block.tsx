// shadcn Code Block (changelog 2026-10-14), copied in. Header, Title, Actions, CopyButton, Line and Footer (and line numbers, the destructive variant) are
// not used by the console and are left out (their classes would cost stylesheet bytes under the
// bundle cap, DECISIONS.md); the rest is as published.

import * as React from "react"
import { cva, type VariantProps } from "class-variance-authority"
import { cn } from "../../lib"


const codeBlockVariants = cva(
  "group/code-block relative flex w-full min-w-0 flex-col overflow-hidden rounded-lg text-sm has-[>[data-slot=code-block-content]:focus-visible]:ring-3 has-[>[data-slot=code-block-content]:focus-visible]:ring-ring/50 data-[size=sm]:text-xs",
  {
    variants: {
      variant: {
        default:
          "border border-input text-foreground",
      },
    },
    defaultVariants: {
      variant: "default",
    },
  }
)

function CodeBlock({
  className,
  variant = "default",
  size = "default",
  ...props
}: React.ComponentProps<"div"> &
  VariantProps<typeof codeBlockVariants> & { size?: "default" | "sm" }) {
  return (
    <div
      data-slot="code-block"
      data-variant={variant}
      data-size={size}
      className={cn(codeBlockVariants({ variant }), className)}
      {...props}
    />
  )
}

function CodeBlockContent({
  className,
  children,
  style,
  wrap = false,
  ...props
}: React.ComponentProps<"pre"> & {
  wrap?: boolean
}) {
  return (
    <pre
      data-slot="code-block-content"
      data-wrap={wrap || undefined}
     
      dir="ltr"
      tabIndex={0}
      style={style}
      className={cn(
        "min-h-0 min-w-0 overflow-auto px-3 py-3 font-mono outline-none group-data-[size=sm]/code-block:px-2.5 group-data-[size=sm]/code-block:py-2.5 data-wrap:wrap-break-word data-wrap:whitespace-pre-wrap",
        className
      )}
      {...props}
    >
      <code
        data-slot="code-block-code"
        className="grid min-h-lh min-w-max content-start in-data-wrap:min-w-0"
      >
        {children}
      </code>
    </pre>
  )
}

export {
  CodeBlock,
  CodeBlockContent,
}
