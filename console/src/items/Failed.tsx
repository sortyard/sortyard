import { InertText } from "../catalog/text";
import { Button } from "../components/ui/button";
import { problem } from "./api";

/** A read that failed with nothing to show for it. */
export const Failed = ({ what, error, onRetry }: { what: string; error: unknown; onRetry: () => void }) => (
  <div role="alert" className="flex flex-col items-start gap-2">
    <p>
      {what} could not be read. <InertText value={problem(error)} />
    </p>
    <Button variant="outline" className="h-11" onClick={onRetry}>
      Retry
    </Button>
  </div>
);
