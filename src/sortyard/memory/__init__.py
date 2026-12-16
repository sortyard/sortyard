"""Read-only ports to the memory systems outside Sortyard (component 7).

`sortyard.memory.fidemra` reads Fidemra's approved Team Memory lessons for the briefs. Nothing
here writes, proposes or promotes a lesson. The kernel's lane package never imports this one:
the services layer injects the read as a callable (`sortyard.lane.worker.Lessons`).
"""
