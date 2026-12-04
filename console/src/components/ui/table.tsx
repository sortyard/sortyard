// shadcn/ui Table, styled to the console's Card look (SY-DEC-023).
import type { HTMLAttributes, TdHTMLAttributes, ThHTMLAttributes } from "react";
import { cn } from "../../lib";

export function Table({ className, ...props }: HTMLAttributes<HTMLTableElement>) {
  return (
    <div className="w-full overflow-x-auto">
      <table className={cn("w-full caption-bottom text-sm", className)} {...props} />
    </div>
  );
}
export const TableHeader = (p: HTMLAttributes<HTMLTableSectionElement>) => <thead {...p} className={cn("border-b border-slate-200 dark:border-slate-700", p.className)} />;
export const TableBody = (p: HTMLAttributes<HTMLTableSectionElement>) => <tbody {...p} className={cn("[&_tr:last-child]:border-0", p.className)} />;
export const TableRow = (p: HTMLAttributes<HTMLTableRowElement>) => <tr {...p} className={cn("border-b border-slate-100 dark:border-slate-800", p.className)} />;
export const TableHead = (p: ThHTMLAttributes<HTMLTableCellElement>) => (
  <th {...p} className={cn("h-9 px-3 text-left align-middle text-xs font-medium text-slate-500 dark:text-slate-400", p.className)} />
);
export const TableCell = (p: TdHTMLAttributes<HTMLTableCellElement>) => <td {...p} className={cn("break-words px-3 py-2 align-middle", p.className)} />;
