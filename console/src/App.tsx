import { Badge } from "./components/ui/badge";
import { Card, CardContent, CardHeader, CardTitle } from "./components/ui/card";

// A placeholder frame: no API route feeds it yet (DESIGN.md section 6, MILESTONES.md Phase 2).
export function App() {
  return (
    <div className="min-h-screen bg-slate-50">
      <header className="border-b border-slate-200 bg-white px-6 py-3 text-lg font-semibold">
        Sortyard
      </header>
      <main className="mx-auto max-w-3xl p-6">
        <Card>
          <CardHeader>
            <CardTitle>Console</CardTitle>
            <Badge>read-only glass</Badge>
          </CardHeader>
          <CardContent>Views arrive with the API routes that feed them.</CardContent>
        </Card>
      </main>
    </div>
  );
}
