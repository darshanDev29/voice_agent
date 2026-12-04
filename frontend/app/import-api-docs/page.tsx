import { CustomerImportDocs } from "@/components/docs/CustomerImportDocs";
import { AppShell } from "@/components/shell/AppShell";

export default function ImportApiDocsPage() {
  return (
    <AppShell
      title="Import API docs"
      subtitle="How outside organizations send customers to the import API. Partners get the public version of this page."
    >
      <CustomerImportDocs />
    </AppShell>
  );
}
