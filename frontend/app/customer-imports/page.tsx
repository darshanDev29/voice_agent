import { CustomerImportsView } from "@/components/monitoring/MonitoringViews";
import { AppShell } from "@/components/shell/AppShell";

export default function CustomerImportsPage() {
  return (
    <AppShell
      title="Customer imports"
      subtitle="Every organization's customers saved through the import API: what was inserted and who sent it"
    >
      <CustomerImportsView />
    </AppShell>
  );
}
